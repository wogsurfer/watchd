"""Trending, airing today and recently added."""

import asyncio
import logging

logger = logging.getLogger(__name__)
from fastapi import Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, or_, and_, func
from sqlalchemy.orm import joinedload

from db import get_db
from models.media import Media
from models.collection import Collection
from models.base import MediaType
from core import tmdb
from core.translations import (
    get_user_metadata_language,
    get_media_translations,
    apply_media_translations,
)
from dependencies import get_current_user
from models.users import User
from models.show import Show as ShowModel

from routers.media._router import router

from routers.media.common import (
    check_tmdb_key,
    enrich_with_state,
    format_media,
    get_user_tmdb_key,
)

async def _sync_trending(
    type: MediaType,
    page: int = 1,
    api_key: str | None = None,
):
    """Fetch trending data from TMDB."""
    if not check_tmdb_key(api_key):
        return {"results": [], "page": 1, "total_pages": 1, "total_results": 0}

    try:
        if type == MediaType.movie:
            data = await tmdb.get_trending_movies(page=page, api_key=api_key)
        else:
            data = await tmdb.get_trending_shows(page=page, api_key=api_key)
        return data
    except Exception as e:
        print(f"Error fetching trending from TMDB: {e}")
        return {"results": [], "page": 1, "total_pages": 1, "total_results": 0}


