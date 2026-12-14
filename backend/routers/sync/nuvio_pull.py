"""Nuvio sync: watch history and progress."""

import asyncio
import logging
import re
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy import select, update, func

from db import engine
from models.media import Media
from models.collection import Collection, CollectionFile
from models.users import UserSettings
from models.connections import MediaServerConnection
from models.sync import SyncJob, SyncStatus
from models.events import WatchEvent
from models.playback_progress import PlaybackProgress
from datetime import datetime, timezone
from models.base import MediaType, CollectionSource
from core import nuvio, tmdb
from core.image_cache import pre_cache_all_collected_bg

logger = logging.getLogger("uvicorn.error")

from routers.sync.common import (
    SyncCancelled,
    TMDB_CONCURRENCY,
    _get_effective_tmdb_key,
    _stamp_matched_show_warnings,
    _sync_semaphore,
    sync_shows_batch,
)
from routers.sync.fan_out import (
    _fan_out_changes_to_other_connections,
)
from routers.sync.items import (
    sync_items,
)

def _parse_nuvio_tmdb_id(content_id: object) -> int | None:
    value = str(content_id or "")
    if not value.startswith("tmdb:"):
        return None
    try:
        return int(value[5:])
    except ValueError:
        return None


async def _resolve_nuvio_tmdb_ids(
    records: list[dict],
    db: AsyncSession,
    user_id: int,
    api_key: str,
) -> dict[str, int]:
    content_types: dict[str, str] = {}
    resolved: dict[str, int] = {}
    for record in records:
        content_id = str(record.get("content_id") or "").strip()
        if not content_id:
            continue
        if tmdb_id := _parse_nuvio_tmdb_id(content_id):
            resolved[content_id] = tmdb_id
        elif re.fullmatch(r"tt\d+", content_id, flags=re.IGNORECASE):
            content_types.setdefault(content_id, str(record.get("content_type") or "").lower())

    unresolved = set(content_types) - set(resolved)
    if unresolved:
        existing_result = await db.execute(
            select(CollectionFile.source_id, Media.tmdb_id)
            .join(Collection, Collection.id == CollectionFile.collection_id)
            .join(Media, Media.id == Collection.media_id)
            .where(
                Collection.user_id == user_id,
                CollectionFile.source == CollectionSource.nuvio,
                Media.tmdb_id.isnot(None),
            )
        )
        for source_id, tmdb_id in existing_result.all():
            parts = str(source_id).split(":")
            if len(parts) >= 2 and parts[1] in unresolved:
                resolved[parts[1]] = int(tmdb_id)
        unresolved -= set(resolved)

    semaphore = asyncio.Semaphore(TMDB_CONCURRENCY)

    async def resolve_imdb_id(content_id: str) -> None:
        async with semaphore:
            try:
                result = await tmdb.find_by_external_id(content_id, "imdb_id", api_key=api_key)
                result_key = "movie_results" if content_types[content_id] == "movie" else "tv_results"
                matches = result.get(result_key) or []
                if matches and matches[0].get("id") is not None:
                    resolved[content_id] = int(matches[0]["id"])
            except Exception as exc:
                logger.warning(
                    "Failed to resolve Nuvio IMDb ID %s through TMDB: %s",
                    content_id,
                    exc,
                )

    if unresolved:
        await asyncio.gather(*(resolve_imdb_id(content_id) for content_id in sorted(unresolved)))
        logger.info(
            "Resolved %s/%s new Nuvio IMDb IDs through TMDB",
            len(unresolved & set(resolved)),
            len(unresolved),
        )
    return resolved


