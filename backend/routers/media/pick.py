"""Pick something to watch for me."""

import asyncio
import logging

logger = logging.getLogger(__name__)
from fastapi import Depends, Query, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from db import get_db
from models.media import Media
from models.collection import Collection, CollectionFile
from models.connections import MediaServerConnection
from models.events import WatchEvent
from models.base import MediaType
from models.profile import UserProfileData
from core import tmdb
from dependencies import get_current_user
from models.users import User
from models.show import Show as ShowModel

from routers.media._router import router

from routers.media.common import (
    MOVIE_GENRE_IDS,
    TV_GENRE_IDS,
    check_tmdb_key,
    get_user_tmdb_key,
)

def _normalize_path(path: str | None, size: str = "w500") -> str | None:
    if not path:
        return None
    if path.startswith("http"):
        return path
    return tmdb.poster_url(path, size=size)


@router.get("/pick")
async def pick_for_me(
    type: str = Query("movie"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    import random

    if type not in ("movie", "series"):
        raise HTTPException(status_code=400, detail="type must be 'movie' or 'series'")

    tmdb_key = await get_user_tmdb_key(db, current_user.id)

    profile_q = await db.execute(select(UserProfileData).where(UserProfileData.user_id == current_user.id))
    profile = profile_q.scalar_one_or_none()

    conns_q = await db.execute(select(MediaServerConnection).where(MediaServerConnection.user_id == current_user.id))
    connections = conns_q.scalars().all()

    streaming_ids = [int(s) for s in (profile.streaming_services or [])] if profile else []
    region = (profile.country if profile and profile.country else None) or "US"
    has_media_server = bool(connections)

    if not streaming_ids and not has_media_server:
        raise HTTPException(status_code=400, detail="no_sources")

    # ── Watched IDs ────────────────────────────────────────────────────────
    if type == "movie":
        wq = await db.execute(
            select(Media.tmdb_id)
            .join(WatchEvent, WatchEvent.media_id == Media.id)
            .where(WatchEvent.user_id == current_user.id, Media.media_type == MediaType.movie)
            .distinct()
        )
    else:
        wq = await db.execute(
            select(ShowModel.tmdb_id)
            .join(Media, Media.show_id == ShowModel.id)
            .join(WatchEvent, WatchEvent.media_id == Media.id)
            .where(WatchEvent.user_id == current_user.id)
            .distinct()
        )
    watched_ids: set[int] = {r[0] for r in wq.all()}

    # ── Collection pool (unwatched) ────────────────────────────────────────
    collection_items: list[dict] = []
    if has_media_server:
        if type == "movie":
            cq = await db.execute(
                select(Media.tmdb_id, Media.title, Media.poster_path, Media.backdrop_path,
                       Media.release_date, Media.tmdb_rating, Media.overview)
                .join(Collection, Collection.media_id == Media.id)
                .where(Collection.user_id == current_user.id, Media.media_type == MediaType.movie)
                .where(Media.tmdb_id.notin_(watched_ids))
                .distinct()
            )
            collection_items = [
                {
                    "tmdb_id": r[0], "type": "movie", "title": r[1],
                    "poster_path": _normalize_path(r[2]),
                    "backdrop_path": _normalize_path(r[3], "w1280"),
                    "release_date": r[4], "tmdb_rating": r[5],
                    "overview": r[6], "in_library": True,
                }
                for r in cq.all() if r[0] and r[0] not in watched_ids
            ]
        else:
            cq = await db.execute(
                select(ShowModel.tmdb_id, ShowModel.title, ShowModel.poster_path,
                       ShowModel.backdrop_path, ShowModel.first_air_date,
                       ShowModel.tmdb_rating, ShowModel.overview)
                .join(Media, Media.show_id == ShowModel.id)
                .join(Collection, Collection.media_id == Media.id)
                .where(Collection.user_id == current_user.id)
                .where(ShowModel.tmdb_id.notin_(watched_ids))
                .distinct()
            )
            collection_items = [
                {
                    "tmdb_id": r[0], "type": "series", "title": r[1],
                    "poster_path": _normalize_path(r[2]),
                    "backdrop_path": _normalize_path(r[3], "w1280"),
                    "release_date": r[4], "tmdb_rating": r[5],
                    "overview": r[6], "in_library": True,
                }
                for r in cq.all() if r[0] and r[0] not in watched_ids
            ]

    # ── Streaming pool (progressive fallback) ─────────────────────────────
    streaming_candidates: list[dict] = []
    if streaming_ids and check_tmdb_key(tmdb_key):
        disliked: set[str] = set(profile.disliked_genres or []) if profile else set()
        user_genres = ((profile.movie_genres if type == "movie" else profile.show_genres) or []) if profile else []
        genre_map = MOVIE_GENRE_IDS if type == "movie" else TV_GENRE_IDS
        genre_ids = [genre_map[g] for g in user_genres if g in genre_map]

        tiers = [
            {"genre_ids": genre_ids[:3], "min_rating": 6.0},
            {"genre_ids": [], "min_rating": 6.0},
            {"genre_ids": [], "min_rating": None},
        ]

        for tier in tiers:
            if len(streaming_candidates) + len(collection_items) >= 15:
                break
            coros = []
            for pid in streaming_ids:
                kwargs: dict = dict(watch_provider_id=pid, watch_region=region, api_key=tmdb_key)
                if tier["min_rating"]:
                    kwargs["min_rating"] = tier["min_rating"]
                if tier["genre_ids"]:
                    for gid in tier["genre_ids"]:
                        fn = tmdb.discover_movies if type == "movie" else tmdb.discover_shows
                        coros.append(fn(genre_id=gid, **kwargs))
                else:
                    fn = tmdb.discover_movies if type == "movie" else tmdb.discover_shows
                    coros.append(fn(**kwargs))

            if coros:
                results_list = await asyncio.gather(*coros, return_exceptions=True)
                for res in results_list:
                    if isinstance(res, Exception):
                        continue
                    for r in res.get("results", []):
                        tid = r.get("id")
                        if tid and tid not in watched_ids:
                            streaming_candidates.append(r)

    # ── Combine & deduplicate ──────────────────────────────────────────────
    genre_id_map = {v: k for k, v in (MOVIE_GENRE_IDS if type == "movie" else TV_GENRE_IDS).items()}

    seen: set[int] = set()
    all_candidates: list[dict] = []

    for item in collection_items:
        if item["tmdb_id"] not in seen:
            seen.add(item["tmdb_id"])
            all_candidates.append(item)

    for r in streaming_candidates:
        tid = r.get("id")
        if tid and tid not in seen and tid not in watched_ids:
            seen.add(tid)
            all_candidates.append({
                "tmdb_id": tid,
                "type": type,
                "title": r.get("title") if type == "movie" else r.get("name"),
                "poster_path": tmdb.poster_url(r.get("poster_path")),
                "backdrop_path": tmdb.poster_url(r.get("backdrop_path"), size="w1280"),
                "release_date": r.get("release_date") if type == "movie" else r.get("first_air_date"),
                "tmdb_rating": r.get("vote_average"),
                "overview": r.get("overview"),
                "in_library": False,
                "genres": [genre_id_map[gid] for gid in r.get("genre_ids", []) if gid in genre_id_map],
                "adult": r.get("adult", False),
            })

    if not all_candidates:
        raise HTTPException(status_code=404, detail="no_results")

    liked_set = set(user_genres)
    if disliked or liked_set:
        weights = []
        for item in all_candidates:
            item_genres: list[str] = item.get("genres") or []
            score = 1.0
            for g in item_genres:
                if g in liked_set:
                    score += 2.0
                elif g in disliked:
                    score -= 1.5
            weights.append(max(0.05, score))
        pick = random.choices(all_candidates, weights=weights, k=1)[0]
    else:
        pick = random.choice(all_candidates)

    # ── Fetch genres from local DB for the picked item ─────────────────────
    if not pick.get("genres"):
        if type == "movie":
            genres_q = await db.execute(
                select(Media.tmdb_data).where(
                    Media.tmdb_id == pick["tmdb_id"], Media.media_type == MediaType.movie
                ).limit(1)
            )
        else:
            genres_q = await db.execute(
                select(ShowModel.tmdb_data).where(ShowModel.tmdb_id == pick["tmdb_id"]).limit(1)
            )
        row = genres_q.scalar_one_or_none()
        if row:
            pick["genres"] = (row or {}).get("genres", [])

    # ── Enrich pick: overview + watch providers ────────────────────────────
    sources: list[dict] = []
    if check_tmdb_key(tmdb_key):
        try:
            if not pick.get("overview") or not pick.get("genres"):
                if type == "movie":
                    details = await tmdb.get_movie(pick["tmdb_id"], api_key=tmdb_key)
                else:
                    details = await tmdb.get_show(pick["tmdb_id"], api_key=tmdb_key)
                if not pick.get("overview"):
                    pick["overview"] = details.get("overview")
                if not pick.get("genres"):
                    pick["genres"] = [g["name"] for g in details.get("genres", [])]

            if type == "movie":
                providers_data = await tmdb.get_movie_watch_providers(pick["tmdb_id"], api_key=tmdb_key)
            else:
                providers_data = await tmdb.get_show_watch_providers(pick["tmdb_id"], api_key=tmdb_key)

            region_providers = providers_data.get("results", {}).get(region, {})
            flatrate = region_providers.get("flatrate", [])
            str_streaming_ids = [str(s) for s in streaming_ids]
            for p in flatrate:
                if str(p.get("provider_id", "")) in str_streaming_ids:
                    sources.append({
                        "type": "streaming",
                        "name": p.get("provider_name"),
                        "logo": f"https://image.tmdb.org/t/p/w45{p['logo_path']}" if p.get("logo_path") else None,
                    })
        except Exception:
            pass

    if pick.get("in_library"):
        if type == "movie":
            cf_conn_q = await db.execute(
                select(MediaServerConnection)
                .join(CollectionFile, CollectionFile.connection_id == MediaServerConnection.id)
                .join(Collection, Collection.id == CollectionFile.collection_id)
                .join(Media, Media.id == Collection.media_id)
                .where(
                    Media.tmdb_id == pick["tmdb_id"],
                    Media.media_type == MediaType.movie,
                    Collection.user_id == current_user.id,
                    CollectionFile.connection_id.isnot(None),
                )
                .group_by(MediaServerConnection.id)
            )
        else:
            cf_conn_q = await db.execute(
                select(MediaServerConnection)
                .join(CollectionFile, CollectionFile.connection_id == MediaServerConnection.id)
                .join(Collection, Collection.id == CollectionFile.collection_id)
                .join(Media, Media.id == Collection.media_id)
                .join(ShowModel, ShowModel.id == Media.show_id)
                .where(
                    ShowModel.tmdb_id == pick["tmdb_id"],
                    Collection.user_id == current_user.id,
                    CollectionFile.connection_id.isnot(None),
                )
                .group_by(MediaServerConnection.id)
            )
        seen_conn_ids: set[int] = set()
        for c in cf_conn_q.scalars().all():
            if c.id not in seen_conn_ids:
                seen_conn_ids.add(c.id)
                sources.append({"type": c.type, "name": c.name or c.type.title(), "logo": None})

    pick["sources"] = sources
    return pick
