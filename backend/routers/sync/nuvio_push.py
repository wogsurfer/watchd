"""Building Nuvio library, watched and progress items for pushes."""

import asyncio
import logging
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from models.media import Media
from models.show import Show
from models.collection import Collection
from models.connections import MediaServerConnection
from models.events import WatchEvent
from models.playback_progress import PlaybackProgress
from datetime import datetime, timezone
from models.base import MediaType
from core import nuvio, tmdb

logger = logging.getLogger("uvicorn.error")

from routers.sync.common import (
    TMDB_CONCURRENCY,
    _nuvio_push_locks,
    _select_in_chunks,
)

def _nuvio_profile_id(conn: MediaServerConnection) -> int:
    return nuvio.parse_profile_id(conn.server_user_id)


def _nuvio_imdb_id(entity: Media | Show | None) -> str | None:
    if entity is None:
        return None
    data = entity.tmdb_data or {}
    value = data.get("imdb_id") or (data.get("external_ids") or {}).get("imdb_id")
    imdb_id = str(value or "").strip()
    return imdb_id if imdb_id.startswith("tt") and imdb_id[2:].isdigit() else None


async def _ensure_nuvio_imdb_ids(
    media_rows: list[Media],
    shows_by_id: dict[int, Show],
    api_key: str | None,
    shows_by_tmdb: dict[int, Show] | None = None,
) -> None:
    shows_by_tmdb = shows_by_tmdb or {}
    if not api_key:
        return

    targets: dict[tuple[str, int], Media | Show] = {}
    for media in media_rows:
        if media.media_type == MediaType.episode:
            show = shows_by_id.get(media.show_id)
            if show and show.tmdb_id and not _nuvio_imdb_id(show):
                targets[("tv", show.tmdb_id)] = show
        elif media.tmdb_id:
            entity: Media | Show = (
                shows_by_tmdb.get(media.tmdb_id)
                if media.media_type == MediaType.series
                else media
            ) or media
            if _nuvio_imdb_id(entity):
                continue
            target_type = "movie" if media.media_type == MediaType.movie else "tv"
            targets[(target_type, media.tmdb_id)] = entity
    if not targets:
        return

    semaphore = asyncio.Semaphore(TMDB_CONCURRENCY)

    async def fetch_imdb_id(target_type: str, tmdb_id: int, entity: Media | Show) -> None:
        async with semaphore:
            try:
                external_ids = await tmdb.get_external_ids(tmdb_id, target_type, api_key=api_key)
            except Exception as exc:
                logger.warning(
                    "Failed to resolve outbound Nuvio IMDb ID for TMDB %s (%s): %s",
                    tmdb_id,
                    target_type,
                    exc,
                )
                return
        imdb_id = str(external_ids.get("imdb_id") or "").strip()
        if not (imdb_id.startswith("tt") and imdb_id[2:].isdigit()):
            return
        tmdb_data = dict(entity.tmdb_data or {})
        stored_external_ids = dict(tmdb_data.get("external_ids") or {})
        stored_external_ids["imdb_id"] = imdb_id
        tmdb_data["external_ids"] = stored_external_ids
        entity.tmdb_data = tmdb_data

    await asyncio.gather(
        *[
            fetch_imdb_id(target_type, tmdb_id, entity)
            for (target_type, tmdb_id), entity in targets.items()
        ]
    )
    logger.info("Resolved %s outbound Nuvio IMDb identifiers through TMDB", len(targets))
def _nuvio_library_content_id(media: Media, show: Show | None = None) -> str | None:
    return _nuvio_imdb_id(show or media)


def _nuvio_genres(entity: Media | Show) -> list[str]:
    raw_genres = (entity.tmdb_data or {}).get("genres") or []
    genres: list[str] = []
    for genre in raw_genres:
        name = genre.get("name") if isinstance(genre, dict) else genre
        if name:
            genres.append(str(name))
    return genres


def _nuvio_library_item(
    media: Media,
    added_at: datetime,
    show: Show | None = None,
) -> dict | None:
    content_id = _nuvio_library_content_id(media, show)
    if not content_id:
        return None
    entity: Media | Show = show or media
    added = added_at if added_at.tzinfo else added_at.replace(tzinfo=timezone.utc)
    release_date = (
        entity.first_air_date
        if isinstance(entity, Show)
        else entity.release_date
    )
    return {
        "content_id": content_id,
        "content_type": "movie" if media.media_type == MediaType.movie else "series",
        "name": media.title if media.media_type == MediaType.series else entity.title,
        "poster": entity.poster_path,
        "poster_shape": "poster",
        "background": entity.backdrop_path,
        "description": entity.overview,
        "release_info": str(release_date or "")[:4] or None,
        "imdb_rating": entity.tmdb_rating,
        "genres": _nuvio_genres(entity),
        "added_at": int(added.timestamp() * 1000),
    }


