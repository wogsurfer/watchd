"""Fill in TMDB details the stats read but that some paths never stored.

Several ways a film or show gets into Watchd store only part of its TMDB
record (a manual cinema watch, a collection add, a TMDB hiccup during a
sync), and nothing went back for the rest. The stats then quietly leave the
title out: a film with no cast, crew or studios; a show with no network.

Once a day this finds films with no credits and shows with no networks and
fetches them. A title TMDB still can't fill is tried again after a week.
An edition (tmdb_data["edition_of"]) borrows its film's credits instead.

It also keeps the saved TMDB ratings and box office figures (shown and sorted on in lists, history
and the watchlist) from going stale, and fills episodes' missing runtimes,
which the hours stats need: a slice of films, shows and seasons each day,
gaps first, so every film and show is re-checked about monthly and every
season about every two months. The show page's ratings heat map reads TMDB
live and doesn't depend on this.

And it keeps each film's box office from MDBList, whose grosses are Box
Office Mojo's (more current than TMDB's: re-releases, films still in
cinemas). 200 films go in one lookup, so it costs a handful of the key's
1,000 daily lookups. A film released in the last year is re-checked weekly,
others every quarter. The stats prefer these and fall back to TMDB's.
"""
from __future__ import annotations

import asyncio
from datetime import date, timedelta

from sqlalchemy import or_, select

FIRST_RUN_DELAY = 25 * 60
EVERY = 24 * 60 * 60
RETRY_AFTER = timedelta(days=7)
CHECKED = "gaps_checked"
# Not runtime, IMDb rating or ids: those are the edition's own.
BORROWED = ("credits", "production_companies", "cast", "release_dates", "status", "tagline", "adult")


def due(tmdb_data: dict | None, key: str, today: date) -> bool:
    """Whether a record lacking `key` should be fetched again today."""
    data = tmdb_data or {}
    if key in data:
        return False
    try:
        checked = date.fromisoformat(data.get(CHECKED) or "")
    except ValueError:
        return True
    return today - checked >= RETRY_AFTER


async def fill_gaps(db, api_key: str, today: date | None = None) -> tuple[int, int]:
    """Fetch what's missing. Returns (films filled, shows filled)."""
    from core import tmdb
    from core.enrichment import enrich_media
    from models.media import Media, MediaType
    from models.show import Show

    today = today or date.today()
    films = (await db.execute(
        select(Media).where(
            Media.media_type == MediaType.movie, Media.tmdb_id.is_not(None),
            or_(Media.tmdb_data.is_(None), ~Media.tmdb_data.has_key("credits")),
        )
    )).scalars().all()
    filled_films = 0
    for media in films:
        if not due(media.tmdb_data, "credits", today):
            continue
        base_id = (media.tmdb_data or {}).get("edition_of")
        if base_id:
            # An edition (Extended, Director's Cut...) has its own title and
            # runtime but shares its film's people: borrow them from the film.
            base = (await db.execute(
                select(Media.tmdb_data).where(
                    Media.media_type == MediaType.movie, Media.tmdb_id == int(base_id),
                    Media.tmdb_data.has_key("credits"),
                ).limit(1)
            )).scalar_one_or_none()
            if base:
                media.tmdb_data = {
                    **(media.tmdb_data or {}),
                    **{k: base[k] for k in BORROWED if k in base},
                }
                filled_films += 1
            continue
        before = dict(media.tmdb_data or {})
        await enrich_media(media, api_key=api_key)
        after = media.tmdb_data or {}
        # enrich_media replaces tmdb_data; keep what other jobs stored (IMDb rating...).
        media.tmdb_data = {**before, **after, CHECKED: today.isoformat()}
        if "credits" in after:
            filled_films += 1

    shows = (await db.execute(
        select(Show).where(
            Show.tmdb_id.is_not(None),
            or_(Show.tmdb_data.is_(None), ~Show.tmdb_data.has_key("networks")),
        )
    )).scalars().all()
    filled_shows = 0
    sem = asyncio.Semaphore(5)

    async def fetch(show):
        async with sem:
            try:
                return await tmdb.get_show(show.tmdb_id, api_key=api_key)
            except Exception:  # noqa: BLE001
                return None

    shows = [s for s in shows if due(s.tmdb_data, "networks", today)]
    results = await asyncio.gather(*(fetch(s) for s in shows))
    for show, data in zip(shows, results):
        extra = {CHECKED: today.isoformat()}
        if data:
            extra["networks"] = data.get("networks", [])
            if not (show.tmdb_data or {}).get("genres"):
                extra["genres"] = [g["name"] for g in data.get("genres", [])]
            filled_shows += 1
        show.tmdb_data = {**(show.tmdb_data or {}), **extra}
    await db.commit()
    return filled_films, filled_shows


RATED = "rating_checked"
FILM_RATING_AGE = timedelta(days=30)
SHOW_RATING_AGE = timedelta(days=30)
SEASON_RATING_AGE = timedelta(days=60)
FILMS_PER_DAY = 150
SHOWS_PER_DAY = 50
SEASONS_PER_DAY = 60


