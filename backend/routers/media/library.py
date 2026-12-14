"""Your library listing and search: /media, /media/years, IMDb and TVDB lookups."""

import asyncio
import logging

logger = logging.getLogger(__name__)
from fastapi import Depends, Query, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, or_, func, cast as sa_cast, Text
from sqlalchemy.orm import joinedload

from db import get_db
from models.media import Media
from models.collection import Collection
from models.events import WatchEvent
from models.base import MediaType
from core import tmdb
from core.translations import (
    get_user_metadata_language,
    get_media_translations,
    apply_media_translations,
)
from dependencies import get_current_user
from models.users import User

from routers.media._router import router

from routers.media.common import (
    check_tmdb_key,
    enrich_with_state,
    format_media,
    get_user_tmdb_key,
)

@router.get("")
async def list_media(
    type: MediaType | None = Query(None),
    sort: str = Query(default="created_at"),
    page: int = Query(1, ge=1),
    page_size: int = Query(30, ge=1, le=100),
    genre: list[str] = Query(default=[]),
    year: list[int] = Query(default=[]),
    watched: list[str] = Query(default=[]),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    offset = (page - 1) * page_size

    filters = [Collection.user_id == current_user.id]
    if type:
        filters.append(Media.media_type == type)
    if genre:
        filters.append(or_(*[
            sa_cast(Media.tmdb_data["genres"], Text).contains(f'"{g}"') for g in genre
        ]))
    if year:
        filters.append(or_(*[Media.release_date.like(f'{y}%') for y in year]))
    watched_states = set(watched)
    if watched_states and watched_states != {"watched", "unwatched"}:
        watched_exists = (
            select(WatchEvent.id)
            .where(WatchEvent.media_id == Media.id, WatchEvent.user_id == current_user.id, WatchEvent.completed == True)
            .exists()
        )
        filters.append(watched_exists if "watched" in watched_states else ~watched_exists)

    base_query = (
        select(Media)
        .options(joinedload(Media.show))
        .join(Collection, Collection.media_id == Media.id)
        .where(*filters)
    )

    # Count total
    count_query = (
        select(func.count())
        .select_from(Media)
        .join(Collection, Collection.media_id == Media.id)
        .where(*filters)
    )
    total_result = await db.execute(count_query)
    total_count = total_result.scalar_one()
    total_pages = (total_count + page_size - 1) // page_size

    # Sort and Paginate
    if sort == "last_watched":
        last_watched_sq = (
            select(WatchEvent.media_id, func.max(WatchEvent.watched_at).label("last_watched_at"))
            .where(WatchEvent.user_id == current_user.id)
            .group_by(WatchEvent.media_id)
            .subquery()
        )
        query = (
            base_query
            .outerjoin(last_watched_sq, last_watched_sq.c.media_id == Media.id)
            .order_by(last_watched_sq.c.last_watched_at.desc().nulls_last())
            .offset(offset).limit(page_size)
        )
    else:
        sort_map = {
            "rating": Media.tmdb_rating.desc().nulls_last(),
            "release_date": Media.release_date.desc().nulls_last(),
            "title": func.lower(Media.title).asc(),
            "created_at": Collection.added_at.desc(),
        }
        order = sort_map.get(sort, Collection.added_at.desc())
        query = base_query.order_by(order).offset(offset).limit(page_size)
    result = await db.execute(query)
    items = result.scalars().all()

    results = [format_media(m) for m in items]
    await enrich_with_state(db, current_user.id, results)
    lang = await get_user_metadata_language(db, current_user.id)
    if lang:
        media_ids = [r["id"] for r in results if r.get("id")]
        translations = await get_media_translations(db, media_ids, lang)
        apply_media_translations(results, translations)
    return {
        "page": page,
        "page_size": page_size,
        "total_results": total_count,
        "total_pages": total_pages,
        "results": results,
    }


@router.get("/years")
async def list_media_years(
    type: MediaType = Query(...),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Distinct release years present in the user's collection, for the year filter."""
    result = await db.execute(
        select(func.substr(Media.release_date, 1, 4))
        .join(Collection, Collection.media_id == Media.id)
        .where(
            Collection.user_id == current_user.id,
            Media.media_type == type,
            Media.release_date.isnot(None),
            Media.release_date != "",
        )
        .distinct()
    )
    years = sorted(
        {int(row[0]) for row in result.all() if row[0] and row[0].isdigit()},
        reverse=True,
    )
    return {"years": years}


@router.get("/find-by-imdb")
async def find_by_imdb(
    imdb_id: str = Query(...),
    kind: str = Query("tv", pattern="^(tv|any)$"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Resolve an IMDB ID to a TMDB TV show via the TMDB /find endpoint;
    kind=any (the Android app's Share) also returns films, each with its type."""
    imdb_id = imdb_id.strip()
    if not imdb_id.startswith("tt"):
        raise HTTPException(status_code=400, detail="Invalid IMDB ID — must start with 'tt'")
    tmdb_key = await get_user_tmdb_key(db, current_user.id)
    if not check_tmdb_key(tmdb_key):
        raise HTTPException(status_code=400, detail="TMDB API key required")
    try:
        data = await tmdb.find_by_external_id(imdb_id, "imdb_id", api_key=tmdb_key)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"TMDB lookup failed: {e}")
    shows = [
        {
            "tmdb_id": r["id"],
            "title": r.get("name") or r.get("original_name"),
            "first_air_date": r.get("first_air_date"),
            "poster_path": tmdb.poster_url(r.get("poster_path")),
        }
        for r in data.get("tv_results", [])
    ]
    if kind == "tv":
        return shows
    films = [
        {
            "tmdb_id": r["id"],
            "type": "movie",
            "title": r.get("title") or r.get("original_title"),
            "release_date": r.get("release_date"),
            "poster_path": tmdb.poster_url(r.get("poster_path")),
        }
        for r in data.get("movie_results", [])
    ]
    return films + [{**s, "type": "series"} for s in shows]


@router.get("/search-tvdb")
async def search_tvdb(
    q: str = Query(..., min_length=2),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    from routers.shows import get_user_tvdb_key
    from core import tvdb as tvdb_client

    api_key = await get_user_tvdb_key(db, current_user.id)
    if not api_key:
        raise HTTPException(status_code=400, detail="TVDB API key not configured")

    try:
        results = await tvdb_client.search_series(q, api_key)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"TVDB search failed: {e}")
    return results


@router.get("/search")
async def search_media(
    q: str = Query(..., min_length=2),
    type: str | None = Query(None),
    year: int | None = Query(None),
    page: int = Query(1, ge=1),
    in_library: bool = Query(False),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    valid_types = {m.value for m in MediaType} | {"person", "collection"}
    if type is not None and type not in valid_types:
        type = None

    # Collection search: TMDB only, no local DB
    if type == "collection":
        tmdb_key = await get_user_tmdb_key(db, current_user.id)
        if not check_tmdb_key(tmdb_key):
            return {"page": page, "total_pages": 1, "total_results": 0, "results": []}
        try:
            data = await tmdb.search_collection(q, page=page, api_key=tmdb_key)
            collections = [
                {
                    "id": None,
                    "tmdb_id": c.get("id"),
                    "type": "collection",
                    "title": c.get("name"),
                    "poster_path": tmdb.poster_url(c.get("poster_path")),
                    "backdrop_path": tmdb.poster_url(c.get("backdrop_path"), size="w1280"),
                    "overview": c.get("overview"),
                    "in_library": False,
                }
                for c in data.get("results", [])
            ]
        except Exception as e:
            print(f"TMDB collection search error: {e}")
            collections = []
            data = {}
        return {
            "page": page,
            "total_pages": data.get("total_pages", 1),
            "total_results": data.get("total_results", 0),
            "results": collections,
        }

    # People search: TMDB only, no local DB
    if type == "person":
        tmdb_key = await get_user_tmdb_key(db, current_user.id)
        if not check_tmdb_key(tmdb_key):
            return {"page": page, "total_pages": 1, "total_results": 0, "results": []}
        try:
            data = await tmdb.search_people(q, page=page, api_key=tmdb_key)
            people = [
                {
                    "id": None,
                    "tmdb_id": p.get("id"),
                    "type": "person",
                    "title": p.get("name"),
                    "poster_path": tmdb.poster_url(p.get("profile_path")),
                    "known_for_department": p.get("known_for_department"),
                    "in_library": False,
                }
                for p in data.get("results", [])
            ]
        except Exception as e:
            print(f"TMDB people search error: {e}")
            people = []
            data = {}
        return {
            "page": page,
            "total_pages": data.get("total_pages", 1),
            "total_results": data.get("total_results", 0),
            "results": people,
        }

    # Episode search: local DB only (TMDB has no episode search endpoint)
    if type == MediaType.episode:
        db_query = (
            select(Media)
            .options(joinedload(Media.show))
            .where(or_(Media.title.ilike(f"%{q}%"), Media.original_title.ilike(f"%{q}%")))
            .where(Media.media_type == MediaType.episode)
            .limit(50)
        )
        result = await db.execute(db_query)
        items = result.scalars().all()
        formatted = [format_media(m) for m in items]
        for item in formatted:
            item["in_library"] = True
        return {"page": 1, "total_pages": 1, "total_results": len(formatted), "results": formatted}

    # Collection-only filter: search local DB, skip TMDB entirely
    if in_library:
        PAGE_SIZE = 24
        lib_q = (
            select(Media)
            .options(joinedload(Media.show))
            .join(Collection, Collection.media_id == Media.id)
            .where(
                Collection.user_id == current_user.id,
                or_(Media.title.ilike(f"%{q}%"), Media.original_title.ilike(f"%{q}%")),
            )
        )
        if type and type in {m.value for m in MediaType}:
            lib_q = lib_q.where(Media.media_type == type)
        else:
            lib_q = lib_q.where(Media.media_type != MediaType.episode)
        count_result = await db.execute(select(func.count()).select_from(lib_q.subquery()))
        total = count_result.scalar_one()
        lib_q = lib_q.order_by(Media.title).offset((page - 1) * PAGE_SIZE).limit(PAGE_SIZE)
        items_result = await db.execute(lib_q)
        items = items_result.scalars().all()
        formatted = [format_media(m) for m in items]
        for item in formatted:
            item["in_library"] = True
        return {
            "page": page,
            "total_pages": max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE),
            "total_results": total,
            "results": formatted,
        }

    tmdb_key = await get_user_tmdb_key(db, current_user.id)

    # No TMDB key: fall back to local title search
    if not check_tmdb_key(tmdb_key):
        db_query = (
            select(Media)
            .options(joinedload(Media.show))
            .where(or_(Media.title.ilike(f"%{q}%"), Media.original_title.ilike(f"%{q}%")))
            .limit(30)
        )
        if type:
            db_query = db_query.where(Media.media_type == type)
        else:
            db_query = db_query.where(Media.media_type != MediaType.episode)
        result = await db.execute(db_query)
        items = result.scalars().all()
        formatted = [format_media(m) for m in items]
        for item in formatted:
            item["in_library"] = True
        return {"page": 1, "total_pages": 1, "total_results": len(formatted), "results": formatted}

    # 1. Search TMDB (primary source for ordering)
    raw_results = []
    total_pages = 1
    total_results = 0
    try:
        if type == MediaType.movie:
            data = await tmdb.search_movies(q, page=page, year=year, api_key=tmdb_key)
            raw_results = data.get("results", [])
            for res in raw_results:
                res["media_type"] = "movie"
            total_pages = data.get("total_pages", 1)
            total_results = data.get("total_results", 0)
        elif type == MediaType.series:
            data = await tmdb.search_shows(q, page=page, year=year, api_key=tmdb_key)
            raw_results = data.get("results", [])
            for res in raw_results:
                res["media_type"] = "tv"
            total_pages = data.get("total_pages", 1)
            total_results = data.get("total_results", 0)
        else:
            # "All": movies + shows + people, interleaved by TMDB popularity score
            movie_data, show_data, people_data = await asyncio.gather(
                tmdb.search_movies(q, page=page, api_key=tmdb_key),
                tmdb.search_shows(q, page=page, api_key=tmdb_key),
                tmdb.search_people(q, page=page, api_key=tmdb_key),
            )
            movie_results = movie_data.get("results", [])
            for res in movie_results:
                res["media_type"] = "movie"
            show_results = show_data.get("results", [])
            for res in show_results:
                res["media_type"] = "tv"
            people_results = people_data.get("results", [])
            for res in people_results:
                res["media_type"] = "person"
            # Interleave by popularity so relevance is preserved across all three lists
            raw_results = sorted(
                movie_results + show_results + people_results,
                key=lambda x: x.get("popularity", 0),
                reverse=True,
            )
            total_pages = max(
                movie_data.get("total_pages", 1),
                show_data.get("total_pages", 1),
                people_data.get("total_pages", 1),
            )
            total_results = (
                movie_data.get("total_results", 0)
                + show_data.get("total_results", 0)
                + people_data.get("total_results", 0)
            )
    except Exception as e:
        print(f"TMDB search error: {e}")

    # 2. Check which TMDB results are in the local library.
    # Must filter by media_type: TMDB movie/show IDs are in separate namespaces but the
    # integers can collide with episode tmdb_ids in the local DB, corrupting the map.
    tmdb_ids_on_page = [res.get("id") for res in raw_results if res.get("id")]
    local_map: dict[tuple[int, str], Media] = {}
    if tmdb_ids_on_page:
        local_q = (
            select(Media)
            .options(joinedload(Media.show))
            .where(Media.tmdb_id.in_(tmdb_ids_on_page))
        )
        if type == MediaType.movie:
            local_q = local_q.where(Media.media_type == MediaType.movie)
        elif type == MediaType.series:
            local_q = local_q.where(Media.media_type == MediaType.series)
        else:
            # "All" search: only movies and series — episodes have their own separate tab
            local_q = local_q.where(Media.media_type.in_([MediaType.movie, MediaType.series]))
        local_result = await db.execute(local_q)
        local_map = {(m.tmdb_id, m.media_type.value): m for m in local_result.scalars().all()}

    # 3. Build enriched list preserving TMDB relevance order
    enriched = []
    seen_tmdb_ids = set()
    for res in raw_results:
        tmdb_id = res.get("id")
        media_type = res.get("media_type")
        if media_type == "tv":
            media_type = "series"
        if media_type not in ("movie", "series", "person"):
            continue

        seen_tmdb_ids.add(tmdb_id)

        if media_type == "person":
            enriched.append({
                "id": None,
                "tmdb_id": tmdb_id,
                "type": "person",
                "title": res.get("name"),
                "poster_path": tmdb.poster_url(res.get("profile_path")),
                "known_for_department": res.get("known_for_department"),
                "in_library": False,
            })
            continue

        local = local_map.get((tmdb_id, media_type))
        if local:
            item = format_media(local)

            # TMDB search is the source of truth for these identifiers
            item["tmdb_id"] = tmdb_id
            item["type"] = media_type
            item["in_library"] = True
            # Fill in missing display fields from TMDB search result
            if not item.get("poster_path"):
                item["poster_path"] = tmdb.poster_url(res.get("poster_path"))
            if not item.get("release_date"):
                item["release_date"] = res.get("release_date") or res.get("first_air_date")
            if not item.get("title"):
                item["title"] = res.get("title") or res.get("name")
        else:
            item = {
                "id": None,
                "tmdb_id": tmdb_id,
                "type": media_type,
                "title": res.get("title") or res.get("name"),
                "original_title": res.get("original_title") or res.get("original_name"),
                "overview": res.get("overview"),
                "poster_path": tmdb.poster_url(res.get("poster_path")),
                "backdrop_path": tmdb.poster_url(res.get("backdrop_path"), size="w1280"),
                "release_date": res.get("release_date") or res.get("first_air_date"),
                "tmdb_rating": res.get("vote_average"),
                "in_library": False,
                "adult": res.get("adult", False),
            }
        enriched.append(item)

    # 4. On page 1, append local library items that TMDB didn't return
    if page == 1:
        fallback_q = (
            select(Media)
            .options(joinedload(Media.show))
            .where(or_(Media.title.ilike(f"%{q}%"), Media.original_title.ilike(f"%{q}%")))
            .where(Media.tmdb_id.notin_(seen_tmdb_ids))
            .limit(10)
        )
        if type:
            fallback_q = fallback_q.where(Media.media_type == type)
        else:
            fallback_q = fallback_q.where(Media.media_type != MediaType.episode)
        fallback_result = await db.execute(fallback_q)
        for m in fallback_result.scalars().all():
            item = format_media(m)
            item["in_library"] = True
            enriched.append(item)

    enriched = await enrich_with_state(db, current_user.id, enriched)
    
    return {
        "page": page,
        "total_pages": total_pages,
        "total_results": total_results,
        "results": enriched,
    }
