"""Manual collection: collect and uncollect films, episodes, seasons and shows."""

import logging
from typing import Optional

logger = logging.getLogger(__name__)
from pydantic import BaseModel
from fastapi import Depends, Query, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, or_, and_, delete as sa_delete

from db import get_db
from models.media import Media
from models.collection import Collection, CollectionFile
from models.base import MediaType, CollectionSource
from models.episode_order import EpisodeOrderMapping
from core import tmdb
from dependencies import get_current_user
from models.users import User, UserSettings
from models.show import Show as ShowModel

from routers.media._router import router

from routers.media.common import (
    check_tmdb_key,
    get_user_tmdb_key,
)
from routers.media.explore import (
    CollectSeasonRequest,
)

class CollectRequest(BaseModel):
    tmdb_id: int
    media_type: MediaType
    series_tmdb_id: int | None = None
    season_number: int | None = None
    episode_number: int | None = None

@router.post("/collect")
async def manually_collect(
    body: CollectRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Manually add a movie to the user's collection."""
    tmdb_key = await get_user_tmdb_key(db, current_user.id)

    # Find or create media record
    media_q = await db.execute(
        select(Media).where(Media.tmdb_id == body.tmdb_id, Media.media_type == body.media_type)
    )
    media = media_q.scalars().first()

    # If the episode row exists but is missing its show_id, link it now so season/show
    # collection percentages and season-page "collected" indicators stay consistent.
    if media and body.media_type == MediaType.episode and not media.show_id and body.series_tmdb_id:
        from models.show import Show as ShowModel
        show_link_q = await db.execute(select(ShowModel).where(ShowModel.tmdb_id == body.series_tmdb_id))
        show_link = show_link_q.scalar_one_or_none()
        if show_link:
            media.show_id = show_link.id

    if not media:
        if not check_tmdb_key(tmdb_key):
            raise HTTPException(status_code=404, detail="Media not found and no TMDB key configured")
        try:
            from core.enrichment import enrich_media
            if body.media_type == MediaType.movie:
                data = await tmdb.get_movie(body.tmdb_id, api_key=tmdb_key)
                title = data.get("title", "")
                media = Media(tmdb_id=body.tmdb_id, media_type=body.media_type, title=title)
                db.add(media)
                await db.flush()
                await enrich_media(media, api_key=tmdb_key)
            elif body.media_type == MediaType.episode:
                if not body.series_tmdb_id or body.season_number is None or body.episode_number is None:
                    raise HTTPException(
                        status_code=400,
                        detail="series_tmdb_id, season_number, and episode_number are required to collect a new episode",
                    )
                
                # Link to parent show
                from models.show import Show as ShowModel
                show_q = await db.execute(
                    select(ShowModel).where(ShowModel.tmdb_id == body.series_tmdb_id)
                )
                show = show_q.scalar_one_or_none()
                if not show:
                    # If show doesn't exist locally, create it first so the episode has a show_id
                    show_data = await tmdb.get_show(body.series_tmdb_id, api_key=tmdb_key)
                    show = ShowModel(
                        tmdb_id=body.series_tmdb_id,
                        title=show_data.get("name", ""),
                        poster_path=tmdb.poster_url(show_data.get("poster_path")),
                        backdrop_path=tmdb.poster_url(show_data.get("backdrop_path"), size="w1280"),
                        tmdb_rating=show_data.get("vote_average"),
                        status=show_data.get("status"),
                        first_air_date=show_data.get("first_air_date"),
                        last_air_date=show_data.get("last_air_date"),
                        tmdb_data={
                            "genres": [g["name"] for g in show_data.get("genres", [])],
                            "seasons": [
                                {
                                    "season_number": s["season_number"],
                                    "poster_path": tmdb.poster_url(s.get("poster_path")),
                                    "episode_count": s["episode_count"],
                                    "name": s["name"],
                                }
                                for s in show_data.get("seasons", [])
                            ]
                        }
                    )
                    db.add(show)
                    await db.flush()

                ep_data = await tmdb.get_episode(
                    body.series_tmdb_id, body.season_number, body.episode_number, api_key=tmdb_key
                )
                media = Media(
                    tmdb_id=body.tmdb_id,
                    media_type=MediaType.episode,
                    title=ep_data.get("name", ""),
                    season_number=body.season_number,
                    episode_number=body.episode_number,
                    show_id=show.id,
                )
                db.add(media)
                await db.flush()
                await enrich_media(media, api_key=tmdb_key, series_tmdb_id=body.series_tmdb_id)
            else:
                raise HTTPException(status_code=400, detail=f"Manual collection not supported for type: {body.media_type}")
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(status_code=404, detail=f"TMDB lookup failed: {e}")

    # Check for existing collection entry
    existing_q = await db.execute(
        select(Collection).where(
            Collection.user_id == current_user.id,
            Collection.media_id == media.id,
        )
    )
    if existing_q.scalars().first():
        return {"status": "ok", "message": "Already in collection"}

    from sqlalchemy.dialects.postgresql import insert as pg_insert
    coll_stmt = pg_insert(Collection).values(user_id=current_user.id, media_id=media.id)
    coll_stmt = coll_stmt.on_conflict_do_nothing(constraint="uq_collection_user_media")
    result = await db.execute(coll_stmt)
    await db.flush()
    coll_q = await db.execute(
        select(Collection).where(Collection.user_id == current_user.id, Collection.media_id == media.id)
    )
    coll = coll_q.scalar_one()
    db.add(CollectionFile(
        collection_id=coll.id,
        source=CollectionSource.manual,
        source_id=str(body.tmdb_id),
    ))
    await db.commit()
    await _push_collection_change(db, current_user.id, {media.id}, added=True)
    return {"status": "ok", "message": "Added to collection"}


async def _push_collection_change(
    db: AsyncSession,
    user_id: int,
    media_ids: set[int],
    *,
    added: bool,
) -> None:
    """Fan out a local collection mutation to enabled push targets."""
    if not media_ids:
        return
    settings_result = await db.execute(select(UserSettings).where(UserSettings.user_id == user_id))
    settings = settings_result.scalar_one_or_none()
    from routers.sync import _fan_out_changes_to_other_connections

    await _fan_out_changes_to_other_connections(
        db,
        user_id,
        None,
        set(),
        {},
        settings=settings,
        new_collected_ids=media_ids if added else set(),
        removed_collected_ids=set() if added else media_ids,
    )


@router.delete("/collect/all")
async def clear_collection(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    media_ids_q = await db.execute(
        select(Collection.media_id).where(Collection.user_id == current_user.id)
    )
    media_ids = {row[0] for row in media_ids_q.all()}

    await db.execute(sa_delete(Collection).where(Collection.user_id == current_user.id))
    await db.commit()

    await _push_collection_change(db, current_user.id, media_ids, added=False)
    return {"status": "ok"}


@router.delete("/collect")
async def manually_uncollect(
    tmdb_id: int | None = Query(None),
    media_id: int | None = Query(None, alias="id"),
    media_type: MediaType = Query(...),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Remove a manually-added item from the user's collection."""
    if not tmdb_id and not media_id:
        raise HTTPException(status_code=400, detail="Either tmdb_id or id is required")

    if tmdb_id:
        media_q = await db.execute(
            select(Media).where(Media.tmdb_id == tmdb_id, Media.media_type == media_type)
        )
    else:
        media_q = await db.execute(
            select(Media).where(Media.id == media_id, Media.media_type == media_type)
        )

    media = media_q.scalars().first()
    if not media:
        return {"status": "ok"}

    await db.execute(
        sa_delete(Collection).where(
            Collection.user_id == current_user.id,
            Collection.media_id == media.id,
        )
    )
    await db.commit()

    await _push_collection_change(db, current_user.id, {media.id}, added=False)
    return {"status": "ok", "message": "Removed from collection"}


async def _resolve_season_episodes(
    db: AsyncSession, show: "ShowModel", series_tmdb_id: int, season_number: int, tmdb_key: str | None
) -> list:
    """Return all Media rows for a season, creating or adopting rows as needed.

    Always uses TMDB as the authoritative episode list so that:
    - shows with no Media rows yet get them created
    - orphaned episodes (show_id=NULL) get adopted
    - already-linked episodes are returned as-is
    """
    if not check_tmdb_key(tmdb_key):
        q = await db.execute(
            select(Media).where(
                Media.show_id == show.id,
                Media.media_type == MediaType.episode,
                Media.season_number == season_number,
            )
        )
        return q.scalars().all()

    try:
        season_data = await tmdb.get_season(series_tmdb_id, season_number, api_key=tmdb_key)
    except Exception:
        q = await db.execute(
            select(Media).where(
                Media.show_id == show.id,
                Media.media_type == MediaType.episode,
                Media.season_number == season_number,
            )
        )
        return q.scalars().all()

    tmdb_episodes = season_data.get("episodes", [])
    if not tmdb_episodes:
        return []

    tmdb_ids = [ep["id"] for ep in tmdb_episodes if ep.get("id")]
    existing_q = await db.execute(
        select(Media).where(
            Media.tmdb_id.in_(tmdb_ids),
            Media.media_type == MediaType.episode,
        )
    )
    existing_by_tmdb: dict[int, Media] = {m.tmdb_id: m for m in existing_q.scalars().all()}

    result: list[Media] = []
    for ep in tmdb_episodes:
        tid = ep.get("id")
        if not tid:
            continue
        media = existing_by_tmdb.get(tid)
        if media:
            if not media.show_id:
                media.show_id = show.id
        else:
            media = Media(
                tmdb_id=tid,
                media_type=MediaType.episode,
                title=ep.get("name", ""),
                season_number=season_number,
                episode_number=ep.get("episode_number"),
                show_id=show.id,
                overview=ep.get("overview"),
                release_date=ep.get("air_date"),
                tmdb_rating=ep.get("vote_average"),
                poster_path=tmdb.poster_url(ep.get("still_path"), size="w500"),
            )
            db.add(media)
        result.append(media)

    await db.flush()
    return result


async def _collect_episodes(db: AsyncSession, user_id: int, episodes: list) -> int:
    """Insert Collection + CollectionFile(manual) for each episode, skipping existing ones."""
    from sqlalchemy.dialects.postgresql import insert as pg_insert
    added = 0
    for ep in episodes:
        coll_stmt = pg_insert(Collection).values(user_id=user_id, media_id=ep.id)
        coll_stmt = coll_stmt.on_conflict_do_nothing(constraint="uq_collection_user_media")
        await db.execute(coll_stmt)
        await db.flush()
        coll_q = await db.execute(
            select(Collection).where(Collection.user_id == user_id, Collection.media_id == ep.id)
        )
        coll = coll_q.scalar_one_or_none()
        if not coll:
            continue
        existing_file_q = await db.execute(
            select(CollectionFile).where(
                CollectionFile.collection_id == coll.id,
                CollectionFile.source == CollectionSource.manual,
            )
        )
        if not existing_file_q.scalars().first():
            db.add(CollectionFile(
                collection_id=coll.id,
                source=CollectionSource.manual,
                source_id=str(ep.tmdb_id or ep.id),
            ))
            added += 1
    return added


@router.post("/collect-season")
async def collect_season(
    body: CollectSeasonRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Manually add all episodes in a season to the user's collection."""

    tmdb_key = await get_user_tmdb_key(db, current_user.id)

    show_q = await db.execute(select(ShowModel).where(ShowModel.tmdb_id == body.series_tmdb_id))
    show = show_q.scalar_one_or_none()
    if not show:
        if not check_tmdb_key(tmdb_key):
            raise HTTPException(status_code=404, detail="Show not found and no TMDB key configured")
        show_data = await tmdb.get_show(body.series_tmdb_id, api_key=tmdb_key)
        show = ShowModel(
            tmdb_id=body.series_tmdb_id,
            title=show_data.get("name", ""),
            poster_path=tmdb.poster_url(show_data.get("poster_path")),
            backdrop_path=tmdb.poster_url(show_data.get("backdrop_path"), size="w1280"),
            tmdb_rating=show_data.get("vote_average"),
            status=show_data.get("status"),
            first_air_date=show_data.get("first_air_date"),
            last_air_date=show_data.get("last_air_date"),
            tmdb_data={
                "genres": [g["name"] for g in show_data.get("genres", [])],
                "seasons": [
                    {
                        "season_number": s["season_number"],
                        "poster_path": tmdb.poster_url(s.get("poster_path")),
                        "episode_count": s["episode_count"],
                        "name": s["name"],
                    }
                    for s in show_data.get("seasons", [])
                ],
            },
        )
        db.add(show)
        await db.flush()

    if body.episode_order == "tvdb":
        mapping_result = await db.execute(
            select(EpisodeOrderMapping).where(
                EpisodeOrderMapping.series_tmdb_id == body.series_tmdb_id,
                EpisodeOrderMapping.tvdb_season_number == body.season_number,
            )
        )
        mappings = list(mapping_result.scalars().all())
        if not mappings:
            raise HTTPException(status_code=400, detail="TVDB episode mapping is not available")
        target_positions = {
            (mapping.tmdb_season_number, mapping.tmdb_episode_number)
            for mapping in mappings
        }
        episodes = []
        for canonical_season in sorted({season for season, _ in target_positions}):
            resolved = await _resolve_season_episodes(
                db,
                show,
                body.series_tmdb_id,
                canonical_season,
                tmdb_key,
            )
            episodes.extend(
                episode
                for episode in resolved
                if (episode.season_number, episode.episode_number) in target_positions
            )
    else:
        episodes = await _resolve_season_episodes(
            db,
            show,
            body.series_tmdb_id,
            body.season_number,
            tmdb_key,
        )
    if not episodes:
        return {"status": "ok", "count": 0}

    added = await _collect_episodes(db, current_user.id, episodes)
    await db.commit()
    await _push_collection_change(
        db,
        current_user.id,
        {episode.id for episode in episodes},
        added=True,
    )
    return {"status": "ok", "count": added}


@router.post("/collect-show")
async def collect_show(
    body: CollectRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Manually collect all aired seasons/episodes for a show."""
    tmdb_key = await get_user_tmdb_key(db, current_user.id)
    if not check_tmdb_key(tmdb_key):
        raise HTTPException(status_code=400, detail="TMDB key required to collect a show")

    show_q = await db.execute(select(ShowModel).where(ShowModel.tmdb_id == body.tmdb_id))
    show = show_q.scalar_one_or_none()
    if not show:
        show_data = await tmdb.get_show(body.tmdb_id, api_key=tmdb_key)
        show = ShowModel(
            tmdb_id=body.tmdb_id,
            title=show_data.get("name", ""),
            poster_path=tmdb.poster_url(show_data.get("poster_path")),
            backdrop_path=tmdb.poster_url(show_data.get("backdrop_path"), size="w1280"),
            tmdb_rating=show_data.get("vote_average"),
            status=show_data.get("status"),
            first_air_date=show_data.get("first_air_date"),
            last_air_date=show_data.get("last_air_date"),
            tmdb_data={
                "genres": [g["name"] for g in show_data.get("genres", [])],
                "seasons": [
                    {
                        "season_number": s["season_number"],
                        "poster_path": tmdb.poster_url(s.get("poster_path")),
                        "episode_count": s["episode_count"],
                        "name": s["name"],
                    }
                    for s in show_data.get("seasons", [])
                ],
            },
        )
        db.add(show)
        await db.flush()

    season_numbers = [
        s["season_number"]
        for s in (show.tmdb_data or {}).get("seasons", [])
        if s.get("season_number", 0) != 0
    ]

    total_added = 0
    collected_media_ids: set[int] = set()
    for sn in season_numbers:
        episodes = await _resolve_season_episodes(db, show, body.tmdb_id, sn, tmdb_key)
        total_added += await _collect_episodes(db, current_user.id, episodes)
        collected_media_ids.update(episode.id for episode in episodes)

    await db.commit()
    await _push_collection_change(db, current_user.id, collected_media_ids, added=True)
    return {"status": "ok", "count": total_added}


@router.delete("/collect-show")
async def uncollect_show(
    tmdb_id: int = Query(...),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Remove all collection entries for every episode in a show."""
    show_q = await db.execute(select(ShowModel).where(ShowModel.tmdb_id == tmdb_id))
    show = show_q.scalar_one_or_none()
    if not show:
        return {"status": "ok"}

    episode_ids_q = await db.execute(
        select(Media.id).where(
            Media.show_id == show.id,
            Media.media_type == MediaType.episode,
        )
    )
    episode_ids = [r[0] for r in episode_ids_q.all()]
    if episode_ids:
        await db.execute(
            sa_delete(Collection).where(
                Collection.user_id == current_user.id,
                Collection.media_id.in_(episode_ids),
            )
        )
        await db.commit()
        await _push_collection_change(db, current_user.id, set(episode_ids), added=False)
    return {"status": "ok"}


@router.delete("/collect-season")
async def uncollect_season(
    series_tmdb_id: int = Query(...),
    season_number: int = Query(...),
    episode_order: Optional[str] = Query(None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Remove all collection entries for all episodes in a season."""
    from models.show import Show as ShowModel

    show_q = await db.execute(select(ShowModel).where(ShowModel.tmdb_id == series_tmdb_id))
    show = show_q.scalar_one_or_none()
    if not show:
        return {"status": "ok"}

    media_filters = [
        Media.show_id == show.id,
        Media.media_type == MediaType.episode,
    ]
    if episode_order == "tvdb":
        mapping_result = await db.execute(
            select(EpisodeOrderMapping).where(
                EpisodeOrderMapping.series_tmdb_id == series_tmdb_id,
                EpisodeOrderMapping.tvdb_season_number == season_number,
            )
        )
        positions = [
            and_(
                Media.season_number == mapping.tmdb_season_number,
                Media.episode_number == mapping.tmdb_episode_number,
            )
            for mapping in mapping_result.scalars().all()
        ]
        if not positions:
            return {"status": "ok"}
        media_filters.append(or_(*positions))
    else:
        media_filters.append(Media.season_number == season_number)
    episodes_q = await db.execute(select(Media.id).where(*media_filters))
    episode_ids = [r[0] for r in episodes_q.all()]
    if not episode_ids:
        return {"status": "ok"}

    await db.execute(
        sa_delete(Collection).where(
            Collection.user_id == current_user.id,
            Collection.media_id.in_(episode_ids),
        )
    )
    await db.commit()

    await _push_collection_change(db, current_user.id, set(episode_ids), added=False)
    return {"status": "ok"}