def checked_on(tmdb_data: dict | None, key: str = RATED) -> date | None:
    try:
        return date.fromisoformat((tmdb_data or {}).get(key) or "")
    except ValueError:
        return None


def rating_due(rating: float | None, tmdb_data: dict | None, age: timedelta, today: date) -> bool:
    """A saved TMDB rating is due a re-check when it's missing (weekly) or older than `age`."""
    checked = checked_on(tmdb_data)
    if checked is None:
        return True
    return today - checked >= (RETRY_AFTER if not rating else age)


def season_gaps(episodes: list[tuple], today: date) -> bool:
    """episodes: (complete, release_date, checked) for one season, where
    complete means it has both a runtime and a rating. True if an aired
    episode lacks either."""
    today_iso = today.isoformat()
    return any(not complete and release and release <= today_iso for complete, release, _ in episodes)


def season_due(episodes: list[tuple], today: date) -> bool:
    """Due when never checked, when an aired episode lacks a runtime or
    rating (weekly), or when the ratings are SEASON_RATING_AGE old."""
    checked = [c for _, _, c in episodes]
    if None in checked or not checked:
        return True
    age = RETRY_AFTER if season_gaps(episodes, today) else SEASON_RATING_AGE
    return today - min(checked) >= age


async def refresh_ratings(db, api_key: str, today: date | None = None) -> tuple[int, int, int]:
    """Re-fetch saved TMDB ratings (films, shows, episodes) and episodes'
    missing runtimes, a slice a day, missing ones first then the oldest.
    Returns (films, shows, seasons) checked."""
    from core import tmdb
    from core.enrichment import box_office_fields
    from models.media import Media, MediaType
    from models.show import Show

    today = today or date.today()
    stamp = today.isoformat()
    sem = asyncio.Semaphore(5)

    async def fetch(call, *args):
        async with sem:
            try:
                return await call(*args, api_key=api_key)
            except Exception:  # noqa: BLE001
                return None

    def order(rating, data):
        return (bool(rating), checked_on(data) or date.min)

    # Films (an edition keeps its own rating, so it's left alone).
    films = (await db.execute(
        select(Media).where(Media.media_type == MediaType.movie, Media.tmdb_id.is_not(None))
    )).scalars().all()
    # A film with no box office figures yet is due too (films added after
    # the one-off backfill never got them), and goes first.
    films = [m for m in films if not (m.tmdb_data or {}).get("edition_of")
             and ("revenue" not in (m.tmdb_data or {})
                  or rating_due(m.tmdb_rating, m.tmdb_data, FILM_RATING_AGE, today))]
    films = sorted(films, key=lambda m: ("revenue" in (m.tmdb_data or {}), *order(m.tmdb_rating, m.tmdb_data)))[:FILMS_PER_DAY]
    for media, data in zip(films, await asyncio.gather(*(fetch(tmdb.get_movie_light, m.tmdb_id) for m in films))):
        if data is None:
            continue
        if data.get("vote_average"):
            media.tmdb_rating = data["vote_average"]
        if not media.runtime and data.get("runtime"):
            media.runtime = data["runtime"]
        # Box office keeps growing while a film is in cinemas: refreshed with the rating.
        media.tmdb_data = {**(media.tmdb_data or {}), **box_office_fields(data), RATED: stamp}
    await db.commit()

    shows = (await db.execute(select(Show).where(Show.tmdb_id.is_not(None)))).scalars().all()
    shows = [s for s in shows if rating_due(s.tmdb_rating, s.tmdb_data, SHOW_RATING_AGE, today)]
    shows = sorted(shows, key=lambda s: order(s.tmdb_rating, s.tmdb_data))[:SHOWS_PER_DAY]
    for show, data in zip(shows, await asyncio.gather(*(fetch(tmdb.get_show_light, s.tmdb_id) for s in shows))):
        if data is None:
            continue
        if data.get("vote_average"):
            show.tmdb_rating = data["vote_average"]
        show.tmdb_data = {**(show.tmdb_data or {}), RATED: stamp}
    await db.commit()

    # Episodes, a season at a time (one TMDB call each). Read light columns
    # first; load full rows only for the seasons picked today.
    rows = (await db.execute(
        select(Show.tmdb_id, Media.season_number, Media.runtime, Media.release_date,
               Media.tmdb_rating, Media.tmdb_data[RATED].astext)
        .join(Show, Show.id == Media.show_id)
        .where(Media.media_type == MediaType.episode, Show.tmdb_id.is_not(None),
               Media.season_number.is_not(None), Media.episode_number.is_not(None))
    )).all()
    seasons: dict[tuple[int, int], list[tuple]] = {}
    for show_tmdb, season, runtime, release, rating, rated in rows:
        seasons.setdefault((show_tmdb, season), []).append(
            (bool(runtime and rating), release, checked_on({RATED: rated})))
    no_runtime = {
        (show_tmdb, season) for show_tmdb, season, runtime, release, _, _ in rows
        if not runtime and release and release <= stamp
    }
    due_seasons = [k for k, eps in seasons.items() if season_due(eps, today)]
    # Missing runtimes first (the hours stats need them), then other gaps,
    # then the longest unchecked.
    due_seasons.sort(key=lambda k: (
        k not in no_runtime,
        not season_gaps(seasons[k], today),
        min((c or date.min for _, _, c in seasons[k]), default=date.min),
    ))
    due_seasons = due_seasons[:SEASONS_PER_DAY]

    fetched = await asyncio.gather(*(fetch(tmdb.get_season, t, n) for t, n in due_seasons))
    for (show_tmdb, season), data in zip(due_seasons, fetched):
        if data is None:
            continue
        by_number = {ep.get("episode_number"): ep for ep in data.get("episodes") or []}
        episodes = (await db.execute(
            select(Media).join(Show, Show.id == Media.show_id).where(
                Media.media_type == MediaType.episode, Show.tmdb_id == show_tmdb,
                Media.season_number == season,
            )
        )).scalars().all()
        for media in episodes:
            ep = by_number.get(media.episode_number)
            if ep:
                if ep.get("vote_average"):
                    media.tmdb_rating = ep["vote_average"]
                if not media.runtime and ep.get("runtime"):
                    media.runtime = ep["runtime"]
            media.tmdb_data = {**(media.tmdb_data or {}), RATED: stamp}
        await db.commit()
    return len(films), len(shows), len(due_seasons)


