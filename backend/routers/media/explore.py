"""Explore lists: TMDB lists, now playing, upcoming, hidden gems, top rated,
for you, streaming, new episodes and recommendations."""

import asyncio
import logging
from typing import Optional

logger = logging.getLogger(__name__)
from pydantic import BaseModel
from fastapi import Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, cast as sa_cast, Text

from db import get_db
from models.media import Media
from models.collection import Collection
from models.events import WatchEvent
from models.base import MediaType
from models.profile import UserProfileData
from core import tmdb
from dependencies import get_current_user
from models.users import User
from models.show import Show as ShowModel

from routers.media._router import router

import time as _time

from routers.media.common import (
    MOVIE_GENRE_IDS,
    MOVIE_GENRE_NAMES,
    TV_GENRE_IDS,
    TV_GENRE_NAMES,
    TV_STATUS_IDS,
    _FOR_YOU_CACHE,
    _FOR_YOU_TTL,
    _background_tasks,
    _filter_disliked,
    check_tmdb_key,
    enrich_with_state,
    get_user_tmdb_key,
)

# Explore pages hold 24 items (see frontend lib/explore.ts); with a watch
# status filter the backend pages the filtered list itself.
_EXPLORE_PER_PAGE = 24
# Unwatched filter: the filtered TMDB list walked so far, per user and query,
# so later pages carry on rather than rescan. (time, results, next TMDB page,
# TMDB page count)
_unwatched_walks: dict[tuple, tuple[float, list[dict], int, int | None]] = {}
_UNWATCHED_WALK_TTL = 600
# Watched / In progress: the user's history with its watch states, per user
# and type, so paging through it doesn't work out every title's state again.
_history_states: dict[tuple, tuple[float, list[dict], list[dict]]] = {}
_HISTORY_STATES_TTL = 300


async def _tmdb_list_page(
    type: MediaType, category: str, page: int, genre, year, min_rating, status, tmdb_key: str,
) -> dict:
    """One page of TMDB's list for Explore: discover with filters, else the category list."""
    category_sort_map = {
        "popular": "popularity.desc",
        "top_rated": "vote_average.desc",
        "trending": "popularity.desc",
    }
    if genre or year or min_rating or status:
        sort_by = category_sort_map.get(category, "popularity.desc")
        if type == MediaType.movie:
            return await tmdb.discover_movies(
                page=page,
                genre_id=MOVIE_GENRE_IDS.get(genre) if genre else None,
                year=year,
                min_rating=min_rating,
                sort_by=sort_by,
                api_key=tmdb_key,
            )
        return await tmdb.discover_shows(
            page=page,
            genre_id=TV_GENRE_IDS.get(genre) if genre else None,
            year=year,
            min_rating=min_rating,
            sort_by=sort_by,
            status=TV_STATUS_IDS.get(status) if status else None,
            api_key=tmdb_key,
        )
    if type == MediaType.movie:
        fetch = {"top_rated": tmdb.get_top_rated_movies, "trending": tmdb.get_trending_movies}.get(category, tmdb.get_popular_movies)
    elif type == MediaType.series:
        fetch = {"top_rated": tmdb.get_top_rated_shows, "trending": tmdb.get_trending_shows}.get(category, tmdb.get_popular_shows)
    else:
        return {"page": page, "total_pages": 1, "total_results": 0, "results": []}
    return await fetch(page=page, api_key=tmdb_key)


async def _library_tmdb_ids(db: AsyncSession, user_id: int, type: MediaType, tmdb_ids: list[int]) -> set[int]:
    """Which of these titles the user has anything of in their collection."""
    if not tmdb_ids:
        return set()
    if type == MediaType.series:
        q = (
            select(ShowModel.tmdb_id)
            .join(Media, Media.show_id == ShowModel.id)
            .join(Collection, Collection.media_id == Media.id)
            .where(Collection.user_id == user_id, ShowModel.tmdb_id.in_(tmdb_ids))
            .distinct()
        )
    else:
        q = (
            select(Media.tmdb_id)
            .join(Collection, Collection.media_id == Media.id)
            .where(
                Collection.user_id == user_id,
                Media.tmdb_id.in_(tmdb_ids),
                Media.media_type == MediaType.movie,
            )
            .distinct()
        )
    return {row[0] for row in (await db.execute(q)).all()}


