"""Your shows listing and its years."""

from fastapi import Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, cast as sa_cast, Text, or_

from models.events import WatchEvent
from models.collection import Collection

from db import get_db
from models.media import Media
from models.base import MediaType
from models.show import Show as ShowModel
from models.users import User
from routers.media import enrich_with_state

from dependencies import get_current_user
from core.translations import (
    get_user_metadata_language,
    get_show_translations,
    apply_show_translations,
)


from routers.shows._router import router

from routers.shows.common import (
    format_show,
)

@router.get("")
async def list_shows(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    sort: str = Query(default="title"),
    page: int = Query(1, ge=1),
    page_size: int = Query(30, ge=1, le=100),
    genre: list[str] = Query(default=[]),
    year: list[int] = Query(default=[]),
    status: list[str] = Query(default=[]),
    watched: list[str] = Query(default=[]),
):
    offset = (page - 1) * page_size

    # A show is in the user's collection when either the series itself is
    # collected (cloud/watchlist providers) or at least one countable episode
    # is collected (media-server libraries).
    episode_show_ids = (
        select(Media.show_id)
        .join(Collection, Collection.media_id == Media.id)
        .where(
            Collection.user_id == current_user.id,
            Media.show_id.isnot(None),
            Media.media_type == MediaType.episode,
            Media.season_number.isnot(None),
            Media.season_number != 0,
            Media.episode_number.isnot(None),
        )
        .distinct()
        .subquery()
    )
    direct_series_tmdb_ids = (
        select(Media.tmdb_id)
        .join(Collection, Collection.media_id == Media.id)
        .where(
            Collection.user_id == current_user.id,
            Media.media_type == MediaType.series,
            Media.tmdb_id.isnot(None),
        )
        .distinct()
        .subquery()
    )

    base_query = select(ShowModel).where(
        or_(
            ShowModel.id.in_(select(episode_show_ids)),
            ShowModel.tmdb_id.in_(select(direct_series_tmdb_ids)),
        )
    )
    if genre:
        base_query = base_query.where(or_(*[
            sa_cast(ShowModel.tmdb_data["genres"], Text).contains(f'"{g}"') for g in genre
        ]))
    if year:
        base_query = base_query.where(or_(*[ShowModel.first_air_date.like(f'{y}%') for y in year]))
    if status:
        base_query = base_query.where(ShowModel.status.in_(status))

    watched_states = set(watched)

    if watched_states and watched_states != {"watched", "unwatched"}:

        watched_show_ids = (
            select(Media.show_id)
            .join(WatchEvent, WatchEvent.media_id == Media.id)
            .where(
                WatchEvent.user_id == current_user.id,
                WatchEvent.completed.is_(True),
                Media.media_type == MediaType.episode,
                Media.show_id.isnot(None),
                Media.season_number.isnot(None),
                Media.season_number != 0,
                Media.episode_number.isnot(None),
            )
            .distinct()
            .subquery()
        )

        if "unwatched" in watched_states:
            # No completed episodes.
            base_query = base_query.where(
                ShowModel.id.notin_(select(watched_show_ids))
            )

        elif "watched" in watched_states:
            # We'll handle fully-watched vs in-progress after
            # enrich_with_state(), because watch_pct is calculated there.
            base_query = base_query.where(
                ShowModel.id.in_(select(watched_show_ids))
            )

        elif "in_progress" in watched_states:
            # Started shows are narrowed here.
            # The final 100% check happens after enrichment.
            base_query = base_query.where(
                ShowModel.id.in_(select(watched_show_ids))
            )

    # Sort and Paginate
    if sort == "rating":
        q = base_query.order_by(ShowModel.tmdb_rating.desc().nulls_last())
    elif sort == "release_date":
        q = base_query.order_by(ShowModel.first_air_date.desc().nulls_last())
    elif sort == "created_at":
        q = base_query.order_by(ShowModel.created_at.desc().nulls_last())
    elif sort == "last_watched":
        last_watched_sq = (
            select(Media.show_id, func.max(WatchEvent.watched_at).label("last_watched_at"))
            .join(WatchEvent, WatchEvent.media_id == Media.id)
            .where(WatchEvent.user_id == current_user.id, Media.show_id.isnot(None))
            .group_by(Media.show_id)
            .subquery()
        )
        q = (
            base_query
            .outerjoin(last_watched_sq, last_watched_sq.c.show_id == ShowModel.id)
            .order_by(last_watched_sq.c.last_watched_at.desc().nulls_last())
        )
    else:
        q = base_query.order_by(func.lower(ShowModel.title).asc())

    filter_by_progress = bool(watched_states) and watched_states != {"watched", "unwatched"}
    if not filter_by_progress:
        # No Watch Status filter: count and page in the database.
        total = (await db.execute(select(func.count()).select_from(base_query.subquery()))).scalar_one()
        result = await db.execute(q.limit(page_size).offset(offset))
        results = [format_show(s) for s in result.scalars().all()]
        await enrich_with_state(db, current_user.id, results)
    else:
        # Fetch all matching shows first so watch_pct can be calculated
        # before applying Watch Status filtering.
        result = await db.execute(q)
        results = [format_show(s) for s in result.scalars().all()]
        await enrich_with_state(db, current_user.id, results)

    # Apply Watch Status using the existing watch_pct value.
    if filter_by_progress:
        if "unwatched" in watched_states:
            results = [
                show for show in results
                if show.get("watch_pct", 0) == 0
            ]

        elif "in_progress" in watched_states:
            results = [
                show for show in results
                if 0 < show.get("watch_pct", 0) < 100
            ]

        elif "watched" in watched_states:
            results = [
                show for show in results
                if show.get("watch_pct", 0) >= 100
            ]

        # Correct pagination after filtering.
        total = len(results)
        results = results[offset:offset + page_size]
    total_pages = (total + page_size - 1) // page_size

    lang = await get_user_metadata_language(db, current_user.id)
    if lang:
        show_ids = [r["id"] for r in results if r.get("id")]
        translations = await get_show_translations(db, show_ids, lang)
        apply_show_translations(results, translations)
    return {
        "page": page,
        "page_size": page_size,
        "total_results": total,
        "total_pages": total_pages,
        "results": results,
    }


@router.get("/years")
async def list_show_years(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Distinct first-air-date years present in the user's show collection, for the year filter."""
    episode_show_ids = (
        select(Media.show_id)
        .join(Collection, Collection.media_id == Media.id)
        .where(
            Collection.user_id == current_user.id,
            Media.show_id.isnot(None),
            Media.media_type == MediaType.episode,
            Media.season_number.isnot(None),
            Media.season_number != 0,
            Media.episode_number.isnot(None),
        )
        .distinct()
        .subquery()
    )
    direct_series_tmdb_ids = (
        select(Media.tmdb_id)
        .join(Collection, Collection.media_id == Media.id)
        .where(
            Collection.user_id == current_user.id,
            Media.media_type == MediaType.series,
            Media.tmdb_id.isnot(None),
        )
        .distinct()
        .subquery()
    )
    result = await db.execute(
        select(func.substr(ShowModel.first_air_date, 1, 4))
        .where(
            or_(
                ShowModel.id.in_(select(episode_show_ids)),
                ShowModel.tmdb_id.in_(select(direct_series_tmdb_ids)),
            ),
            ShowModel.first_air_date.isnot(None),
            ShowModel.first_air_date != "",
        )
        .distinct()
    )
    years = sorted(
        {int(row[0]) for row in result.all() if row[0] and row[0].isdigit()},
        reverse=True,
    )
    return {"years": years}