BOX_OFFICE = "box_office_checked"
BOX_OFFICE_RECENT = timedelta(days=365)
BOX_OFFICE_RECENT_AGE = timedelta(days=7)
BOX_OFFICE_AGE = timedelta(days=90)
BOX_OFFICE_LOOKUPS_PER_DAY = 25


def box_office_due(release: str | None, tmdb_data: dict | None, today: date) -> bool:
    """Never checked, or weekly for a film out in the last year (still
    earning), quarterly for the rest."""
    try:
        checked = date.fromisoformat((tmdb_data or {}).get(BOX_OFFICE) or "")
    except ValueError:
        return True
    try:
        recent = today - date.fromisoformat((release or "")[:10]) <= BOX_OFFICE_RECENT
    except ValueError:
        recent = False
    return today - checked >= (BOX_OFFICE_RECENT_AGE if recent else BOX_OFFICE_AGE)


async def refresh_box_office(db, mdb_key: str, today: date | None = None,
                             lookups: int = BOX_OFFICE_LOOKUPS_PER_DAY) -> int:
    """Store MDBList's budget and gross (mdb_budget, mdb_revenue) for films
    due, never-checked first. Returns how many films were checked."""
    from core import mdb_scores
    from models.media import Media, MediaType

    today = today or date.today()
    films = (await db.execute(
        select(Media).where(Media.media_type == MediaType.movie, Media.tmdb_id.is_not(None))
    )).scalars().all()
    films = [m for m in films if not (m.tmdb_data or {}).get("edition_of")
             and box_office_due(m.release_date, m.tmdb_data, today)]
    films.sort(key=lambda m: (m.tmdb_data or {}).get(BOX_OFFICE) or "")
    size = mdb_scores.BOX_OFFICE_BATCH
    checked = 0
    for start in range(0, min(len(films), lookups * size), size):
        batch = films[start:start + size]
        found = await mdb_scores.box_office(sorted({m.tmdb_id for m in batch}), mdb_key)
        if found is None:
            break  # out of lookups for today: carry on tomorrow
        for media in batch:
            figures = found.get(media.tmdb_id) or {"budget": None, "revenue": None}
            media.tmdb_data = {
                **(media.tmdb_data or {}),
                "mdb_budget": figures["budget"], "mdb_revenue": figures["revenue"],
                BOX_OFFICE: today.isoformat(),
            }
        await db.commit()
        checked += len(batch)
    return checked


async def metadata_gaps_loop(session_factory) -> None:
    from models.users import User
    from routers.media import check_tmdb_key, get_user_tmdb_key

    await asyncio.sleep(FIRST_RUN_DELAY)
    while True:
        try:
            async with session_factory() as db:
                api_key = None
                for uid in (await db.execute(select(User.id).order_by(User.id))).scalars().all():
                    key = await get_user_tmdb_key(db, uid)
                    if check_tmdb_key(key):
                        api_key = key
                        break
                if api_key:
                    films, shows = await fill_gaps(db, api_key)
                    if films or shows:
                        print(f"metadata gaps: filled {films} films, {shows} shows", flush=True)
                    films, shows, seasons = await refresh_ratings(db, api_key)
                    print(f"metadata gaps: ratings checked for {films} films, {shows} shows, "
                          f"{seasons} seasons", flush=True)
                from routers.canon import mdblist_key
                mdb_key = await mdblist_key(db, 1)
                if mdb_key:
                    print(f"metadata gaps: box office checked for {await refresh_box_office(db, mdb_key)} films",
                          flush=True)
        except Exception as e:  # noqa: BLE001
            print(f"metadata gaps: check failed: {e}")
        await asyncio.sleep(EVERY)