async def _explore_items(
    db: AsyncSession, user_id: int, type: MediaType, results: list[dict], tmdb_key: str,
) -> list[dict]:
    """Poster card items for TMDB results: IMDb rating, library and Watchd state."""

    async def fetch_imdb_rating(res):
        try:
            external_ids = await tmdb.get_external_ids(
                res["id"],
                "movie" if type == MediaType.movie else "series",
                api_key=tmdb_key,
            )
            imdb_id = external_ids.get("imdb_id")
            return res["id"], await tmdb.get_imdb_rating(imdb_id) if imdb_id else None
        except Exception as e:
            print(f"IMDb rating failed for {res.get('id')}: {e}")
            return res["id"], None

    # Don't hold the page for slow ratings: whatever isn't back within 1.5s
    # keeps loading in the background and is cached for the next visit.
    imdb_tasks = [asyncio.create_task(fetch_imdb_rating(res)) for res in results]
    imdb_rating_map = {}
    if imdb_tasks:
        done, pending = await asyncio.wait(imdb_tasks, timeout=1.5)
        imdb_rating_map = dict(task.result() for task in done)
        _background_tasks.update(pending)
        for task in pending:
            task.add_done_callback(_background_tasks.discard)

    library_tmdb_ids = await _library_tmdb_ids(db, user_id, type, [r["id"] for r in results])

    enriched = [
        {
            "id": None,
            "tmdb_id": res["id"],
            "type": type,
            "title": res.get("title") or res.get("name"),
            "poster_path": tmdb.poster_url(res.get("poster_path")),
            "release_date": res.get("release_date") or res.get("first_air_date"),
            "tmdb_rating": res.get("vote_average"),
            "imdb_rating": imdb_rating_map.get(res["id"]),
            "in_library": res["id"] in library_tmdb_ids,
            "adult": res.get("adult", False),
        }
        for res in results
    ]
    await enrich_with_state(db, user_id, enriched)
    return enriched


def _watch_state_matches(item: dict, watched: str) -> bool:
    # Shows have a watched percentage; movies are watched or not.
    if item.get("type") == "series":
        pct = item.get("watch_pct") or 0
    else:
        pct = 100 if item.get("watched") else 0
    if watched == "watched":
        return pct >= 100
    if watched == "unwatched":
        return pct == 0
    if watched == "in_progress":
        return 0 < pct < 100
    return True


