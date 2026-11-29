import asyncio
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession

from db import get_db, AsyncSessionLocal
from dependencies import get_current_user
from models.watchlist import MovieWatchlist
from models.media import Media
from models.base import MediaType
from models.users import User
from services.media_service import get_or_create_movie
from models.users import UserSettings
from models.global_settings import GlobalSettings
from routers.media import _effective_radarr, _shared_settings
from core import radarr as radarr_client
from core import tmdb
from routers.media import enrich_with_state

router = APIRouter()

# Keeps unfinished background lookups referenced until they complete.
_background_tasks: set[asyncio.Task] = set()
# IMDb ids being looked up right now, so repeat page loads don't queue them again.
_imdb_in_flight: set[str] = set()

# Only the fields the watchlist needs: Media.tmdb_data can hold full cast lists
# and loading it for a whole watchlist is slow.
WATCHLIST_MEDIA_COLUMNS = (
    Media.id.label("media_id"),
    Media.poster_path,
    Media.backdrop_path,
    Media.overview,
    Media.tmdb_rating,
    Media.runtime,
    Media.release_date,
    Media.tmdb_data["imdb_rating"].astext.label("stored_imdb_rating"),
    func.coalesce(
        Media.tmdb_data["imdb_id"].astext,
        Media.tmdb_data["external_ids"]["imdb_id"].astext,
    ).label("media_imdb_id"),
)


async def _save_imdb_ratings(found: dict[int, float]) -> None:
    """Store looked-up IMDb ratings on the movies so they are only fetched once."""
    if not found:
        return
    async with AsyncSessionLocal() as db:
        for media_id, rating in found.items():
            media = await db.get(Media, media_id)
            if media is not None:
                media.tmdb_data = {**(media.tmdb_data or {}), "imdb_rating": rating}
        await db.commit()


async def watchlist_imdb_ratings(rows, wait: float = 1.5) -> list[float | None]:
    """IMDb rating for each row selected with WATCHLIST_MEDIA_COLUMNS.

    Uses the rating stored on the movie when there is one. Missing ones are
    looked up, waiting at most `wait` seconds so a cold lookup doesn't hold the
    page; the rest finish in the background. Every rating found is stored.
    """
    ratings: list[float | None] = []
    lookups: dict[int, tuple[int, str]] = {}
    for i, row in enumerate(rows):
        stored = row.stored_imdb_rating
        ratings.append(float(stored) if stored not in (None, "null") else None)
        imdb_id = row.MovieWatchlist.imdb_id or row.media_imdb_id
        if ratings[-1] is None and row.media_id is not None and imdb_id:
            lookups[i] = (row.media_id, imdb_id)
    if not lookups:
        return ratings

    async def lookup(imdb_id: str):
        try:
            return await tmdb.get_imdb_rating(imdb_id)
        except Exception:
            return None
        finally:
            _imdb_in_flight.discard(imdb_id)

    tasks = {}
    for i, (_, imdb_id) in lookups.items():
        if imdb_id in _imdb_in_flight:
            continue
        _imdb_in_flight.add(imdb_id)
        tasks[i] = asyncio.create_task(lookup(imdb_id))
    if not tasks:
        return ratings
    await asyncio.wait(tasks.values(), timeout=wait)
    for i, task in tasks.items():
        if task.done():
            ratings[i] = task.result()

    media_by_task = {task: lookups[i][0] for i, task in tasks.items()}

    async def save_all():
        # Save in batches as lookups finish, so a long backfill keeps its
        # progress even if the server restarts part way through.
        pending = set(media_by_task)
        found: dict[int, float] = {}
        while pending:
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                if task.result() is not None:
                    found[media_by_task[task]] = task.result()
            if len(found) >= 50 or not pending:
                await _save_imdb_ratings(found)
                found = {}

    saver = asyncio.create_task(save_all())
    _background_tasks.add(saver)
    saver.add_done_callback(_background_tasks.discard)
    return ratings


