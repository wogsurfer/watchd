"""Full upstream push to a connection."""

import asyncio
import logging
from fastapi import Depends, HTTPException, BackgroundTasks
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy import select, update

from db import get_db, engine
from models.media import Media
from models.show import Show
from models.collection import Collection, CollectionFile
from models.users import User, UserSettings
from models.connections import MediaServerConnection
from models.sync import SyncJob, SyncStatus
from models.events import WatchEvent
from models.ratings import Rating, RatingChanges
from models.base import MediaType, CollectionSource
from core import jellyfin, emby, plex, nuvio

from dependencies import get_current_user
logger = logging.getLogger("uvicorn.error")

from routers.sync._router import router

from routers.sync.common import (
    SyncCancelled,
    _MAX_IN_PARAMS,
    _get_effective_tmdb_key,
    _nuvio_push_locks,
    _raise_if_cancelled,
    _select_in_chunks,
)
from routers.sync.nuvio_push import (
    _build_nuvio_library_items,
    _build_nuvio_progress_items,
    _build_nuvio_watched_items,
    _nuvio_profile_id,
)
from routers.sync.connections import (
    _get_connection_or_404,
)

async def _run_full_push(user_id: int, connection_id: int, job_id: int) -> None:
    import httpx as _httpx

    async_session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with async_session() as db:
        await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(status=SyncStatus.running))
        await db.commit()

        try:
            conn_result = await db.execute(
                select(MediaServerConnection).where(
                    MediaServerConnection.id == connection_id,
                    MediaServerConnection.user_id == user_id,
                )
            )
            conn = conn_result.scalar_one_or_none()
            if not conn:
                await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(status=SyncStatus.failed, error_message="Connection not found"))
                await db.commit()
                return

            if conn.type == "nuvio":
                settings_result = await db.execute(
                    select(UserSettings).where(UserSettings.user_id == user_id)
                )
                user_settings = settings_result.scalar_one_or_none()
                api_key = await _get_effective_tmdb_key(db, user_settings)
                library_items = (
                    await _build_nuvio_library_items(db, user_id, api_key=api_key)
                    if conn.push_collection
                    else []
                )
                watched_items = (
                    await _build_nuvio_watched_items(db, user_id, api_key=api_key)
                    if conn.push_watched
                    else []
                )
                progress_items = (
                    await _build_nuvio_progress_items(db, user_id, api_key=api_key)
                    if conn.push_playback
                    else []
                )
                total = len(library_items) + len(watched_items) + len(progress_items)
                await db.execute(
                    update(SyncJob)
                    .where(SyncJob.id == job_id)
                    .values(total_items=total, processed_items=0)
                )
                await db.commit()

                lock = _nuvio_push_locks.setdefault(conn.id, asyncio.Lock())
                async with lock:
                    token = conn.token
                    if conn.push_collection:
                        # Merge rather than replace: a full/scheduled push only knows
                        # the current local library, not what changed since last time,
                        # so it must never drop remote-only items it can't account for.
                        # Real removals still propagate through the real-time delta
                        # push (_push_nuvio_library_delta) when an item is uncollected.
                        session, _ = await nuvio.merge_library(
                            conn.url,
                            token,
                            _nuvio_profile_id(conn),
                            additions=library_items,
                            removed_content_ids=set(),
                        )
                        token = session.refresh_token
                    if watched_items or progress_items:
                        session = await nuvio.push_sync_items(
                            conn.url,
                            token,
                            _nuvio_profile_id(conn),
                            watched_items,
                            progress_items,
                        )
                        token = session.refresh_token
                    conn.token = token

                await db.execute(
                    update(SyncJob)
                    .where(SyncJob.id == job_id)
                    .values(
                        status=SyncStatus.completed,
                        processed_items=total,
                        stats={
                            "succeeded": total,
                            "failed": 0,
                            "collection": len(library_items),
                            "watched": len(watched_items),
                            "progress": len(progress_items),
                        },
                    )
                )
                await db.commit()
                logger.info(
                    "Full Nuvio push for connection %s: %s collection, %s watched, "
                    "and %s progress items",
                    connection_id,
                    len(library_items),
                    len(watched_items),
                    len(progress_items),
                )
                return

            conn_source = CollectionSource(conn.type)

            if conn.type == "plex" and conn.plex_push_watchlist:
                from models.lists import List as ListModel, ListItem
                PLEX_WATCHLIST_SLUG = "__plex_watchlist__"
                try:
                    watchlist_result = await db.execute(
                        select(ListModel).where(
                            ListModel.user_id == user_id,
                            ListModel.trakt_slug == PLEX_WATCHLIST_SLUG,
                        )
                    )
                    watchlist = watchlist_result.scalar_one_or_none()
                    local_watchlist_items: list[Media] = []
                    if watchlist:
                        local_items_result = await db.execute(
                            select(Media)
                            .join(ListItem, ListItem.media_id == Media.id)
                            .where(
                                ListItem.list_id == watchlist.id,
                                Media.tmdb_id.isnot(None),
                                Media.media_type.in_([MediaType.movie, MediaType.series]),
                            )
                        )
                        local_watchlist_items = list(local_items_result.scalars().all())

                    watchlist_pushed = 0
                    if local_watchlist_items:
                        # Additive only: a full push only knows the current local
                        # watchlist list, not what changed since last time, so it
                        # must never remove items from the user's real Plex
                        # watchlist — only the explicit add/remove action on the
                        # local list (_push_list_item_to_plex_watchlist) does that.
                        remote_items = await plex.get_watchlist(conn.token)
                        remote_tmdb_ids: set[int] = set()
                        for item in remote_items:
                            for guid in item.get("Guid", []) or []:
                                gid = guid.get("id", "")
                                if gid.startswith("tmdb://"):
                                    try:
                                        remote_tmdb_ids.add(int(gid[7:]))
                                    except ValueError:
                                        pass
                        for media in local_watchlist_items:
                            if media.tmdb_id in remote_tmdb_ids:
                                continue
                            plex_type = "movie" if media.media_type == MediaType.movie else "show"
                            rating_key = await plex.resolve_tmdb_ratingkey(conn.token, media.tmdb_id, plex_type)
                            if not rating_key:
                                logger.warning(
                                    "Full push: could not resolve Plex ratingKey for tmdb_id=%s (%s), connection %s",
                                    media.tmdb_id, plex_type, connection_id,
                                )
                                continue
                            if await plex.add_to_watchlist(conn.token, rating_key):
                                watchlist_pushed += 1
                    logger.info(
                        "Full push for connection %s: pushed %s item(s) to Plex watchlist",
                        connection_id,
                        watchlist_pushed,
                    )
                except Exception as exc:
                    logger.warning("Full push: Plex watchlist push failed for connection %s: %s", connection_id, exc)

            watched_ids: set[int] = set()
            ratings_map: RatingChanges = {}

            if conn.push_watched:
                watched_result = await db.execute(
                    select(WatchEvent.media_id).where(WatchEvent.user_id == user_id).distinct()
                )
                watched_ids = {row[0] for row in watched_result.all()}

            if conn.push_ratings:
                ratings_result = await db.execute(
                    select(Rating.media_id, Rating.season_number, Rating.rating).where(
                        Rating.user_id == user_id,
                        Rating.rating.isnot(None),
                        Rating.episode_order.is_(None),
                    )
                )
                ratings_map = {
                    (media_id, season_number): float(rating)
                    for media_id, season_number, rating in ratings_result.all()
                }

            all_media_ids = watched_ids | {media_id for media_id, _ in ratings_map}
            if not all_media_ids:
                await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(status=SyncStatus.completed, total_items=0, processed_items=0))
                await db.commit()
                print(f"Full push for connection {connection_id}: nothing to push")
                return

            # Fast path: items we've already synced from this server have a known source_id
            source_ids_map: dict[int, list[str]] = {}
            all_media_list = list(all_media_ids)
            for i in range(0, len(all_media_list), _MAX_IN_PARAMS):
                chunk = all_media_list[i : i + _MAX_IN_PARAMS]
                files_chunk = await db.execute(
                    select(CollectionFile.source_id, Collection.media_id)
                    .join(Collection, Collection.id == CollectionFile.collection_id)
                    .where(
                        Collection.user_id == user_id,
                        Collection.media_id.in_(chunk),
                        CollectionFile.source == conn_source,
                        CollectionFile.source_id.isnot(None),
                    )
                )
                for source_id, media_id in files_chunk.all():
                    source_ids_map.setdefault(media_id, []).append(source_id)

            # Slow path: unknown items and Plex season ratings need media metadata.
            missing_ids = all_media_ids - set(source_ids_map)
            season_rating_ids = {
                media_id
                for media_id, season_number in ratings_map
                if season_number is not None
            }
            lookup_media_ids = missing_ids | season_rating_ids
            media_info: dict[int, Media] = {}
            show_tmdb_map: dict[int, int] = {}  # show.id → show.tmdb_id

            if lookup_media_ids:
                media_rows_list = await _select_in_chunks(
                    db,
                    lambda chunk: select(Media).where(Media.id.in_(chunk)),
                    list(lookup_media_ids),
                )
                for media in media_rows_list:
                    media_info[media.id] = media

                show_ids_needed = {m.show_id for m in media_info.values() if m.show_id is not None}
                if show_ids_needed:
                    show_ids_list = list(show_ids_needed)
                    for i in range(0, len(show_ids_list), _MAX_IN_PARAMS):
                        chunk = show_ids_list[i : i + _MAX_IN_PARAMS]
                        show_rows = await db.execute(select(Show.id, Show.tmdb_id).where(Show.id.in_(chunk)))
                        for row in show_rows.all():
                            show_tmdb_map[row[0]] = row[1]

            # Build push list: (action, source_id, [rating])
            push_items: list[tuple] = []

            if conn.push_watched:
                for mid in watched_ids:
                    for sid in source_ids_map.get(mid, []):
                        push_items.append(("watched", sid))

            if conn.push_ratings:
                for (mid, season_number), rating in ratings_map.items():
                    if season_number is not None:
                        continue
                    for sid in source_ids_map.get(mid, []):
                        push_items.append(("rating", sid, rating))

            # Items that need live lookup: defer as coroutines resolved during push.
            lookup_items: list[tuple] = []

            if missing_ids:
                if conn.push_watched:
                    for mid in watched_ids & missing_ids:
                        if mid in media_info:
                            lookup_items.append(("watched", mid))
                if conn.push_ratings:
                    for key, rating in ratings_map.items():
                        mid, season_number = key
                        if season_number is None and mid in missing_ids and mid in media_info:
                            lookup_items.append(("rating", mid, rating))
            if conn.type == "plex" and conn.push_ratings:
                for (mid, season_number), rating in ratings_map.items():
                    if season_number is not None and mid in media_info:
                        lookup_items.append(("season_rating", mid, season_number, rating))

            total = len(push_items) + len(lookup_items)
            if total == 0:
                await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(status=SyncStatus.completed, total_items=0, processed_items=0))
                await db.commit()
                print(f"Full push for connection {connection_id}: no items found for this server")
                return

            await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(total_items=total, processed_items=0))
            await db.commit()
            print(f"Full push for connection {connection_id}: pushing {total} items ({len(push_items)} known, {len(lookup_items)} via live lookup)...")

            sem = asyncio.Semaphore(10)
            _PROGRESS_INTERVAL = 20

            def _extract_source_id(item_dict: dict | None) -> str | None:
                if not item_dict:
                    return None
                if conn.type == "plex":
                    rk = item_dict.get("ratingKey")
                    return str(rk) if rk else None
                return item_dict.get("Id")

            async def _find_source_id(mid: int) -> str | None:
                m = media_info.get(mid)
                if not m or not m.tmdb_id:
                    return None
                if m.media_type == MediaType.movie:
                    if conn.type == "plex":
                        found = await plex.find_movie_by_tmdb_id(conn.url, conn.token, m.tmdb_id)
                    elif conn.type == "jellyfin":
                        found = await jellyfin.find_movie_by_tmdb_id(conn.url, conn.token, m.tmdb_id)
                    else:
                        found = await emby.find_movie_by_tmdb_id(conn.url, conn.token, m.tmdb_id)
                elif m.media_type == MediaType.episode:
                    show_tmdb = show_tmdb_map.get(m.show_id) if m.show_id else None
                    if not show_tmdb or m.season_number is None or m.episode_number is None:
                        return None
                    if conn.type == "plex":
                        found = await plex.find_episode_by_ids(conn.url, conn.token, show_tmdb, m.season_number, m.episode_number)
                    elif conn.type == "jellyfin":
                        found = await jellyfin.find_episode_by_ids(conn.url, conn.token, show_tmdb, m.season_number, m.episode_number)
                    else:
                        found = await emby.find_episode_by_ids(conn.url, conn.token, show_tmdb, m.season_number, m.episode_number)
                else:
                    return None
                return _extract_source_id(found)

            async def _push_known(client: _httpx.AsyncClient, item: tuple) -> bool:
                async with sem:
                    try:
                        if item[0] == "watched":
                            sid = item[1]
                            if conn.type == "plex":
                                return await plex.mark_watched(conn.url, conn.token, sid, client=client)
                            elif conn.type == "jellyfin":
                                return await jellyfin.mark_watched(conn.url, conn.token, conn.server_user_id, sid, client=client)
                            else:
                                return await emby.mark_watched(conn.url, conn.token, conn.server_user_id, sid, client=client)
                        else:
                            sid, rating = item[1], item[2]
                            if conn.type == "plex":
                                return await plex.set_rating(conn.url, conn.token, sid, rating, client=client)
                            elif conn.type == "jellyfin":
                                return await jellyfin.set_rating(conn.url, conn.token, conn.server_user_id, sid, rating, client=client)
                            else:
                                return await emby.set_rating(conn.url, conn.token, conn.server_user_id, sid, rating, client=client)
                    except Exception:
                        return False

            async def _push_lookup(client: _httpx.AsyncClient, item: tuple) -> bool:
                async with sem:
                    try:
                        mid = item[1]
                        if item[0] == "season_rating":
                            media = media_info.get(mid)
                            if not media or not media.tmdb_id:
                                return False
                            sid = await plex.resolve_season_rating_key(
                                conn.url,
                                conn.token,
                                media.tmdb_id,
                                item[2],
                            )
                            if not sid:
                                return False
                            return await plex.set_rating(
                                conn.url,
                                conn.token,
                                sid,
                                item[3],
                                client=client,
                            )
                        sid = await _find_source_id(mid)
                        if not sid:
                            return False
                        if item[0] == "watched":
                            if conn.type == "plex":
                                return await plex.mark_watched(conn.url, conn.token, sid, client=client)
                            elif conn.type == "jellyfin":
                                return await jellyfin.mark_watched(conn.url, conn.token, conn.server_user_id, sid, client=client)
                            else:
                                return await emby.mark_watched(conn.url, conn.token, conn.server_user_id, sid, client=client)
                        else:
                            rating = item[2]
                            if conn.type == "plex":
                                return await plex.set_rating(conn.url, conn.token, sid, rating, client=client)
                            elif conn.type == "jellyfin":
                                return await jellyfin.set_rating(conn.url, conn.token, conn.server_user_id, sid, rating, client=client)
                            else:
                                return await emby.set_rating(conn.url, conn.token, conn.server_user_id, sid, rating, client=client)
                    except Exception:
                        return False

            done = 0
            succeeded = 0
            failed_count = 0

            async with _httpx.AsyncClient(timeout=_httpx.Timeout(15.0), follow_redirects=False) as client:
                coros = (
                    [_push_known(client, item) for item in push_items]
                    + [_push_lookup(client, item) for item in lookup_items]
                )
                for future in asyncio.as_completed(coros):
                    result = await future
                    done += 1
                    if result is True:
                        succeeded += 1
                    else:
                        failed_count += 1
                    if done % _PROGRESS_INTERVAL == 0:
                        await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(processed_items=done))
                        await db.commit()
                        await _raise_if_cancelled(db, job_id)

            await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(
                status=SyncStatus.completed,
                processed_items=total,
                stats={"succeeded": succeeded, "failed": failed_count},
            ))
            await db.commit()
            print(f"Full push for connection {connection_id}: {succeeded}/{total} succeeded, {failed_count} failed")

        except SyncCancelled:
            print(f"Full push for connection {connection_id} cancelled")
            await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(status=SyncStatus.cancelled))
            await db.commit()

        except Exception as e:
            import traceback
            traceback.print_exc()
            await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(status=SyncStatus.failed, error_message=str(e)[:900]))
            await db.commit()


@router.post("/connection/{connection_id}/push")
async def push_upstream(
    connection_id: int,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    conn = await _get_connection_or_404(db, connection_id, current_user.id)
    if not (
        conn.push_collection
        or conn.push_watched
        or conn.push_ratings
        or conn.push_playback
    ):
        raise HTTPException(
            status_code=400,
            detail="Enable 'Scrob → Server' push flags for this connection first",
        )

    source_map = {"jellyfin": CollectionSource.jellyfin, "emby": CollectionSource.emby, "plex": CollectionSource.plex, "nuvio": CollectionSource.nuvio}
    source = source_map.get(conn.type, CollectionSource.jellyfin)
    job = SyncJob(user_id=current_user.id, source=source, status=SyncStatus.pending, connection_id=connection_id, job_type="push")
    db.add(job)
    await db.commit()
    await db.refresh(job)

    background_tasks.add_task(_run_full_push, current_user.id, connection_id, job.id)
    return {"status": "started", "job_id": job.id, "message": "Full upstream push is running in the background"}
