"""Sync job endpoints: per-server syncs, status, heal, abort and cancel."""

import asyncio
import logging
from fastapi import Depends, Query, HTTPException, BackgroundTasks
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy import select, update, func

from db import get_db, engine
from models.media import Media
from models.collection import Collection, CollectionFile
from models.users import User, UserSettings
from models.connections import MediaServerConnection
from models.sync import SyncJob, SyncStatus
from models.base import MediaType, CollectionSource
from core import jellyfin
from core.enrichment import enrich_media
from core.image_cache import pre_cache_all_collected_bg

from dependencies import get_current_user
logger = logging.getLogger("uvicorn.error")

from routers.sync._router import router

from routers.sync.common import (
    SyncCancelled,
    _get_effective_tmdb_key,
    _raise_if_cancelled,
    batch_enrich_items,
)
from routers.sync.jellyfin_emby import (
    run_emby_sync,
    run_jellyfin_sync,
)
from routers.sync.plex_sync import (
    run_plex_sync,
)

@router.post("/jellyfin")
async def sync_jellyfin(
    background_tasks: BackgroundTasks,
    movie_limit: int = Query(default=0),
    show_limit: int = Query(default=0),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    settings_result = await db.execute(select(UserSettings).where(UserSettings.user_id == current_user.id))
    settings = settings_result.scalar_one_or_none()
    if not await _get_effective_tmdb_key(db, settings):
        raise HTTPException(status_code=400, detail="TMDB API key required")

    conn_result = await db.execute(
        select(MediaServerConnection).where(
            MediaServerConnection.user_id == current_user.id,
            MediaServerConnection.type == "jellyfin",
        ).order_by(MediaServerConnection.id.asc()).limit(1)
    )
    if not conn_result.scalar_one_or_none():
        raise HTTPException(status_code=400, detail="No Jellyfin connection configured")

    job = SyncJob(user_id=current_user.id, source=CollectionSource.jellyfin, status=SyncStatus.pending)
    db.add(job)
    await db.commit()
    await db.refresh(job)

    background_tasks.add_task(run_jellyfin_sync, current_user.id, job.id, movie_limit, show_limit)
    return {"status": "started", "job_id": job.id, "message": "Jellyfin sync is running in the background"}


@router.post("/emby")
async def sync_emby(
    background_tasks: BackgroundTasks,
    movie_limit: int = Query(default=0),
    show_limit: int = Query(default=0),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    settings_result = await db.execute(select(UserSettings).where(UserSettings.user_id == current_user.id))
    settings = settings_result.scalar_one_or_none()
    if not await _get_effective_tmdb_key(db, settings):
        raise HTTPException(status_code=400, detail="TMDB API key required")

    conn_result = await db.execute(
        select(MediaServerConnection).where(
            MediaServerConnection.user_id == current_user.id,
            MediaServerConnection.type == "emby",
        ).order_by(MediaServerConnection.id.asc()).limit(1)
    )
    if not conn_result.scalar_one_or_none():
        raise HTTPException(status_code=400, detail="No Emby connection configured")

    job = SyncJob(user_id=current_user.id, source=CollectionSource.emby, status=SyncStatus.pending)
    db.add(job)
    await db.commit()
    await db.refresh(job)

    background_tasks.add_task(run_emby_sync, current_user.id, job.id, movie_limit, show_limit)
    return {"status": "started", "job_id": job.id, "message": "Emby sync is running in the background"}


@router.post("/plex")
async def sync_plex(
    background_tasks: BackgroundTasks,
    movie_limit: int = Query(default=0),
    show_limit: int = Query(default=0),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    settings_result = await db.execute(select(UserSettings).where(UserSettings.user_id == current_user.id))
    settings = settings_result.scalar_one_or_none()
    if not await _get_effective_tmdb_key(db, settings):
        raise HTTPException(status_code=400, detail="TMDB API key required")

    conn_result = await db.execute(
        select(MediaServerConnection).where(
            MediaServerConnection.user_id == current_user.id,
            MediaServerConnection.type == "plex",
        ).order_by(MediaServerConnection.id.asc()).limit(1)
    )
    if not conn_result.scalar_one_or_none():
        raise HTTPException(status_code=400, detail="No Plex connection configured")

    job = SyncJob(user_id=current_user.id, source=CollectionSource.plex, status=SyncStatus.pending)
    db.add(job)
    await db.commit()
    await db.refresh(job)

    background_tasks.add_task(run_plex_sync, current_user.id, job.id, movie_limit, show_limit)
    return {"status": "started", "job_id": job.id, "message": "Plex sync is running in the background"}


@router.get("/status")
async def get_sync_status(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    # A high enough limit that a long-running job (e.g. a large MDBList push) doesn't
    # fall out of the window just because other sync jobs (connection scans, etc.)
    # fired while it was still in flight — the frontend pollers each pick out their
    # own source from this list and would otherwise lose track of it mid-run.
    query = select(SyncJob).where(SyncJob.user_id == current_user.id).order_by(SyncJob.created_at.desc()).limit(20)
    result = await db.execute(query)
    jobs = result.scalars().all()
    return jobs


@router.post("/heal")
async def heal_metadata(
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Re-enrich all collection items that are missing poster/date metadata."""
    result = await db.execute(select(UserSettings).where(UserSettings.user_id == current_user.id))
    settings = result.scalar_one_or_none()
    if not await _get_effective_tmdb_key(db, settings):
        raise HTTPException(status_code=400, detail="TMDB API key required")

    effective_key = await _get_effective_tmdb_key(db, settings)
    job = SyncJob(user_id=current_user.id, source=CollectionSource.tmdb, job_type="heal", status=SyncStatus.pending)
    db.add(job)
    await db.commit()
    await db.refresh(job)
    background_tasks.add_task(run_heal, current_user.id, effective_key, job.id)
    return {"status": "started", "message": "Metadata heal is running in the background"}


async def run_heal(user_id: int, api_key: str, job_id: int | None = None):
    from models.show import Show
    from routers.webhooks import _find_or_create_show
    async_session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with async_session() as db:
        async def _update_job(**kwargs):
            if job_id is None:
                return
            await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(updated_at=func.now(), **kwargs))
            await db.commit()

        try:
            await _update_job(status=SyncStatus.running)
            await _raise_if_cancelled(db, job_id)

            # ── Phase 1: Re-enrich items that have show linkage but missing poster ──
            coll_q = await db.execute(
                select(Media)
                .join(Collection, Collection.media_id == Media.id)
                .where(
                    Collection.user_id == user_id,
                    Media.poster_path.is_(None),
                )
            )
            items = coll_q.scalars().all()

            movies = [m for m in items if m.media_type == MediaType.movie and m.tmdb_id]
            episodes = [m for m in items if m.media_type == MediaType.episode and m.show_id and m.season_number is not None and m.episode_number is not None]

            if movies or episodes:
                print(f"Heal: {len(movies)} movies, {len(episodes)} episodes to re-enrich for user {user_id}")

                show_ids = list({m.show_id for m in episodes})
                show_tmdb_map: dict[int, int] = {}
                if show_ids:
                    shows_q = await db.execute(select(Show).where(Show.id.in_(show_ids)))
                    for s in shows_q.scalars().all():
                        if s.tmdb_id:
                            show_tmdb_map[s.id] = s.tmdb_id

                to_enrich = [(m, None) for m in movies] + [
                    (m, show_tmdb_map[m.show_id]) for m in episodes if m.show_id in show_tmdb_map
                ]
                await _update_job(total_items=len(to_enrich), processed_items=0)
                await batch_enrich_items(to_enrich, api_key=api_key)
                await db.commit()
                await _update_job(processed_items=len(to_enrich))
                print(f"Heal: re-enriched {len(to_enrich)} items for user {user_id}")
            else:
                print(f"Heal: nothing to re-enrich for user {user_id}")
                await _update_job(total_items=0, processed_items=0)

            await _raise_if_cancelled(db, job_id)

            # ── Phase 2: Recover orphaned episodes via Jellyfin/Emby ─────────────
            # Webhook-created episodes may have show_id=None if the show wasn't in
            # the DB yet. Look them up by their source ID to re-link and enrich them.
            orphan_q = await db.execute(
                select(Media, CollectionFile, MediaServerConnection)
                .join(Collection, Collection.media_id == Media.id)
                .join(CollectionFile, CollectionFile.collection_id == Collection.id)
                .join(MediaServerConnection, MediaServerConnection.id == CollectionFile.connection_id)
                .where(
                    Collection.user_id == user_id,
                    Media.media_type == MediaType.episode,
                    Media.show_id.is_(None),
                    Media.season_number.isnot(None),
                    Media.episode_number.isnot(None),
                    CollectionFile.source.in_([CollectionSource.jellyfin, CollectionSource.emby]),
                    CollectionFile.connection_id.isnot(None),
                )
            )
            orphan_rows = orphan_q.all()

            if orphan_rows:
                recovered = 0
                seen: set[int] = set()
                for orphan_media, coll_file, conn in orphan_rows:
                    if orphan_media.id in seen:
                        continue
                    seen.add(orphan_media.id)
                    try:
                        item_data = await jellyfin.get_item(conn.url, conn.token, coll_file.source_id)
                        if not item_data:
                            continue
                        series_id = item_data.get("SeriesId")
                        if not series_id:
                            continue
                        series_data = await jellyfin.get_item(conn.url, conn.token, series_id)
                        if not series_data:
                            continue
                        series_tmdb_raw = series_data.get("ProviderIds", {}).get("Tmdb")
                        if not series_tmdb_raw:
                            continue
                        series_tmdb_id = int(series_tmdb_raw)
                        show = await _find_or_create_show(db, series_tmdb_id, api_key)
                        orphan_media.show_id = show.id
                        await enrich_media(orphan_media, api_key=api_key, series_tmdb_id=series_tmdb_id)
                        recovered += 1
                    except Exception as e:
                        print(f"Heal: failed to recover orphan '{orphan_media.title}' (id={orphan_media.id}): {e}")
                if recovered:
                    await db.commit()
                print(f"Heal: recovered {recovered}/{len(seen)} orphaned episode(s) for user {user_id}")

            await _update_job(status=SyncStatus.completed, stats={"healed": True})
            asyncio.create_task(pre_cache_all_collected_bg())

        except SyncCancelled:
            print(f"Heal job {job_id} cancelled for user {user_id}")
            await _update_job(status=SyncStatus.cancelled)

        except Exception as e:
            print(f"Heal failed for user {user_id}: {e}")
            import traceback
            traceback.print_exc()
            await _update_job(status=SyncStatus.failed, error_message=str(e)[:900])


@router.post("/abort")
async def abort_sync(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Aborts any pending or running sync jobs for the current user."""
    await db.execute(
        update(SyncJob)
        .where(SyncJob.user_id == current_user.id)
        .where(SyncJob.status.in_([SyncStatus.pending, SyncStatus.running]))
        .values(status=SyncStatus.cancelled, error_message="Cancelled by user", updated_at=func.now())
    )
    await db.commit()
    return {"status": "ok", "message": "All active sync jobs have been cancelled"}


@router.post("/{job_id}/cancel")
async def cancel_sync_job(
    job_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Cancel a single pending or running sync job owned by the current user.

    The background loop only notices on its next cooperative checkpoint (see
    _raise_if_cancelled), so the job may keep running briefly after this returns.
    """
    result = await db.execute(
        update(SyncJob)
        .where(SyncJob.id == job_id, SyncJob.user_id == current_user.id)
        .where(SyncJob.status.in_([SyncStatus.pending, SyncStatus.running]))
        .values(status=SyncStatus.cancelled, error_message="Cancelled by user", updated_at=func.now())
        .returning(SyncJob.id)
    )
    cancelled_id = result.scalar_one_or_none()
    await db.commit()
    if cancelled_id is None:
        raise HTTPException(status_code=404, detail="No active sync job with that id")
    return {"status": "ok", "job_id": job_id}