def _explore_page(items: list, page: int, total: int | None = None) -> dict:
    total = len(items) if total is None else total
    start = (page - 1) * _EXPLORE_PER_PAGE
    return {
        "page": page,
        "total_pages": max(1, -(-total // _EXPLORE_PER_PAGE)),
        "total_results": total,
        "results": items[start:start + _EXPLORE_PER_PAGE],
    }


async def _explore_from_history(
    db: AsyncSession, user_id: int, type: MediaType, category: str, page: int,
    genre, year, min_rating, status, watched: str, tmdb_key: str,
) -> dict:
    """Watched and In progress come from the user's own history, not TMDB's
    list, where they're a few per hundred: every title they've watched any of,
    filtered and sorted the way TMDB's list would be."""
    if type == MediaType.series:
        model = ShowModel
        watched_ids = (
            select(Media.show_id)
            .join(WatchEvent, WatchEvent.media_id == Media.id)
            .where(WatchEvent.user_id == user_id, Media.show_id.is_not(None))
        )
        q = select(
            ShowModel.tmdb_id, ShowModel.title, ShowModel.poster_path, ShowModel.first_air_date,
            ShowModel.tmdb_rating, ShowModel.status,
            ShowModel.tmdb_data["genres"], ShowModel.tmdb_data["popularity"].astext,
            ShowModel.tmdb_data["seasons"], ShowModel.tmdb_data["last_episode_to_air"],
        ).where(ShowModel.id.in_(watched_ids))
    else:
        model = Media
        watched_ids = select(WatchEvent.media_id).where(WatchEvent.user_id == user_id)
        q = select(
            Media.tmdb_id, Media.title, Media.poster_path, Media.release_date,
            Media.tmdb_rating, Media.status,
            Media.tmdb_data["genres"], Media.tmdb_data["popularity"].astext,
            sa_cast(None, Text).label("seasons"), sa_cast(None, Text).label("last_aired"),
        ).where(Media.media_type == MediaType.movie, Media.id.in_(watched_ids))
    hit = _history_states.get((user_id, type))
    if hit and _time.time() - hit[0] < _HISTORY_STATES_TTL:
        _, all_titles, states = hit
    else:
        all_titles, aired_counts = [], {}
        for tmdb_id, title, poster, aired, rating, title_status, genres, pop, seasons, last_aired in (
            await db.execute(q.where(model.tmdb_id.is_not(None)))
        ).all():
            if type == MediaType.series:
                aired_counts[tmdb_id] = _stored_aired_count(seasons, last_aired)
            try:
                pop = float(pop or 0)
            except ValueError:
                pop = 0.0
            all_titles.append({
                "id": tmdb_id, "title": title, "poster_path": poster, "release_date": aired,
                "vote_average": rating, "status": title_status, "popularity": pop,
                "genres": {g.get("name") for g in genres or [] if isinstance(g, dict)},
            })
        # States for all of them, before IMDb ratings, which are only fetched
        # for the page shown. Shows use the saved episode counts (kept fresh
        # by Progress): enrich_with_state asks TMDB about every show, which
        # for a few hundred took 20s or more.
        if type == MediaType.series:
            states = await _stored_show_states(db, user_id, aired_counts)
            states = [{"type": "series", "watch_pct": states.get(t["id"], 0)} for t in all_titles]
        else:
            # A movie is watched once a play of it completed.
            completed = set((await db.execute(
                select(Media.tmdb_id).join(WatchEvent, WatchEvent.media_id == Media.id).where(
                    WatchEvent.user_id == user_id, WatchEvent.completed == True, Media.media_type == MediaType.movie,
                ).distinct()
            )).scalars().all())
            states = [{"type": "movie", "watched": t["id"] in completed} for t in all_titles]
        _history_states[(user_id, type)] = (_time.time(), all_titles, states)

    titles = [
        t for t, st in zip(all_titles, states)
        if _watch_state_matches(st, watched)
        and (not genre or genre in t["genres"])
        and (not year or (t["release_date"] or "")[:4] == str(year))
        and (not min_rating or (t["vote_average"] or 0) >= min_rating)
        and (not status or t["status"] == status)
    ]
    if category == "top_rated":
        titles.sort(key=lambda t: -(t["vote_average"] or 0))
    else:
        titles.sort(key=lambda t: -t["popularity"])

    result = _explore_page(titles, page)
    result["results"] = await _explore_items(db, user_id, type, result["results"], tmdb_key)
    return result


def _stored_aired_count(seasons, last_aired) -> int:
    """Aired episodes from a show's saved TMDB data: whole seasons before the
    last aired episode's, plus that season up to it; else every episode."""
    seasons = [s for s in seasons or [] if isinstance(s, dict) and (s.get("season_number") or 0) > 0]
    last = last_aired if isinstance(last_aired, dict) else {}
    if isinstance(last.get("season_number"), int) and isinstance(last.get("episode_number"), int):
        return last["episode_number"] + sum(
            s.get("episode_count") or 0 for s in seasons if s["season_number"] < last["season_number"]
        )
    return sum(s.get("episode_count") or 0 for s in seasons)


async def _stored_show_states(db: AsyncSession, user_id: int, aired_counts: dict[int, int]) -> dict[int, int]:
    """Watched percentage per show (TMDB id), rounded as enrich_with_state does."""
    watched_eps = (
        select(ShowModel.tmdb_id.label("show_tmdb_id"), Media.season_number, Media.episode_number)
        .join(WatchEvent, WatchEvent.media_id == Media.id)
        .join(ShowModel, ShowModel.id == Media.show_id)
        .where(
            WatchEvent.user_id == user_id,
            WatchEvent.completed == True,
            Media.media_type == MediaType.episode,
            Media.season_number.isnot(None),
            Media.season_number != 0,
            Media.episode_number.isnot(None),
            ShowModel.tmdb_id.in_(list(aired_counts)),
        )
        .group_by(ShowModel.tmdb_id, Media.season_number, Media.episode_number)
        .subquery()
    )
    counts = dict((await db.execute(
        select(watched_eps.c.show_tmdb_id, func.count()).group_by(watched_eps.c.show_tmdb_id)
    )).all())
    pct = {}
    for tmdb_id, aired in aired_counts.items():
        w = counts.get(tmdb_id, 0)
        a = max(aired, w)
        pct[tmdb_id] = max(1, min(99, w * 100 // a)) if 0 < w < a else w * 100 // a if a else 0
    return pct


async def _explore_unwatched(
    db: AsyncSession, user_id: int, type: MediaType, category: str, page: int,
    genre, year, min_rating, status, tmdb_key: str,
) -> dict:
    """Unwatched is most of TMDB's list, so walk it in order, dropping what the
    user has watched any of, until there are enough for this page. The walk is
    kept for a few minutes so the next page carries on from there."""
    key = (user_id, type, category, genre, year, min_rating, status)
    hit = _unwatched_walks.get(key)
    if hit and _time.time() - hit[0] < _UNWATCHED_WALK_TTL:
        _, results, next_page, tmdb_pages = hit
    else:
        results, next_page, tmdb_pages = [], 1, None

    # Unwatched means none of it watched, so one set of what has been is enough.
    if type == MediaType.series:
        watched_q = (
            select(ShowModel.tmdb_id)
            .join(Media, Media.show_id == ShowModel.id)
            .join(WatchEvent, WatchEvent.media_id == Media.id)
            .where(
                WatchEvent.user_id == user_id,
                WatchEvent.completed == True,
                Media.media_type == MediaType.episode,
                Media.season_number.isnot(None),
                Media.season_number != 0,
            )
        )
    else:
        watched_q = (
            select(Media.tmdb_id)
            .join(WatchEvent, WatchEvent.media_id == Media.id)
            .where(WatchEvent.user_id == user_id, WatchEvent.completed == True, Media.media_type == MediaType.movie)
        )
    watched_tmdb_ids = set((await db.execute(watched_q.distinct())).scalars().all())

    seen = {r["id"] for r in results}
    want = page * _EXPLORE_PER_PAGE
    last_page = min(tmdb_pages or 500, 500)
    while len(results) < want and next_page <= last_page:
        # A few TMDB pages at a time; their responses are cached.
        batch = list(range(next_page, min(next_page + 4, last_page + 1)))
        pages = await asyncio.gather(*(
            _tmdb_list_page(type, category, p, genre, year, min_rating, status, tmdb_key) for p in batch
        ))
        tmdb_pages = pages[0].get("total_pages") or 1
        last_page = min(tmdb_pages, 500)
        fresh = [r for data in pages for r in data.get("results", []) if r.get("id") and r["id"] not in seen]
        seen.update(r["id"] for r in fresh)
        results = results + [r for r in fresh if r["id"] not in watched_tmdb_ids]
        next_page = batch[-1] + 1
    _unwatched_walks[key] = (_time.time(), results, next_page, tmdb_pages)

    if next_page > last_page:
        total = len(results)
    else:
        # Not walked to the end: estimate from the share kept so far.
        walked = (next_page - 1) * 20
        total = int(len(results) / max(walked, 1) * last_page * 20)
    result = _explore_page(results, page, max(total, len(results)))
    result["results"] = await _explore_items(db, user_id, type, result["results"], tmdb_key)
    return result


@router.get("/tmdb/list")
async def get_tmdb_list(
    type: MediaType = Query(...),
    category: str = Query("popular"),
    page: int = Query(1, ge=1),
    genre: str | None = Query(None),
    year: int | None = Query(None),
    min_rating: float | None = Query(None),
    status: str | None = Query(None),
    watched: str | None = Query(None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """A page of TMDB's list for Explore: TMDB's own page of 20, or with a
    watch status filter, the filtered list in pages of 24."""
    try:
        tmdb_key = await get_user_tmdb_key(db, current_user.id)

        if not check_tmdb_key(tmdb_key):
            return {
                "page": page,
                "total_pages": 1,
                "total_results": 0,
                "results": [],
            }

        if watched in ("watched", "in_progress"):
            return await _explore_from_history(
                db, current_user.id, type, category, page, genre, year, min_rating, status, watched, tmdb_key,
            )
        if watched == "unwatched":
            return await _explore_unwatched(
                db, current_user.id, type, category, page, genre, year, min_rating, status, tmdb_key,
            )

        data = await _tmdb_list_page(type, category, page, genre, year, min_rating, status, tmdb_key)
        return {
            "page": data.get("page", page),
            "total_pages": data.get("total_pages", 1),
            "total_results": data.get("total_results", 0),
            "results": await _explore_items(db, current_user.id, type, data.get("results", []), tmdb_key),
        }

    except Exception as e:
        print(f"Error fetching TMDB list: {e}")

        return {
            "page": page,
            "total_pages": 1,
            "total_results": 0,
            "results": [],
        }


class CollectSeasonRequest(BaseModel):
    series_tmdb_id: int
    season_number: int
    episode_order: Optional[str] = None


def _enrich_movie_list(results: list[dict], library_ids: set[int]) -> list[dict]:
    return [
        {
            "id": None,
            "tmdb_id": r["id"],
            "type": MediaType.movie,
            "title": r.get("title"),
            "poster_path": tmdb.poster_url(r.get("poster_path")),
            "backdrop_path": tmdb.poster_url(r.get("backdrop_path"), size="w1280"),
            "release_date": r.get("release_date"),
            "tmdb_rating": r.get("vote_average"),
            "in_library": r["id"] in library_ids,
            "adult": r.get("adult", False),
        }
        for r in results if r.get("id")
    ]


def _enrich_show_list(results: list[dict], library_ids: set[int]) -> list[dict]:
    return [
        {
            "id": None,
            "tmdb_id": r["id"],
            "type": MediaType.series,
            "title": r.get("name"),
            "poster_path": tmdb.poster_url(r.get("poster_path")),
            "backdrop_path": tmdb.poster_url(r.get("backdrop_path"), size="w1280"),
            "release_date": r.get("first_air_date"),
            "tmdb_rating": r.get("vote_average"),
            "in_library": r["id"] in library_ids,
            "adult": r.get("adult", False),
        }
        for r in results if r.get("id")
    ]


async def _movie_library_ids(db: AsyncSession, user_id: int, tmdb_ids: list[int]) -> set[int]:
    q = await db.execute(
        select(Media.tmdb_id)
        .join(Collection, Collection.media_id == Media.id)
        .where(Collection.user_id == user_id, Media.tmdb_id.in_(tmdb_ids), Media.media_type == MediaType.movie)
        .distinct()
    )
    return {row[0] for row in q.all()}


async def _show_library_ids(db: AsyncSession, user_id: int, tmdb_ids: list[int]) -> set[int]:
    q = await db.execute(
        select(ShowModel.tmdb_id)
        .join(Media, Media.show_id == ShowModel.id)
        .join(Collection, Collection.media_id == Media.id)
        .where(Collection.user_id == user_id, ShowModel.tmdb_id.in_(tmdb_ids))
        .distinct()
    )
    return {row[0] for row in q.all()}


@router.get("/now-playing")
async def now_playing(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    tmdb_key = await get_user_tmdb_key(db, current_user.id)
    if not check_tmdb_key(tmdb_key):
        return {"results": []}
    try:
        data = await tmdb.get_now_playing(api_key=tmdb_key)
        results = data.get("results", [])
        ids = [r["id"] for r in results if r.get("id")]
        lib = await _movie_library_ids(db, current_user.id, ids)
        items = _enrich_movie_list(results, lib)
        await enrich_with_state(db, current_user.id, items)
        return {"results": items}
    except Exception:
        return {"results": []}


@router.get("/trending/trailers")
async def trending_trailers(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    tmdb_key = await get_user_tmdb_key(db, current_user.id)
    if not check_tmdb_key(tmdb_key):
        return {"results": []}
    try:
        data = await tmdb.get_trending_movies(time_window="week", api_key=tmdb_key)
        movies = data.get("results", [])[:16]

        async def fetch_trailer(movie: dict) -> dict | None:
            try:
                vdata = await tmdb.get_movie_videos(movie["id"], api_key=tmdb_key)
                videos = vdata.get("results", [])
                trailer = next(
                    (v for v in videos if v.get("site") == "YouTube" and v.get("type") == "Trailer" and v.get("official")),
                    next((v for v in videos if v.get("site") == "YouTube" and v.get("type") == "Trailer"), None),
                )
                if not trailer:
                    return None
                return {
                    "tmdb_id": movie["id"],
                    "title": movie.get("title") or movie.get("name"),
                    "poster_path": tmdb.poster_url(movie.get("poster_path")),
                    "backdrop_path": tmdb.poster_url(movie.get("backdrop_path"), size="w780"),
                    "release_date": movie.get("release_date"),
                    "trailer_key": trailer["key"],
                    "trailer_name": trailer.get("name", ""),
                }
            except Exception:
                return None

        results_raw = await asyncio.gather(*[fetch_trailer(m) for m in movies])
        results = [r for r in results_raw if r is not None]
        return {"results": results}
    except Exception:
        return {"results": []}


@router.get("/upcoming")
async def upcoming_movies(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    tmdb_key = await get_user_tmdb_key(db, current_user.id)
    if not check_tmdb_key(tmdb_key):
        return {"results": []}
    try:
        data = await tmdb.get_upcoming_movies(api_key=tmdb_key)
        results = data.get("results", [])
        ids = [r["id"] for r in results if r.get("id")]
        lib = await _movie_library_ids(db, current_user.id, ids)
        items = _enrich_movie_list(results, lib)
        await enrich_with_state(db, current_user.id, items)
        return {"results": items}
    except Exception:
        return {"results": []}


@router.get("/on-air-this-week")
async def on_air_this_week(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    tmdb_key = await get_user_tmdb_key(db, current_user.id)
    if not check_tmdb_key(tmdb_key):
        return {"results": []}
    try:
        data = await tmdb.get_on_air_this_week(api_key=tmdb_key)
        results = data.get("results", [])
        ids = [r["id"] for r in results if r.get("id")]
        lib = await _show_library_ids(db, current_user.id, ids)
        items = _enrich_show_list(results, lib)
        await enrich_with_state(db, current_user.id, items)
        return {"results": items}
    except Exception:
        return {"results": []}


@router.get("/hidden-gems")
async def hidden_gems(
    type: MediaType = Query(MediaType.movie),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    import random
    tmdb_key = await get_user_tmdb_key(db, current_user.id)
    if not check_tmdb_key(tmdb_key):
        return {"results": []}
    try:
        page = random.randint(1, 5)
        if type == MediaType.movie:
            data = await tmdb.discover_movies(
                page=page, sort_by="vote_average.desc",
                min_rating=7.5, vote_count_min=150, vote_count_max=3000,
                api_key=tmdb_key,
            )
            results = data.get("results", [])
            ids = [r["id"] for r in results if r.get("id")]
            lib = await _movie_library_ids(db, current_user.id, ids)
            items = _enrich_movie_list(results, lib)
            await enrich_with_state(db, current_user.id, items)
            return {"results": items}
        else:
            data = await tmdb.discover_shows(
                page=page, sort_by="vote_average.desc",
                min_rating=7.5, vote_count_min=150, vote_count_max=3000,
                api_key=tmdb_key,
            )
            results = data.get("results", [])
            ids = [r["id"] for r in results if r.get("id")]
            lib = await _show_library_ids(db, current_user.id, ids)
            items = _enrich_show_list(results, lib)
            await enrich_with_state(db, current_user.id, items)
            return {"results": items}
    except Exception:
        return {"results": []}


@router.get("/top-rated-movies")
async def top_rated_movies(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    tmdb_key = await get_user_tmdb_key(db, current_user.id)
    if not check_tmdb_key(tmdb_key):
        return {"results": []}
    try:
        data = await tmdb.get_top_rated_movies(api_key=tmdb_key)
        results = data.get("results", [])
        ids = [r["id"] for r in results if r.get("id")]
        lib = await _movie_library_ids(db, current_user.id, ids)
        items = _enrich_movie_list(results, lib)
        await enrich_with_state(db, current_user.id, items)
        return {"results": items}
    except Exception:
        return {"results": []}


@router.get("/top-rated-shows")
async def top_rated_shows(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    tmdb_key = await get_user_tmdb_key(db, current_user.id)
    if not check_tmdb_key(tmdb_key):
        return {"results": []}
    try:
        data = await tmdb.get_top_rated_shows(api_key=tmdb_key)
        results = data.get("results", [])
        ids = [r["id"] for r in results if r.get("id")]
        lib = await _show_library_ids(db, current_user.id, ids)
        items = _enrich_show_list(results, lib)
        await enrich_with_state(db, current_user.id, items)
        return {"results": items}
    except Exception:
        return {"results": []}


# TMDB watch provider IDs for reference:
# Netflix=8, Amazon Prime=9, Apple TV+=350, Disney+=337, Max=1899, Hulu=15
@router.get("/for-you")
async def for_you(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    import random

    cached = _FOR_YOU_CACHE.get(current_user.id)
    if cached and (_time.monotonic() - cached[0]) < _FOR_YOU_TTL:
        return cached[1]

    tmdb_key = await get_user_tmdb_key(db, current_user.id)
    if not check_tmdb_key(tmdb_key):
        return {"results": []}

    profile_q = await db.execute(
        select(UserProfileData).where(UserProfileData.user_id == current_user.id)
    )
    profile = profile_q.scalar_one_or_none()

    if not profile:
        return {"results": []}

    movie_genres = profile.movie_genres or []
    show_genres = profile.show_genres or []
    disliked_genres: set[str] = set(profile.disliked_genres or [])
    language: str | None = getattr(profile, "content_language", None)

    if not movie_genres and not show_genres:
        return {"results": []}

    selected_movie_genres = random.sample(movie_genres, min(2, len(movie_genres)))
    selected_show_genres = random.sample(show_genres, min(2, len(show_genres)))

    movie_coros = []
    show_coros = []

    for genre_name in selected_movie_genres:
        genre_id = MOVIE_GENRE_IDS.get(genre_name)
        if genre_id:
            movie_coros.append(tmdb.discover_movies(
                genre_id=genre_id,
                sort_by="popularity.desc",
                with_original_language=language,
                api_key=tmdb_key,
            ))

    for genre_name in selected_show_genres:
        genre_id = TV_GENRE_IDS.get(genre_name)
        if genre_id:
            show_coros.append(tmdb.discover_shows(
                genre_id=genre_id,
                sort_by="popularity.desc",
                with_original_language=language,
                api_key=tmdb_key,
            ))

    if not movie_coros and not show_coros:
        return {"results": []}

    all_results = await asyncio.gather(*(movie_coros + show_coros), return_exceptions=True)

    num_movie_coros = len(movie_coros)
    movie_raw: list[dict] = []
    show_raw: list[dict] = []

    for i, res in enumerate(all_results):
        if isinstance(res, Exception):
            continue
        raw = res.get("results", [])[:8]
        if i < num_movie_coros:
            movie_raw.extend(raw)
        else:
            show_raw.extend(raw)

    movie_liked_set = set(movie_genres)
    show_liked_set = set(show_genres)

    seen: set[int] = set()
    unique_movies: list[dict] = []
    for r in _filter_disliked(movie_raw, disliked_genres, movie_liked_set, MOVIE_GENRE_NAMES):
        rid = r.get("id")
        if rid and rid not in seen:
            seen.add(rid)
            unique_movies.append(r)

    seen2: set[int] = set()
    unique_shows: list[dict] = []
    for r in _filter_disliked(show_raw, disliked_genres, show_liked_set, TV_GENRE_NAMES):
        rid = r.get("id")
        if rid and rid not in seen2:
            seen2.add(rid)
            unique_shows.append(r)

    movie_ids = [r["id"] for r in unique_movies]
    show_ids = [r["id"] for r in unique_shows]

    movie_lib = await _movie_library_ids(db, current_user.id, movie_ids) if movie_ids else set()
    show_lib = await _show_library_ids(db, current_user.id, show_ids) if show_ids else set()

    movie_items = _enrich_movie_list(unique_movies, movie_lib)
    show_items = _enrich_show_list(unique_shows, show_lib)

    combined = movie_items + show_items
    random.shuffle(combined)

    await enrich_with_state(db, current_user.id, combined)
    unwatched = [item for item in combined if not item.get("watched")]
    result = {"results": unwatched[:20]}
    _FOR_YOU_CACHE[current_user.id] = (_time.monotonic(), result)
    return result


@router.get("/streaming")
async def streaming(
    provider_id: int,
    type: MediaType = Query(MediaType.movie),
    watch_region: str = Query("US"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    tmdb_key = await get_user_tmdb_key(db, current_user.id)
    if not check_tmdb_key(tmdb_key):
        return {"results": []}
    try:
        if type == MediaType.movie:
            data = await tmdb.discover_movies(
                watch_provider_id=provider_id,
                watch_region=watch_region,
                api_key=tmdb_key,
            )
            results = data.get("results", [])
            ids = [r["id"] for r in results if r.get("id")]
            lib = await _movie_library_ids(db, current_user.id, ids)
            items = _enrich_movie_list(results, lib)
        else:
            data = await tmdb.discover_shows(
                watch_provider_id=provider_id,
                watch_region=watch_region,
                api_key=tmdb_key,
            )
            results = data.get("results", [])
            ids = [r["id"] for r in results if r.get("id")]
            lib = await _show_library_ids(db, current_user.id, ids)
            items = _enrich_show_list(results, lib)
        await enrich_with_state(db, current_user.id, items)
        return {"results": items}
    except Exception:
        return {"results": []}


@router.get("/new-episodes")
async def new_episodes(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    tmdb_key = await get_user_tmdb_key(db, current_user.id)
    if not check_tmdb_key(tmdb_key):
        return {"results": []}
    try:
        data = await tmdb.get_on_air_this_week(api_key=tmdb_key)
        results = data.get("results", [])
        ids = [r["id"] for r in results if r.get("id")]
        lib = await _show_library_ids(db, current_user.id, ids)
        items = _enrich_show_list(results, lib)
        await enrich_with_state(db, current_user.id, items)
        # Only return shows the user has in their library
        library_items = [i for i in items if i.get("in_library")]
        return {"results": library_items}
    except Exception:
        return {"results": []}



async def recommended(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    import random
    tmdb_key = await get_user_tmdb_key(db, current_user.id)
    if not check_tmdb_key(tmdb_key):
        return {"results": []}

    profile_q = await db.execute(select(UserProfileData).where(UserProfileData.user_id == current_user.id))
    _rec_profile = profile_q.scalar_one_or_none()
    _rec_disliked: set[str] = set(_rec_profile.disliked_genres or []) if _rec_profile else set()
    _rec_movie_liked: set[str] = set(_rec_profile.movie_genres or []) if _rec_profile else set()
    _rec_show_liked: set[str] = set(_rec_profile.show_genres or []) if _rec_profile else set()

    # Bulk-load all collected IDs for filtering later
    all_movie_ids_q = await db.execute(
        select(Media.tmdb_id)
        .join(Collection, Collection.media_id == Media.id)
        .where(Collection.user_id == current_user.id, Media.media_type == MediaType.movie)
        .distinct()
    )
    all_collected_movie_ids: set[int] = {row[0] for row in all_movie_ids_q.all()}

    all_show_ids_q = await db.execute(
        select(ShowModel.tmdb_id)
        .join(Media, Media.show_id == ShowModel.id)
        .join(Collection, Collection.media_id == Media.id)
        .where(Collection.user_id == current_user.id)
        .distinct()
    )
    all_collected_show_ids: set[int] = {row[0] for row in all_show_ids_q.all()}

    if not all_collected_movie_ids and not all_collected_show_ids:
        return {"results": []}

    # Sample seed items from most recently added
    recent_movies_q = await db.execute(
        select(Media.tmdb_id)
        .join(Collection, Collection.media_id == Media.id)
        .where(Collection.user_id == current_user.id, Media.media_type == MediaType.movie)
        .order_by(Collection.added_at.desc())
        .limit(10)
    )
    recent_movie_ids = [row[0] for row in recent_movies_q.all()]

    recent_shows_q = await db.execute(
        select(ShowModel.tmdb_id)
        .join(Media, Media.show_id == ShowModel.id)
        .join(Collection, Collection.media_id == Media.id)
        .where(Collection.user_id == current_user.id)
        .order_by(Collection.added_at.desc())
        .distinct()
        .limit(5)
    )
    recent_show_ids = [row[0] for row in recent_shows_q.all()]

    seed_movies = random.sample(recent_movie_ids, min(3, len(recent_movie_ids)))
    seed_shows = random.sample(recent_show_ids, min(2, len(recent_show_ids)))

    semaphore = asyncio.Semaphore(10)

    async def fetch_recs(tmdb_id: int, is_show: bool) -> list[dict]:
        async with semaphore:
            try:
                if is_show:
                    data = await tmdb.get_show_recommendations(tmdb_id, api_key=tmdb_key)
                else:
                    data = await tmdb.get_movie_recommendations(tmdb_id, api_key=tmdb_key)
                return data.get("results", [])
            except Exception:
                return []

    all_results = await asyncio.gather(
        *[fetch_recs(mid, False) for mid in seed_movies],
        *[fetch_recs(sid, True) for sid in seed_shows],
    )

    seen: set[int] = set()
    enriched: list[dict] = []
    n_movies = len(seed_movies)

    for i, batch in enumerate(all_results):
        is_show = i >= n_movies
        name_map = TV_GENRE_NAMES if is_show else MOVIE_GENRE_NAMES
        liked_set = _rec_show_liked if is_show else _rec_movie_liked
        filtered_batch = _filter_disliked(batch, _rec_disliked, liked_set, name_map)
        for item in filtered_batch:
            tmdb_id = item.get("id")
            if not tmdb_id or tmdb_id in seen:
                continue
            seen.add(tmdb_id)
            if is_show and tmdb_id in all_collected_show_ids:
                continue
            if not is_show and tmdb_id in all_collected_movie_ids:
                continue
            if is_show:
                external_ids = await tmdb.get_external_ids(tmdb_id, api_key=tmdb_key)
                imdb_id = external_ids.get("imdb_id")
                imdb_rating = await tmdb.get_imdb_rating(imdb_id) if imdb_id else None

                enriched.append({
                    "id": None,
                    "tmdb_id": tmdb_id,
                    "type": MediaType.series,
                    "title": item.get("name"),
                    "poster_path": tmdb.poster_url(item.get("poster_path")),
                    "release_date": item.get("first_air_date"),
                    "tmdb_rating": item.get("vote_average"),
                    "imdb_rating": imdb_rating,
                    "in_library": False,
                    "adult": item.get("adult", False),
                })
            else:
                external_ids = await tmdb.get_external_ids(tmdb_id, api_key=tmdb_key)
                imdb_id = external_ids.get("imdb_id")
                imdb_rating = await tmdb.get_imdb_rating(imdb_id) if imdb_id else None

                enriched.append({
                    "id": None,
                    "tmdb_id": tmdb_id,
                    "type": MediaType.movie,
                    "title": item.get("title"),
                    "poster_path": tmdb.poster_url(item.get("poster_path")),
                    "release_date": item.get("release_date"),
                    "tmdb_rating": item.get("vote_average"),
                    "imdb_rating": imdb_rating,
                    "in_library": False,
                    "adult": item.get("adult", False),
                })

    random.shuffle(enriched)
    final = enriched[:20]
    await enrich_with_state(db, current_user.id, final)
    return {"results": final}
