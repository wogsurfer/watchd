"""The episode strip and the ratings heatmap."""

from datetime import datetime
from fastapi import Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from models.events import WatchEvent

from db import get_db
from models.media import Media
from models.base import MediaType
from models.show import Show as ShowModel
from models.users import User
from routers.media import get_user_tmdb_key, check_tmdb_key

from dependencies import get_current_user
from core import tmdb
from routers.calendar import _cached_tvmaze_show, tvmaze_release

from core.home_time import HOME_TZ

from routers.shows._router import router

@router.get("/{series_tmdb_id}/episode-strip")
async def get_episode_strip(
    series_tmdb_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """The show page's strip: the next episode to air and the last two that
    aired, or, with nothing to come (an ended show, or no date yet), the last
    three. Times are Malta's, from TVMaze where it has them."""
    import asyncio
    from routers.history import _fill_episode_imdb_ratings

    api_key = await get_user_tmdb_key(db, current_user.id)
    if not check_tmdb_key(api_key):
        raise HTTPException(status_code=400, detail="TMDB API key not configured")
    data = await tmdb.get_show_light(series_tmdb_id, api_key=api_key)
    show = (await db.execute(select(ShowModel).where(ShowModel.tmdb_id == series_tmdb_id))).scalar_one_or_none()
    hidden = ((show.tmdb_data or {}).get("hidden_seasons") or []) if show else []
    numbers = sorted(
        s["season_number"] for s in data.get("seasons") or []
        if (s.get("season_number") or 0) > 0 and s["season_number"] not in hidden
    )
    if not numbers:
        return {"next": None, "recent": []}
    seasons = await asyncio.gather(
        *(tmdb.get_season(series_tmdb_id, n, api_key=api_key) for n in numbers[-2:]),
        return_exceptions=True,
    )
    episodes = sorted(
        (e for season in seasons if isinstance(season, dict) for e in season.get("episodes") or []),
        key=lambda e: (e.get("season_number") or 0, e.get("episode_number") or 0),
    )

    # When each lands in Malta, from TVMaze; TMDB's date alone otherwise.
    airs: dict = {}
    try:
        tvmaze = await _cached_tvmaze_show(data.get("name") or "")
        for ep in tvmaze.get("episodes") or []:
            stamp = tvmaze_release(ep, tvmaze.get("web_channel"))
            if stamp and ep.get("season") and ep.get("number"):
                airs[(ep["season"], ep["number"])] = stamp
    except Exception:
        pass

    now = datetime.now(HOME_TZ)
    def aired(e: dict) -> bool:
        stamp = airs.get((e.get("season_number"), e.get("episode_number")))
        if stamp:
            return stamp <= now
        return bool(e.get("air_date")) and e["air_date"] <= now.date().isoformat()

    past = [e for e in episodes if aired(e)]
    coming = [e for e in episodes if not aired(e) and e.get("air_date")]
    nxt = coming[0] if coming else None
    recent = list(reversed(past[-2:] if nxt else past[-3:]))

    # What you've watched, and each episode's own IMDb rating, from Watchd's episodes.
    local: dict = {}
    watched: set = set()
    if show:
        wanted = [(e["season_number"], e["episode_number"]) for e in [*recent, *([nxt] if nxt else [])]]
        rows = (await db.execute(
            select(Media).options(selectinload(Media.show)).where(
                Media.show_id == show.id, Media.media_type == MediaType.episode,
                Media.season_number.in_({s for s, _ in wanted}),
            )
        )).scalars().all()
        local = {(m.season_number, m.episode_number): m for m in rows if (m.season_number, m.episode_number) in wanted}
        await _fill_episode_imdb_ratings(db, [local[k] for k in local if k in {(e["season_number"], e["episode_number"]) for e in recent}], api_key)
        if local:
            watched = set((await db.execute(
                select(WatchEvent.media_id).where(
                    WatchEvent.user_id == current_user.id, WatchEvent.completed == True,
                    WatchEvent.media_id.in_([m.id for m in local.values()]),
                )
            )).scalars().all())

    def card(e: dict) -> dict:
        key = (e.get("season_number"), e.get("episode_number"))
        m = local.get(key)
        stamp = airs.get(key)
        return {
            "tmdb_id": e.get("id"),
            "season_number": key[0],
            "episode_number": key[1],
            "title": e.get("name"),
            # An episode yet to air rarely has a still; the show's backdrop stands in.
            "still_path": tmdb.poster_url(e.get("still_path") or data.get("backdrop_path"), size="w780") if (e.get("still_path") or data.get("backdrop_path")) else None,
            "air_date": stamp.date().isoformat() if stamp else e.get("air_date"),
            "air_time": stamp.strftime("%H:%M") if stamp else None,
            "watched": bool(m and m.id in watched),
            "imdb_rating": (m.tmdb_data or {}).get("imdb_rating") if m else None,
        }

    out = {"next": card(nxt) if nxt else None, "recent": [card(e) for e in recent]}

    # Aired episodes Watchd hasn't a rating for yet: ask IMDb (cached) directly.
    async def rate(c: dict) -> None:
        try:
            ext = await tmdb.get_episode_external_ids(series_tmdb_id, c["season_number"], c["episode_number"], api_key=api_key)
            if ext.get("imdb_id"):
                c["imdb_rating"] = await tmdb.get_imdb_rating(ext["imdb_id"])
        except Exception:
            pass
    await asyncio.gather(*(rate(c) for c in out["recent"] if c["imdb_rating"] is None))
    return out


@router.get("/{series_tmdb_id}/rating-heatmap")
async def get_rating_heatmap(
    series_tmdb_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """The show page's episode ratings heat map: every aired episode's TMDB
    rating, season by season (Specials and hidden seasons left out). Fetched
    after the page loads, so a long show never holds the page up."""
    import asyncio

    api_key = await get_user_tmdb_key(db, current_user.id)
    if not check_tmdb_key(api_key):
        raise HTTPException(status_code=400, detail="TMDB API key not configured")
    data = await tmdb.get_show_light(series_tmdb_id, api_key=api_key)
    show = (await db.execute(select(ShowModel).where(ShowModel.tmdb_id == series_tmdb_id))).scalar_one_or_none()
    hidden = ((show.tmdb_data or {}).get("hidden_seasons") or []) if show else []
    numbers = sorted(
        s["season_number"] for s in data.get("seasons") or []
        if (s.get("season_number") or 0) > 0 and s["season_number"] not in hidden
    )
    fetched = await asyncio.gather(
        *(tmdb.get_season(series_tmdb_id, n, api_key=api_key) for n in numbers),
        return_exceptions=True,
    )
    return {"seasons": heatmap_seasons(numbers, fetched, datetime.now(HOME_TZ).date().isoformat())}


def heatmap_seasons(numbers: list[int], fetched: list, today: str) -> list[dict]:
    """Each season's aired episodes with their rating (None when TMDB has no
    votes yet). A season that failed to load, or has nothing aired, is left out."""
    out = []
    for number, season in zip(numbers, fetched):
        if not isinstance(season, dict):
            continue
        episodes = [
            {
                "episode_number": e["episode_number"],
                "title": e.get("name"),
                "rating": round(e["vote_average"], 1) if e.get("vote_average") and e.get("vote_count") else None,
            }
            for e in season.get("episodes") or []
            if e.get("episode_number") is not None and e.get("air_date") and e["air_date"] <= today
        ]
        if episodes:
            out.append({"season_number": number, "episodes": episodes})
    return out