def _nuvio_datetime(epoch_ms: object) -> datetime | None:
    try:
        return datetime.fromtimestamp(int(epoch_ms) / 1000, tz=timezone.utc).replace(tzinfo=None)
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def _normalize_nuvio_item(
    record: dict,
    profile_id: int,
    watched: bool = False,
    tmdb_id: int | None = None,
) -> tuple[MediaType, dict] | None:
    tmdb_id = tmdb_id or _parse_nuvio_tmdb_id(record.get("content_id"))
    if tmdb_id is None:
        return None

    content_type = str(record.get("content_type") or "").lower()
    season = record.get("season")
    episode = record.get("episode")
    is_episode = content_type == "series" and season is not None and episode is not None
    if content_type == "movie":
        media_type = MediaType.movie
    elif is_episode:
        media_type = MediaType.episode
    elif content_type == "series":
        media_type = MediaType.series
    else:
        return None

    content_id = str(record["content_id"])
    source_id = f"{profile_id}:{content_id}"
    if is_episode:
        source_id = f"{source_id}:s{season}e{episode}"
    last_played = _nuvio_datetime(record.get("watched_at") or record.get("last_watched"))
    title = record.get("title") or record.get("name") or content_id

    item = {
        "Id": source_id,
        "Name": title,
        "ProviderIds": {} if is_episode else {"Tmdb": str(tmdb_id)},
        "MediaStreams": [],
        "Path": None,
        "SeriesId": content_id if is_episode else None,
        "SeriesName": title if is_episode else None,
        "ParentIndexNumber": int(season) if season is not None else None,
        "IndexNumber": int(episode) if episode is not None else None,
        "UserData": {
            "Played": watched,
            "PlayCount": 1 if watched else 0,
            "LastPlayedDate": last_played.isoformat() if last_played else None,
        },
    }
    return media_type, item


async def _apply_nuvio_watch_history(
    db: AsyncSession,
    user_id: int,
    rows: list[dict],
    show_map: dict[str, int],
    tmdb_ids: dict[str, int],
) -> set[int]:
    standalone_tmdb_ids = {
        tmdb_id
        for row in rows
        if (
            str(row.get("content_type") or "").lower() == "movie"
            or (row.get("season") is None and row.get("episode") is None)
        )
        if (tmdb_id := tmdb_ids.get(str(row.get("content_id") or ""))) is not None
    }
    standalone_by_key: dict[tuple[MediaType, int], Media] = {}
    if standalone_tmdb_ids:
        result = await db.execute(
            select(Media).where(
                Media.media_type.in_([MediaType.movie, MediaType.series]),
                Media.tmdb_id.in_(standalone_tmdb_ids),
            )
        )
        standalone_by_key = {
            (media.media_type, media.tmdb_id): media
            for media in result.scalars().all()
            if media.tmdb_id is not None
        }

    show_ids = set(show_map.values())
    episodes_by_key: dict[tuple[int, int, int], Media] = {}
    if show_ids:
        result = await db.execute(
            select(Media).where(
                Media.media_type == MediaType.episode,
                Media.show_id.in_(show_ids),
            )
        )
        episodes_by_key = {
            (media.show_id, media.season_number, media.episode_number): media
            for media in result.scalars().all()
            if media.show_id is not None
            and media.season_number is not None
            and media.episode_number is not None
        }

    candidates: list[tuple[Media, datetime]] = []
    for row in rows:
        content_id = str(row.get("content_id") or "")
        tmdb_id = tmdb_ids.get(content_id)
        watched_at = _nuvio_datetime(row.get("watched_at"))
        if tmdb_id is None or watched_at is None:
            continue
        content_type = str(row.get("content_type") or "").lower()
        season = row.get("season")
        episode = row.get("episode")
        if content_type == "movie":
            media = standalone_by_key.get((MediaType.movie, tmdb_id))
        elif season is None or episode is None:
            media = standalone_by_key.get((MediaType.series, tmdb_id))
        else:
            show_id = show_map.get(content_id)
            media = (
                episodes_by_key.get((show_id, int(season), int(episode)))
                if show_id is not None
                else None
            )
        if media is not None:
            candidates.append((media, watched_at))

    if not candidates:
        return set()
    media_ids = {media.id for media, _ in candidates}
    existing_result = await db.execute(
        select(WatchEvent.media_id, WatchEvent.watched_at).where(
            WatchEvent.user_id == user_id,
            WatchEvent.media_id.in_(media_ids),
        )
    )
    existing = set(existing_result.all())
    added_media_ids: set[int] = set()
    for media, watched_at in candidates:
        key = (media.id, watched_at)
        if key in existing:
            continue
        db.add(
            WatchEvent(
                user_id=user_id,
                media_id=media.id,
                watched_at=watched_at,
                completed=True,
                play_count=1,
                progress_percent=1.0,
            )
        )
        existing.add(key)
        added_media_ids.add(media.id)
    await db.commit()
    return added_media_ids