async def _build_nuvio_library_items(
    db: AsyncSession,
    user_id: int,
    api_key: str | None = None,
) -> list[dict]:
    result = await db.execute(
        select(Collection.added_at, Media)
        .join(Media, Media.id == Collection.media_id)
        .where(Collection.user_id == user_id)
        .order_by(Collection.added_at, Collection.id)
    )
    rows = result.all()
    show_ids = {
        media.show_id
        for _, media in rows
        if media.media_type == MediaType.episode and media.show_id is not None
    }
    series_tmdb_ids = {
        media.tmdb_id
        for _, media in rows
        if media.media_type == MediaType.series and media.tmdb_id is not None
    }
    shows_by_id: dict[int, Show] = {}
    shows_by_tmdb: dict[int, Show] = {}
    if show_ids:
        shows = await _select_in_chunks(
            db,
            lambda chunk: select(Show).where(Show.id.in_(chunk)),
            list(show_ids),
        )
        shows_by_id = {show.id: show for show in shows}
    if series_tmdb_ids:
        series_shows = await _select_in_chunks(
            db,
            lambda chunk: select(Show).where(Show.tmdb_id.in_(chunk)),
            list(series_tmdb_ids),
        )
        shows_by_tmdb = {
            show.tmdb_id: show
            for show in series_shows
            if show.tmdb_id is not None
        }
    await _ensure_nuvio_imdb_ids(
        [media for _, media in rows],
        shows_by_id,
        api_key,
        shows_by_tmdb,
    )

    items_by_content_id: dict[str, dict] = {}
    for added_at, media in rows:
        show = (
            shows_by_id.get(media.show_id)
            if media.media_type == MediaType.episode
            else shows_by_tmdb.get(media.tmdb_id)
        )
        item = _nuvio_library_item(media, added_at, show)
        if item:
            items_by_content_id.setdefault(item["content_id"], item)
    return list(items_by_content_id.values())


async def _push_nuvio_library_delta(
    conn: MediaServerConnection,
    current_items: list[dict],
    changed_content_ids: set[str],
) -> bool:
    items_by_id = {item["content_id"]: item for item in current_items}
    additions = [
        items_by_id[content_id]
        for content_id in changed_content_ids
        if content_id in items_by_id
    ]
    removals = changed_content_ids - items_by_id.keys()
    lock = _nuvio_push_locks.setdefault(conn.id, asyncio.Lock())
    async with lock:
        session, _ = await nuvio.merge_library(
            conn.url,
            conn.token,
            _nuvio_profile_id(conn),
            additions=additions,
            removed_content_ids=set(removals),
        )
        conn.token = session.refresh_token
    return True


def _nuvio_watched_item(
    media: Media,
    watched_at: datetime | None,
    show: Show | None = None,
) -> dict | None:
    # Nuvio requires a timestamp for watched entries and has no unknown-date
    # representation. Do not fabricate one for a date-less local event.
    if watched_at is None:
        return None
    if watched_at.tzinfo is None:
        watched_at = watched_at.replace(tzinfo=timezone.utc)
    watched_epoch_ms = int(watched_at.timestamp() * 1000)

    if media.media_type == MediaType.movie and (content_id := _nuvio_imdb_id(media)):
        return {
            "content_id": content_id,
            "content_type": "movie",
            "title": media.title,
            "watched_at": watched_epoch_ms,
        }
    if (
        media.media_type == MediaType.episode
        and (content_id := _nuvio_imdb_id(show))
        and media.season_number is not None
        and media.episode_number is not None
    ):
        return {
            "content_id": content_id,
            "content_type": "series",
            "title": media.title,
            "season": media.season_number,
            "episode": media.episode_number,
            "watched_at": watched_epoch_ms,
        }
    if media.media_type == MediaType.series and (content_id := _nuvio_imdb_id(media)):
        return {
            "content_id": content_id,
            "content_type": "series",
            "title": media.title,
            "watched_at": watched_epoch_ms,
        }
    return None