@router.get("/trending/movies")
async def trending_movies(
    page: int = Query(1, ge=1),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    tmdb_key = await get_user_tmdb_key(db, current_user.id)
    data = await _sync_trending(MediaType.movie, page, api_key=tmdb_key)
    tmdb_results = data.get("results", [])

    if not tmdb_results:
        return {"page": page, "total_pages": 1, "total_results": 0, "results": []}

    tmdb_ids = [res["id"] for res in tmdb_results]
    query = (
        select(Media)
        .options(joinedload(Media.show))
        .where(Media.tmdb_id.in_(tmdb_ids), Media.media_type == MediaType.movie)
    )
    result = await db.execute(query)
    local_map = {m.tmdb_id: m for m in result.scalars().all()}

    enriched = []
    for res in tmdb_results:
        tmdb_id = res["id"]
        if tmdb_id in local_map:
            enriched.append({**format_media(local_map[tmdb_id]), "in_library": True})
        else:
            enriched.append(
                {
                    "id": None,
                    "tmdb_id": tmdb_id,
                    "type": MediaType.movie,
                    "title": res.get("title"),
                    "poster_path": tmdb.poster_url(res.get("poster_path")),
                    "release_date": res.get("release_date"),
                    "tmdb_rating": res.get("vote_average"),
                    "in_library": False,
                    "adult": res.get("adult", False),
                }
            )
    await enrich_with_state(db, current_user.id, enriched)
    return {
        "page": data.get("page", 1),
        "total_pages": data.get("total_pages", 1),
        "total_results": data.get("total_results", 0),
        "results": enriched,
    }


@router.get("/trending/shows")
async def trending_shows(
    page: int = Query(1, ge=1),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    tmdb_key = await get_user_tmdb_key(db, current_user.id)
    data = await _sync_trending(MediaType.series, page, api_key=tmdb_key)
    tmdb_results = data.get("results", [])

    if not tmdb_results:
        return {"page": page, "total_pages": 1, "total_results": 0, "results": []}

    tmdb_ids = [res["id"] for res in tmdb_results]

    # Collect which of these show TMDB IDs the user has in their library
    collected_q = await db.execute(
        select(ShowModel.tmdb_id)
        .join(Media, Media.show_id == ShowModel.id)
        .join(Collection, Collection.media_id == Media.id)
        .where(Collection.user_id == current_user.id, ShowModel.tmdb_id.in_(tmdb_ids))
        .distinct()
    )
    in_library: set[int] = {row[0] for row in collected_q.all()}

    enriched = []
    for res in tmdb_results:
        tmdb_id = res["id"]
        enriched.append(
            {
                "id": None,
                "tmdb_id": tmdb_id,
                "type": MediaType.series,
                "title": res.get("name"),
                "poster_path": tmdb.poster_url(res.get("poster_path")),
                "backdrop_path": tmdb.poster_url(res.get("backdrop_path"), size="w1280"),
                "release_date": res.get("first_air_date"),
                "tmdb_rating": res.get("vote_average"),
                "in_library": tmdb_id in in_library,
                "adult": res.get("adult", False),
            }
        )
    await enrich_with_state(db, current_user.id, enriched)
    return {
        "page": data.get("page", 1),
        "total_pages": data.get("total_pages", 1),
        "total_results": data.get("total_results", 0),
        "results": enriched,
    }


@router.get("/on-air-today")
async def on_air_today(
    page: int = Query(default=1, ge=1),
    db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user)
):
    tmdb_key = await get_user_tmdb_key(db, current_user.id)
    if not check_tmdb_key(tmdb_key):
        return {"results": [], "page": 1, "total_pages": 1, "total_results": 0}
    data = await tmdb.get_on_air_today(page=page, api_key=tmdb_key)
    results = [
        {
            "id": None,
            "tmdb_id": s.get("id"),
            "type": "series",
            "title": s.get("name"),
            "poster_path": tmdb.poster_url(s.get("poster_path")),
            "backdrop_path": tmdb.poster_url(s.get("backdrop_path"), size="w780"),
            "tmdb_rating": s.get("vote_average"),
            "release_date": s.get("first_air_date"),
        }
        for s in data.get("results", [])
    ]
    await enrich_with_state(db, current_user.id, results)
    return {
        "results": results,
        "page": data.get("page", page),
        "total_pages": data.get("total_pages", 1),
        "total_results": data.get("total_results", 0),
    }


@router.get("/airing-today/collected")
async def airing_today_collected(
    timezone: str = Query(default="UTC"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Return shows airing today on TMDB that the user has in their collection."""
    tmdb_key = await get_user_tmdb_key(db, current_user.id)
    if not check_tmdb_key(tmdb_key):
        return {"results": []}

    from datetime import datetime
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    try:
        user_tz = ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, KeyError):
        user_tz = ZoneInfo("UTC")

    today = datetime.now(user_tz).date().isoformat()

    # Collect the user's show TMDB IDs in one query
    collected_q = await db.execute(
        select(ShowModel.tmdb_id)
        .join(Media, Media.show_id == ShowModel.id)
        .join(Collection, Collection.media_id == Media.id)
        .where(Collection.user_id == current_user.id)
        .distinct()
    )
    collected_tmdb_ids: set[int] = {row[0] for row in collected_q.all()}

    if not collected_tmdb_ids:
        return {"results": []}

    # Fetch page 1 to discover total_pages, then fetch remaining pages concurrently
    try:
        first = await tmdb.get_on_air_today(page=1, api_key=tmdb_key)
    except Exception as e:
        print(f"Error fetching airing-today from TMDB: {e}")
        return {"results": []}
    total_pages = min(first.get("total_pages", 1), 20)
    all_shows = list(first.get("results", []))

    if total_pages > 1:
        pages = await asyncio.gather(
            *[tmdb.get_on_air_today(page=p, api_key=tmdb_key) for p in range(2, total_pages + 1)],
            return_exceptions=True,
        )
        for page_data in pages:
            if isinstance(page_data, Exception):
                continue
            all_shows.extend(page_data.get("results", []))

    collected_shows = [s for s in all_shows if s.get("id") in collected_tmdb_ids]

    if not collected_shows:
        return {"results": []}

    semaphore = asyncio.Semaphore(10)

    async def fetch_episode(show: dict) -> dict | None:
        async with semaphore:
            try:
                detail = await tmdb.get_show_light(show["id"], api_key=tmdb_key)
            except Exception:
                detail = {}

        episode: dict | None = None
        for candidate in (detail.get("last_episode_to_air"), detail.get("next_episode_to_air")):
            if candidate and candidate.get("air_date") == today:
                episode = candidate
                break

        show_name = show.get("name")
        if episode:
            return {
                "id": None,
                "tmdb_id": show["id"],
                "type": "episode",
                "title": episode.get("name") or show_name,
                "show_title": show_name,
                "show_tmdb_id": show["id"],
                "season_number": episode.get("season_number"),
                "episode_number": episode.get("episode_number"),
                "poster_path": tmdb.poster_url(episode.get("still_path"), size="w780")
                    or tmdb.poster_url(show.get("backdrop_path"), size="w780"),
                "backdrop_path": tmdb.poster_url(show.get("backdrop_path"), size="w780"),
                "tmdb_rating": show.get("vote_average"),
                "release_date": episode.get("air_date"),
                "adult": show.get("adult", False),
            }
        return {
            "id": None,
            "tmdb_id": show["id"],
            "type": "series",
            "title": show_name,
            "poster_path": tmdb.poster_url(show.get("poster_path")),
            "backdrop_path": tmdb.poster_url(show.get("backdrop_path"), size="w780"),
            "tmdb_rating": show.get("vote_average"),
            "release_date": show.get("first_air_date"),
            "adult": show.get("adult", False),
        }

    results = list(await asyncio.gather(*[fetch_episode(s) for s in collected_shows]))
    await enrich_with_state(db, current_user.id, results)
    return {"results": results}


@router.get("/recently-added")
async def recently_added(
    type: MediaType | None = Query(None),
    limit: int = Query(default=20, le=100),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    # Subquery: latest added_at per media for this user (deduplicates movies in both Plex+Jellyfin)
    coll_subq = (
        select(Collection.media_id, func.max(Collection.added_at).label("max_added"))
        .where(Collection.user_id == current_user.id)
        .group_by(Collection.media_id)
        .subquery()
    )
    media_filters = [
        # Exclude episodes missing season/episode numbers — they are unidentifiable
        # orphans (created by webhook before the show was synced) and cannot be displayed.
        or_(
            Media.media_type != MediaType.episode,
            and_(Media.season_number.isnot(None), Media.episode_number.isnot(None)),
        )
    ]
    if type:
        media_filters.append(Media.media_type == type)
    query = (
        select(Media)
        .join(coll_subq, coll_subq.c.media_id == Media.id)
        .options(joinedload(Media.show))
        .where(*media_filters)
        .order_by(coll_subq.c.max_added.desc())
        .limit(limit)
    )
    result = await db.execute(query)
    items = [format_media(m) for m in result.scalars().all()]
    await enrich_with_state(db, current_user.id, items)
    lang = await get_user_metadata_language(db, current_user.id)
    if lang:
        media_ids = [i["id"] for i in items if i.get("id")]
        translations = await get_media_translations(db, media_ids, lang)
        apply_media_translations(items, translations)
    return {"results": items}