async def _apply_nuvio_progress(
    db: AsyncSession,
    user_id: int,
    rows: list[dict],
    show_map: dict[str, int],
    tmdb_ids: dict[str, int],
) -> None:
    movie_tmdb_ids = {
        tmdb_id
        for row in rows
        if str(row.get("content_type") or "").lower() == "movie"
        if (tmdb_id := tmdb_ids.get(str(row.get("content_id") or ""))) is not None
    }
    movies_by_tmdb: dict[int, Media] = {}
    if movie_tmdb_ids:
        result = await db.execute(
            select(Media).where(Media.media_type == MediaType.movie, Media.tmdb_id.in_(movie_tmdb_ids))
        )
        movies_by_tmdb = {media.tmdb_id: media for media in result.scalars().all() if media.tmdb_id is not None}

    show_ids = set(show_map.values())
    episodes_by_key: dict[tuple[int, int, int], Media] = {}
    if show_ids:
        result = await db.execute(
            select(Media).where(Media.media_type == MediaType.episode, Media.show_id.in_(show_ids))
        )
        episodes_by_key = {
            (media.show_id, media.season_number, media.episode_number): media
            for media in result.scalars().all()
            if media.show_id is not None and media.season_number is not None and media.episode_number is not None
        }

    media_rows: list[tuple[dict, Media]] = []
    for row in rows:
        content_id = str(row.get("content_id") or "")
        tmdb_id = tmdb_ids.get(content_id)
        if tmdb_id is None:
            continue
        if str(row.get("content_type") or "").lower() == "movie":
            media = movies_by_tmdb.get(tmdb_id)
        else:
            season = row.get("season")
            episode = row.get("episode")
            show_id = show_map.get(content_id)
            media = (
                episodes_by_key.get((show_id, int(season), int(episode)))
                if show_id is not None and season is not None and episode is not None
                else None
            )
        if media is not None:
            media_rows.append((row, media))

    if not media_rows:
        return

    media_ids = {media.id for _, media in media_rows}
    existing_result = await db.execute(
        select(PlaybackProgress).where(
            PlaybackProgress.user_id == user_id,
            PlaybackProgress.media_id.in_(media_ids),
        )
    )
    existing = {progress.media_id: progress for progress in existing_result.scalars().all()}

    for row, media in media_rows:
        try:
            position_ms = max(0, int(row.get("position") or 0))
            duration_ms = max(0, int(row.get("duration") or 0))
        except (TypeError, ValueError):
            continue
        if duration_ms <= 0:
            continue
        progress_percent = min(1.0, position_ms / duration_ms)
        progress = existing.get(media.id)
        if 0.05 <= progress_percent < 0.90:
            updated_at = _nuvio_datetime(row.get("last_watched")) or datetime.utcnow()
            if progress:
                progress.progress_percent = progress_percent
                progress.progress_seconds = position_ms // 1000
                progress.updated_at = updated_at
            else:
                progress = PlaybackProgress(
                    user_id=user_id,
                    media_id=media.id,
                    progress_percent=progress_percent,
                    progress_seconds=position_ms // 1000,
                    updated_at=updated_at,
                )
                db.add(progress)
                existing[media.id] = progress
        elif progress:
            await db.delete(progress)
            existing.pop(media.id, None)
    await db.commit()


async def run_nuvio_sync(
    user_id: int,
    job_id: int,
    movie_limit: int,
    show_limit: int,
    connection_id: int | None = None,
):
    async with _sync_semaphore:
        await _run_nuvio_sync(user_id, job_id, movie_limit, show_limit, connection_id)