async def _build_nuvio_watched_items(
    db: AsyncSession,
    user_id: int,
    media_ids: set[int] | None = None,
    api_key: str | None = None,
) -> list[dict]:
    event_query = (
        select(WatchEvent.media_id, WatchEvent.watched_at)
        .where(WatchEvent.user_id == user_id, WatchEvent.completed == True)
        .order_by(WatchEvent.watched_at.desc().nulls_last())
    )
    if media_ids is not None:
        if not media_ids:
            return []
        event_query = event_query.where(WatchEvent.media_id.in_(media_ids))
    event_result = await db.execute(event_query)
    latest_watched_at: dict[int, datetime | None] = {}
    for media_id, watched_at in event_result.all():
        latest_watched_at.setdefault(media_id, watched_at)
    if not latest_watched_at:
        return []

    media_rows = await _select_in_chunks(
        db,
        lambda chunk: select(Media).where(Media.id.in_(chunk)),
        list(latest_watched_at),
    )
    show_ids = {media.show_id for media in media_rows if media.show_id is not None}
    shows_by_id: dict[int, Show] = {}
    if show_ids:
        shows = await _select_in_chunks(
            db,
            lambda chunk: select(Show).where(Show.id.in_(chunk)),
            list(show_ids),
        )
        shows_by_id = {show.id: show for show in shows}

    await _ensure_nuvio_imdb_ids(media_rows, shows_by_id, api_key)
    items: list[dict] = []
    for media in media_rows:
        item = _nuvio_watched_item(
            media,
            latest_watched_at[media.id],
            shows_by_id.get(media.show_id),
        )
        if item:
            items.append(item)
    return items


def _nuvio_progress_item(
    progress: PlaybackProgress,
    media: Media,
    show: Show | None = None,
) -> dict | None:
    try:
        progress_seconds = max(0, int(progress.progress_seconds))
        progress_percent = float(progress.progress_percent)
    except (TypeError, ValueError):
        return None
    if progress_seconds <= 0 or progress_percent <= 0:
        return None

    position_ms = progress_seconds * 1000
    if media.runtime and media.runtime > 0:
        duration_ms = media.runtime * 60_000
    else:
        duration_ms = round(position_ms / max(min(progress_percent, 1.0), 0.01))
    duration_ms = max(position_ms, duration_ms)

    updated_at = progress.updated_at
    if updated_at.tzinfo is None:
        updated_at = updated_at.replace(tzinfo=timezone.utc)
    last_watched = int(updated_at.timestamp() * 1000)

    if media.media_type == MediaType.movie and (content_id := _nuvio_imdb_id(media)):
        return {
            "content_id": content_id,
            "content_type": "movie",
            "video_id": content_id,
            "position": position_ms,
            "duration": duration_ms,
            "last_watched": last_watched,
        }
    if (
        media.media_type == MediaType.episode
        and (content_id := _nuvio_imdb_id(show))
        and media.season_number is not None
        and media.episode_number is not None
    ):
        return {
            "content_id": content_id,
            "content_type": "series",
            "video_id": f"{content_id}:{media.season_number}:{media.episode_number}",
            "season": media.season_number,
            "episode": media.episode_number,
            "position": position_ms,
            "duration": duration_ms,
            "last_watched": last_watched,
        }
    return None


async def _build_nuvio_progress_items(
    db: AsyncSession,
    user_id: int,
    api_key: str | None = None,
) -> list[dict]:
    result = await db.execute(
        select(PlaybackProgress, Media)
        .join(Media, Media.id == PlaybackProgress.media_id)
        .where(PlaybackProgress.user_id == user_id)
        .order_by(Media.id)
    )
    rows = result.all()
    show_ids = {
        media.show_id
        for _, media in rows
        if media.media_type == MediaType.episode and media.show_id is not None
    }
    shows_by_id: dict[int, Show] = {}
    if show_ids:
        shows_result = await db.execute(select(Show).where(Show.id.in_(show_ids)))
        shows_by_id = {show.id: show for show in shows_result.scalars().all()}
    await _ensure_nuvio_imdb_ids([media for _, media in rows], shows_by_id, api_key)

    items: list[dict] = []
    for progress, media in rows:
        item = _nuvio_progress_item(progress, media, shows_by_id.get(media.show_id))
        if item:
            items.append(item)
    return items