@router.get("")
async def get_watchlist(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(
        select(MovieWatchlist, *WATCHLIST_MEDIA_COLUMNS)
        .outerjoin(
            Media,
            (Media.tmdb_id == MovieWatchlist.tmdb_id)
            & (Media.media_type == MediaType.movie),
        )
        .where(MovieWatchlist.user_id == current_user.id)
        .order_by(MovieWatchlist.title)
    )

    rows = result.all()
    ratings = await watchlist_imdb_ratings(rows)

    items = [
        {
            "id": row.media_id or row.MovieWatchlist.id,
            "type": "movie",
            "title": row.MovieWatchlist.title,
            "year": row.MovieWatchlist.year,
            "tmdb_id": row.MovieWatchlist.tmdb_id,
            "imdb_id": row.MovieWatchlist.imdb_id,
            "poster_path": row.poster_path,
            "backdrop_path": row.backdrop_path,
            "overview": row.overview,
            "tmdb_rating": row.tmdb_rating,
            "imdb_rating": rating,
            "runtime": row.runtime,
            "release_date": row.release_date,
        }
        for row, rating in zip(rows, ratings)
    ]
    # Watched / list / collection state for the card's action buttons.
    if items:
        await enrich_with_state(db, current_user.id, items)
        shelf = await shelf_formats(db, current_user.id, [i["tmdb_id"] for i in items])
        for i in items:
            i["on_shelf"] = shelf.get(i["tmdb_id"])
    return items


async def shelf_formats(db: AsyncSession, user_id: int, tmdb_ids: list[int]) -> dict[int, str]:
    """The films among tmdb_ids you own on disc, each with its best format
    (4K UHD over Blu-ray over DVD), so the watchlist can show what's already
    on the shelf."""
    from models.physical import PhysicalItem

    if not tmdb_ids:
        return {}
    rows = (await db.execute(
        select(PhysicalItem.tmdb_id, PhysicalItem.format).where(
            PhysicalItem.user_id == user_id,
            PhysicalItem.status == "owned",
            PhysicalItem.is_set.is_(False),
            PhysicalItem.is_tv.is_(False),
            PhysicalItem.tmdb_id.in_(tmdb_ids),
        )
    )).all()
    return best_formats(rows)


_FORMAT_RANK = {"4k uhd": 0, "blu-ray 3d": 1, "blu-ray": 2, "hd dvd": 3, "dvd": 4}


def best_formats(rows) -> dict[int, str]:
    """tmdb_id -> the best of its owned formats ("Disc" when none is named)."""
    best: dict[int, str] = {}
    for tmdb_id, fmt in rows:
        fmt = fmt or "Disc"
        have = best.get(tmdb_id)
        if have is None or _FORMAT_RANK.get(fmt.lower(), 9) < _FORMAT_RANK.get(have.lower(), 9):
            best[tmdb_id] = fmt
    return best

@router.get("/count")
async def watchlist_count(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    # How many films, without sending the whole list (it runs past 1,500).
    count = await db.scalar(select(func.count()).select_from(MovieWatchlist).where(MovieWatchlist.user_id == current_user.id))
    return {"count": count or 0}


@router.get("/downloaded")
async def recently_downloaded(
    hours: int = 24,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Films Radarr has downloaded in the last `hours`, newest first, for the
    app's "now downloaded" notifications. Radarr's films come from the
    Watchlist, so these are films you asked for."""
    from datetime import timedelta, timezone
    user_settings = (await db.execute(select(UserSettings).where(UserSettings.user_id == current_user.id))).scalar_one_or_none()
    global_settings = _shared_settings(current_user, (await db.execute(select(GlobalSettings).where(GlobalSettings.id == 1))).scalar_one_or_none())
    cfg = _effective_radarr(user_settings, global_settings)
    if not cfg:
        return []
    since = (datetime.now(timezone.utc) - timedelta(hours=max(1, min(hours, 24 * 14)))).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        events = await radarr_client.get_imports_since(cfg.radarr_url, cfg.radarr_token, since)
    except Exception:
        raise HTTPException(status_code=502, detail="Radarr isn't answering")
    films, seen = [], set()
    for e in sorted(events, key=lambda e: e.get("date") or "", reverse=True):
        movie = e.get("movie") or {}
        tmdb_id = movie.get("tmdbId")
        if not tmdb_id or tmdb_id in seen:
            continue
        seen.add(tmdb_id)
        films.append({"tmdb_id": tmdb_id, "title": movie.get("title"), "year": movie.get("year"), "imported_at": e.get("date"), "quality": ((e.get("quality") or {}).get("quality") or {}).get("name")})
    if films:
        posters = dict((await db.execute(
            select(Media.tmdb_id, Media.poster_path).where(Media.tmdb_id.in_([f["tmdb_id"] for f in films]), Media.media_type == MediaType.movie)
        )).all())
        for f in films:
            f["poster_path"] = posters.get(f["tmdb_id"])
    return films


# How many watchlist films Radarr works on at once: small enough that
# downloads come steadily rather than filling the disk in one go.
RADARR_LIST_SIZE = 10
# Days a film can go unfound before it gives up its place to the next one.
RADARR_GIVE_UP_DAYS = 30


@router.get("/radarr-list")
async def radarr_list(
    api_key: str = Query(..., description="Your Watchd API key (Settings → Account)"),
    db: AsyncSession = Depends(get_db),
):
    """Radarr's import list (a "Custom Lists" entry pointing here): your next
    10 watchlist films still to download, in watchlist rank order. A film
    drops out once Radarr has it, you've watched it, you've unmonitored it in
    Radarr, or Radarr has looked for a month without finding it, and the next
    one takes its place."""
    from datetime import date, timedelta, timezone
    from models.events import WatchEvent

    user = (await db.execute(select(User).where(User.api_key == api_key))).scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=401, detail="Unknown API key")
    user_settings = (await db.execute(select(UserSettings).where(UserSettings.user_id == user.id))).scalar_one_or_none()
    global_settings = _shared_settings(user, (await db.execute(select(GlobalSettings).where(GlobalSettings.id == 1))).scalar_one_or_none())
    cfg = _effective_radarr(user_settings, global_settings)
    if not cfg:
        raise HTTPException(status_code=400, detail="Radarr isn't set up in Watchd")
    try:
        movies = await radarr_client.get_movies(cfg.radarr_url, cfg.radarr_token)
    except Exception:
        # Better an empty list than one that re-adds films Radarr already has.
        raise HTTPException(status_code=502, detail="Radarr isn't answering")
    # Out of the window: downloaded, unmonitored, or searched for a month with
    # nothing found (Radarr keeps watching for those; they just stop holding a slot).
    month_ago = (datetime.now(timezone.utc) - timedelta(days=RADARR_GIVE_UP_DAYS)).isoformat()
    done = {
        m["tmdbId"] for m in movies
        if m.get("hasFile") or not m.get("monitored") or (m.get("added") or "9999") < month_ago
    }

    watched = set((await db.execute(
        select(Media.tmdb_id)
        .join(WatchEvent, WatchEvent.media_id == Media.id)
        .where(WatchEvent.user_id == user.id, Media.media_type == MediaType.movie, Media.tmdb_id.isnot(None))
    )).scalars().all())
    rows = (await db.execute(
        select(MovieWatchlist, Media.release_date)
        .outerjoin(Media, (Media.tmdb_id == MovieWatchlist.tmdb_id) & (Media.media_type == MediaType.movie))
        .where(MovieWatchlist.user_id == user.id)
        .order_by(MovieWatchlist.rank.asc().nulls_last(), MovieWatchlist.listed_at)
    )).all()

    today = date.today().isoformat()
    out = []
    for w, release_date in rows:
        if w.tmdb_id in done or w.tmdb_id in watched:
            continue
        # Not out anywhere yet (or no date at all): it would sit in a slot for months.
        if not w.year or (release_date and str(release_date)[:10] > today):
            continue
        out.append({"id": w.tmdb_id, "imdb_id": w.imdb_id, "title": w.title, "year": w.year})
        if len(out) == RADARR_LIST_SIZE:
            break
    return out


@router.post("")
async def add_to_watchlist(
    tmdb_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    media = await get_or_create_movie(db, tmdb_id)

    exists = (
        await db.execute(
            select(MovieWatchlist).where(
                MovieWatchlist.user_id == current_user.id,
                MovieWatchlist.tmdb_id == tmdb_id,
            )
        )
    ).scalar_one_or_none()

    if exists:
        return {
            "id": exists.id,
            "tmdb_id": exists.tmdb_id,
            "title": exists.title,
            "already_exists": True,
        }

    watch = MovieWatchlist(
        user_id=current_user.id,
        trakt_id=None,
        tmdb_id=tmdb_id,
        imdb_id=None,
        title=media.title,
        year=int(media.release_date[:4]) if media.release_date else None,
        listed_at=datetime.utcnow(),
    )

    db.add(watch)
    await db.commit()
    await db.refresh(watch)

    # Automatically add movies from the Watchd Watchlist to Radarr.
    try:
        settings_q = await db.execute(
            select(UserSettings).where(
                UserSettings.user_id == current_user.id
            )
        )
        user_settings = settings_q.scalar_one_or_none()

        global_q = await db.execute(
            select(GlobalSettings).where(
                GlobalSettings.id == 1
            )
        )
        global_settings = _shared_settings(current_user, global_q.scalar_one_or_none())

        radarr_cfg = _effective_radarr(
            user_settings,
            global_settings
        )

        import logging
        logging.getLogger("uvicorn.error").info(
            f"Watchlist: Radarr settings — "
            f"url={bool(getattr(user_settings, 'radarr_url', None))}, "
            f"token={bool(getattr(user_settings, 'radarr_token', None))}, "
            f"root={bool(getattr(user_settings, 'radarr_root_folder', None))}, "
            f"profile={bool(getattr(user_settings, 'radarr_quality_profile', None))}"
        )

        if radarr_cfg:
            await radarr_client.add_movie(
                url=radarr_cfg.radarr_url,
                token=radarr_cfg.radarr_token,
                tmdb_id=tmdb_id,
                title=watch.title,
                root_folder=radarr_cfg.radarr_root_folder,
                quality_profile_id=radarr_cfg.radarr_quality_profile,
                tags=radarr_cfg.radarr_tags,
            )

    except Exception as e:
        import logging
        logging.getLogger("uvicorn.error").error(
            f"Watchlist: Radarr error for tmdb:{tmdb_id}: {e}"
        )

    return {
        "id": watch.id,
        "tmdb_id": watch.tmdb_id,
        "title": watch.title,
        "already_exists": False,
    }

@router.delete("/{tmdb_id}")
async def remove_from_watchlist(
    tmdb_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(
        select(MovieWatchlist).where(
            MovieWatchlist.user_id == current_user.id,
            MovieWatchlist.tmdb_id == tmdb_id,
        )
    )
    watch = result.scalar_one_or_none()

    if not watch:
        raise HTTPException(status_code=404, detail="Watchlist item not found")

    await db.delete(watch)
    await db.commit()

    return {"message": "Item removed"}