async def _run_nuvio_sync(
    user_id: int,
    job_id: int,
    movie_limit: int,
    show_limit: int,
    connection_id: int | None = None,
):
    logger.info("Starting Nuvio sync for user %s, job %s", user_id, job_id)
    async_session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with async_session() as db:
        try:
            await db.execute(
                update(SyncJob)
                .where(SyncJob.id == job_id)
                .values(status=SyncStatus.running, processed_items=0, total_items=0)
            )
            await db.commit()

            settings_result = await db.execute(select(UserSettings).where(UserSettings.user_id == user_id))
            settings = settings_result.scalar_one_or_none()
            tmdb_api_key = await _get_effective_tmdb_key(db, settings)

            conn_query = select(MediaServerConnection).where(
                MediaServerConnection.user_id == user_id,
                MediaServerConnection.type == "nuvio",
            )
            if connection_id:
                conn_query = conn_query.where(MediaServerConnection.id == connection_id)
            else:
                conn_query = conn_query.order_by(MediaServerConnection.id.asc()).limit(1)
            conn_result = await db.execute(conn_query)
            conn = conn_result.scalar_one_or_none()
            if not conn or not tmdb_api_key:
                raise RuntimeError("Missing Nuvio connection or TMDB API key")

            try:
                profile_id = int(conn.server_user_id or "")
            except ValueError:
                raise RuntimeError("Invalid Nuvio profile index")
            if profile_id < 1 or profile_id > 6:
                raise RuntimeError("Invalid Nuvio profile index")

            session, data = await nuvio.pull_sync_data(conn.url, conn.token, profile_id)
            # Supabase refresh tokens rotate. Persist the replacement before doing
            # any expensive metadata work so the connection remains recoverable.
            conn.token = session.refresh_token
            await db.commit()

            library_records = data["library"] if conn.sync_collection else []
            watched_records = data["watched"] if conn.sync_watched else []
            progress_records = data["progress"] if conn.sync_playback else []
            logger.info(
                "Nuvio profile %s (index #%s): pulled %s library, %s watched, "
                "and %s progress records; enabled for this sync: %s library, "
                "%s watched, %s progress",
                conn.server_username or f"#{profile_id}",
                profile_id,
                len(data["library"]),
                len(data["watched"]),
                len(data["progress"]),
                len(library_records),
                len(watched_records),
                len(progress_records),
            )

            all_nuvio_records = [*library_records, *watched_records, *progress_records]
            tmdb_ids = await _resolve_nuvio_tmdb_ids(
                all_nuvio_records,
                db,
                user_id,
                tmdb_api_key,
            )
            normalized_library = [
                normalized
                for record in library_records
                if (
                    normalized := _normalize_nuvio_item(
                        record,
                        profile_id,
                        tmdb_id=tmdb_ids.get(str(record.get("content_id") or "")),
                    )
                )
                is not None
            ]
            normalized_watched = [
                normalized
                for record in watched_records
                if (
                    normalized := _normalize_nuvio_item(
                        record,
                        profile_id,
                        watched=True,
                        tmdb_id=tmdb_ids.get(str(record.get("content_id") or "")),
                    )
                )
                is not None
            ]
            normalized_progress = [
                normalized
                for record in progress_records
                if (
                    normalized := _normalize_nuvio_item(
                        record,
                        profile_id,
                        tmdb_id=tmdb_ids.get(str(record.get("content_id") or "")),
                    )
                )
                is not None
            ]
            skipped_nuvio_records = len(all_nuvio_records) - (
                len(normalized_library) + len(normalized_watched) + len(normalized_progress)
            )

            if movie_limit:
                normalized_library = [
                    *[entry for entry in normalized_library if entry[0] == MediaType.movie][:movie_limit],
                    *[entry for entry in normalized_library if entry[0] != MediaType.movie],
                ]
            if show_limit:
                normalized_library = [
                    *[entry for entry in normalized_library if entry[0] != MediaType.series],
                    *[entry for entry in normalized_library if entry[0] == MediaType.series][:show_limit],
                ]

            series_tmdb_map = {
                str(record.get("content_id")): tmdb_id
                for record in [*library_records, *watched_records, *progress_records]
                if str(record.get("content_type") or "").lower() == "series"
                if (tmdb_id := tmdb_ids.get(str(record.get("content_id") or ""))) is not None
            }
            if series_tmdb_map:
                show_map, show_id_to_tmdb = await sync_shows_batch(
                    series_tmdb_map,
                    db,
                    api_key=tmdb_api_key,
                )
            else:
                show_map, show_id_to_tmdb = {}, {}

            all_entries = [*normalized_library, *normalized_watched, *normalized_progress]
            await db.execute(
                update(SyncJob).where(SyncJob.id == job_id).values(total_items=len(all_entries))
            )
            await db.commit()

            stats = {"movies": 0, "series": 0, "episodes": 0, "skipped": skipped_nuvio_records, "errors": 0}
            warnings: list[dict] = []
            new_watched_ids: set[int] = set()
            new_collected_ids: set[int] = set()

            async def sync_group(
                entries: list[tuple[MediaType, dict]],
                media_type: MediaType,
                *,
                sync_collection: bool,
                sync_watched: bool,
            ) -> None:
                items = [item for item_type, item in entries if item_type == media_type]
                if not items:
                    return
                group_warnings = await sync_items(
                    items,
                    media_type,
                    CollectionSource.nuvio,
                    db,
                    stats,
                    user_id,
                    job_id,
                    show_map if media_type == MediaType.episode else {},
                    api_key=tmdb_api_key,
                    show_id_to_tmdb=show_id_to_tmdb if media_type == MediaType.episode else {},
                    sync_collection=sync_collection,
                    sync_watched=sync_watched,
                    sync_ratings=False,
                    new_watched_ids=new_watched_ids,
                    new_collected_ids=new_collected_ids,
                    connection_id=conn.id,
                )
                warnings.extend(group_warnings)

            for media_type in (MediaType.movie, MediaType.series, MediaType.episode):
                await sync_group(
                    normalized_library,
                    media_type,
                    sync_collection=True,
                    sync_watched=False,
                )
            for media_type in (MediaType.movie, MediaType.series, MediaType.episode):
                await sync_group(
                    normalized_watched,
                    media_type,
                    sync_collection=False,
                    sync_watched=False,
                )
            for media_type in (MediaType.movie, MediaType.series, MediaType.episode):
                await sync_group(
                    normalized_progress,
                    media_type,
                    sync_collection=False,
                    sync_watched=False,
                )

            if watched_records:
                new_watched_ids.update(
                    await _apply_nuvio_watch_history(
                        db,
                        user_id,
                        watched_records,
                        show_map,
                        tmdb_ids,
                    )
                )

            if progress_records:
                await _apply_nuvio_progress(db, user_id, progress_records, show_map, tmdb_ids)

            await _fan_out_changes_to_other_connections(
                db,
                user_id,
                conn.id,
                new_watched_ids,
                {},
                settings=settings,
                exclude_cloud_source=CollectionSource.nuvio,
                new_collected_ids=new_collected_ids,
            )
            warnings = await _stamp_matched_show_warnings(db, user_id, warnings)
            await db.execute(
                update(SyncJob)
                .where(SyncJob.id == job_id)
                .values(
                    status=SyncStatus.completed,
                    stats=stats,
                    warnings=warnings or None,
                    updated_at=func.now(),
                )
            )
            await db.commit()
            asyncio.create_task(pre_cache_all_collected_bg())
            logger.info("Nuvio sync job %s completed. Stats: %s", job_id, stats)
        except SyncCancelled:
            logger.info("Nuvio sync job %s cancelled", job_id)
            await db.rollback()
            await db.execute(
                update(SyncJob)
                .where(SyncJob.id == job_id)
                .values(status=SyncStatus.cancelled, stats=stats, updated_at=func.now())
            )
            await db.commit()
        except Exception as exc:
            logger.exception("Nuvio sync job %s failed", job_id)
            await db.rollback()
            await db.execute(
                update(SyncJob)
                .where(SyncJob.id == job_id)
                .values(status=SyncStatus.failed, error_message=str(exc)[:900])
            )
            await db.commit()
