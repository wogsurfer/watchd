"""Technical-data refresh and where-to-watch lookups."""

import logging
from typing import Optional

logger = logging.getLogger(__name__)
from fastapi import Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from db import get_db
from models.media import Media
from models.collection import Collection, CollectionFile
from models.connections import MediaServerConnection
from models.base import MediaType, CollectionSource
from models.profile import UserProfileData
from core import tmdb
from dependencies import get_current_user
from models.users import User
from models.show import Show as ShowModel

from routers.media._router import router

from routers.media.common import (
    check_tmdb_key,
    get_user_tmdb_key,
)

async def refresh_technical_data(db: AsyncSession, media_ids: list[int], user_id: int) -> None:
    """For every CollectionFile the user has for the given media IDs, fetch fresh
    technical data (resolution, codecs, languages) from Plex, Jellyfin, or Emby.
    Manual entries are upgraded to the real source by searching all connections."""
    import core.plex as plex_client
    import core.jellyfin as jellyfin_client
    import core.emby as emby_client
    from models.show import Show as ShowModel

    # Load all connections for this user, grouped by type
    conns_result = await db.execute(
        select(MediaServerConnection).where(MediaServerConnection.user_id == user_id)
    )
    all_conns = conns_result.scalars().all()
    conns_by_id: dict[int, MediaServerConnection] = {c.id: c for c in all_conns}
    plex_conns    = [c for c in all_conns if c.type == "plex"]
    jellyfin_conns = [c for c in all_conns if c.type == "jellyfin"]
    emby_conns    = [c for c in all_conns if c.type == "emby"]

    if not all_conns:
        return

    files_result = await db.execute(
        select(CollectionFile, Collection, Media)
        .join(Collection, Collection.id == CollectionFile.collection_id)
        .join(Media, Media.id == Collection.media_id)
        .where(
            Collection.user_id == user_id,
            Collection.media_id.in_(media_ids),
        )
    )
    rows = files_result.all()
    if not rows:
        return

    # Pre-load shows for any episode rows
    show_ids = {media.show_id for _, _, media in rows if media.show_id is not None}
    show_tmdb_map: dict[int, int] = {}
    if show_ids:
        shows_result = await db.execute(select(ShowModel).where(ShowModel.id.in_(show_ids)))
        for s in shows_result.scalars().all():
            show_tmdb_map[s.id] = s.tmdb_id

    for cf, coll, media in rows:
        quality: dict = {}
        new_source: Optional[CollectionSource] = None
        new_source_id: Optional[str] = None
        new_connection_id: Optional[int] = None

        # Resolve the connection for this file (non-manual sources have connection_id set)
        conn = conns_by_id.get(cf.connection_id) if cf.connection_id else None

        if cf.source == CollectionSource.plex and conn and cf.source_id:
            item = await plex_client.get_item(conn.url, conn.token, cf.source_id)
            if item:
                quality = plex_client.extract_quality(item.get("Media", []))

        elif cf.source in (CollectionSource.jellyfin, CollectionSource.emby) and conn and cf.source_id:
            client_mod = jellyfin_client if cf.source == CollectionSource.jellyfin else emby_client
            item = await client_mod.get_item(conn.url, conn.token, cf.source_id, user_id=conn.server_user_id)
            if item:
                quality = client_mod.extract_quality(item.get("MediaStreams", []))
                if not quality.get("file_path") and item.get("Path"):
                    quality["file_path"] = item["Path"]

        elif cf.source == CollectionSource.manual and media.tmdb_id:
            # Try to find the item across all connections by TMDB metadata
            item = None
            if media.media_type == MediaType.movie:
                for c in plex_conns:
                    item = await plex_client.find_movie_by_tmdb_id(c.url, c.token, media.tmdb_id)
                    if item:
                        new_source = CollectionSource.plex
                        new_source_id = str(item.get("ratingKey", ""))
                        new_connection_id = c.id
                        quality = plex_client.extract_quality(item.get("Media", []))
                        break
                if not item:
                    for c in jellyfin_conns:
                        item = await jellyfin_client.find_movie_by_tmdb_id(c.url, c.token, media.tmdb_id)
                        if item:
                            new_source = CollectionSource.jellyfin
                            new_source_id = item.get("Id", "")
                            new_connection_id = c.id
                            quality = jellyfin_client.extract_quality(item.get("MediaStreams", []))
                            if not quality.get("file_path") and item.get("Path"):
                                quality["file_path"] = item["Path"]
                            break
                if not item:
                    for c in emby_conns:
                        item = await emby_client.find_movie_by_tmdb_id(c.url, c.token, media.tmdb_id)
                        if item:
                            new_source = CollectionSource.emby
                            new_source_id = item.get("Id", "")
                            new_connection_id = c.id
                            quality = emby_client.extract_quality(item.get("MediaStreams", []))
                            if not quality.get("file_path") and item.get("Path"):
                                quality["file_path"] = item["Path"]
                            break

            elif media.media_type == MediaType.episode and media.season_number is not None and media.episode_number is not None:
                series_tmdb_id = show_tmdb_map.get(media.show_id) if media.show_id else None
                if series_tmdb_id:
                    for c in plex_conns:
                        item = await plex_client.find_episode_by_ids(
                            c.url, c.token, series_tmdb_id, media.season_number, media.episode_number,
                        )
                        if item:
                            new_source = CollectionSource.plex
                            new_source_id = str(item.get("ratingKey", ""))
                            new_connection_id = c.id
                            quality = plex_client.extract_quality(item.get("Media", []))
                            break
                    if not item:
                        for c in jellyfin_conns:
                            item = await jellyfin_client.find_episode_by_ids(
                                c.url, c.token, series_tmdb_id, media.season_number, media.episode_number,
                            )
                            if item:
                                new_source = CollectionSource.jellyfin
                                new_source_id = item.get("Id", "")
                                new_connection_id = c.id
                                quality = jellyfin_client.extract_quality(item.get("MediaStreams", []))
                                if not quality.get("file_path") and item.get("Path"):
                                    quality["file_path"] = item["Path"]
                                break
                    if not item:
                        for c in emby_conns:
                            item = await emby_client.find_episode_by_ids(
                                c.url, c.token, series_tmdb_id, media.season_number, media.episode_number,
                            )
                            if item:
                                new_source = CollectionSource.emby
                                new_source_id = item.get("Id", "")
                                new_connection_id = c.id
                                quality = emby_client.extract_quality(item.get("MediaStreams", []))
                                if not quality.get("file_path") and item.get("Path"):
                                    quality["file_path"] = item["Path"]
                                break

        if not quality.get("resolution"):
            continue

        # Upgrade manual entry to the real source so future syncs work
        if new_source and new_source_id:
            cf.source = new_source
            cf.source_id = new_source_id
        if new_connection_id:
            cf.connection_id = new_connection_id

        if quality.get("resolution"):    cf.resolution         = quality["resolution"]
        if quality.get("video_codec"):   cf.video_codec        = quality["video_codec"]
        if quality.get("audio_codec"):   cf.audio_codec        = quality["audio_codec"]
        if quality.get("audio_channels"): cf.audio_channels    = quality["audio_channels"]
        if quality.get("audio_languages") is not None: cf.audio_languages    = quality["audio_languages"]
        if quality.get("subtitle_languages") is not None: cf.subtitle_languages = quality["subtitle_languages"]
        if quality.get("file_path"):     cf.file_path          = quality["file_path"]


@router.post("/movie/{tmdb_id}/refresh")
async def refresh_movie_metadata(
    tmdb_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Re-fetch TMDB metadata for a movie the user has in their library."""
    from core.enrichment import enrich_media

    result = await db.execute(
        select(Media).where(Media.tmdb_id == tmdb_id, Media.media_type == MediaType.movie)
    )
    media = result.scalar_one_or_none()
    if not media:
        raise HTTPException(status_code=404, detail="Movie not found")

    coll_result = await db.execute(
        select(Collection).where(Collection.user_id == current_user.id, Collection.media_id == media.id)
    )
    if not coll_result.scalar_one_or_none():
        raise HTTPException(status_code=403, detail="Movie not in your library")

    tmdb_key = await get_user_tmdb_key(db, current_user.id)
    await enrich_media(media, api_key=tmdb_key)

    await refresh_technical_data(db, [media.id], current_user.id)

    await db.commit()
    return {"message": "Metadata refreshed successfully"}


async def get_where_to_watch(
    db: AsyncSession,
    user_id: int,
    tmdb_id: int,
    media_type: MediaType,
    media: "Media | None" = None,
    show: "ShowModel | None" = None,
    tmdb_key: str | None = None,
) -> list[dict]:
    """Return a deduplicated list of local servers and streaming services where this title is available."""
    sources: list[dict] = []
    seen_names: set[str] = set()

    def _add(entry: dict) -> None:
        key = (entry["type"], entry["name"])
        if key not in seen_names:
            seen_names.add(key)
            sources.append(entry)

    # ── Local media servers ───────────────────────────────────────────────────
    if media_type == MediaType.movie:
        # Query across ALL Media rows for this tmdb_id so that a manually-matched
        # movie whose CollectionFile lives on a different row is still found.
        all_media_ids_q = await db.execute(
            select(Media.id)
            .join(Collection, Collection.media_id == Media.id)
            .where(
                Media.tmdb_id == tmdb_id,
                Media.media_type == MediaType.movie,
                Collection.user_id == user_id,
            )
        )
        all_media_ids = [r[0] for r in all_media_ids_q.all()]
        if all_media_ids:
            files_q = await db.execute(
                select(CollectionFile, MediaServerConnection)
                .join(Collection, Collection.id == CollectionFile.collection_id)
                .outerjoin(MediaServerConnection, MediaServerConnection.id == CollectionFile.connection_id)
                .where(Collection.media_id.in_(all_media_ids), Collection.user_id == user_id)
            )
            for cf, conn in files_q.all():
                name = conn.name if conn else cf.source.value.title()
                _add({"type": cf.source.value, "name": name, "logo": None})

    elif media_type == MediaType.series and show:
        files_q = await db.execute(
            select(CollectionFile.connection_id, CollectionFile.source, MediaServerConnection.name)
            .distinct()
            .join(Collection, Collection.id == CollectionFile.collection_id)
            .join(Media, Media.id == Collection.media_id)
            .outerjoin(MediaServerConnection, MediaServerConnection.id == CollectionFile.connection_id)
            .where(
                Media.show_id == show.id,
                Collection.user_id == user_id,
                Media.media_type == MediaType.episode,
            )
        )
        for _cid, src, conn_name in files_q.all():
            name = conn_name if conn_name else src.value.title()
            _add({"type": src.value, "name": name, "logo": None})

    # ── TMDB streaming providers ──────────────────────────────────────────────
    if tmdb_key and check_tmdb_key(tmdb_key):
        try:
            profile_q = await db.execute(
                select(UserProfileData).where(UserProfileData.user_id == user_id)
            )
            profile = profile_q.scalar_one_or_none()
            country = (profile.country if profile and profile.country else None) or "US"
            user_streaming_ids = (
                {int(s) for s in (profile.streaming_services or [])} if profile else set()
            )

            if media_type == MediaType.movie:
                providers_data = await tmdb.get_movie_watch_providers(tmdb_id, api_key=tmdb_key)
            else:
                providers_data = await tmdb.get_show_watch_providers(tmdb_id, api_key=tmdb_key)

            country_data = (providers_data.get("results") or {}).get(country, {})
            for p in country_data.get("flatrate", []):
                pid = p.get("provider_id")
                if user_streaming_ids and pid not in user_streaming_ids:
                    continue
                logo = tmdb.poster_url(p.get("logo_path"), size="w92") if p.get("logo_path") else None
                _add({"type": "streaming", "name": p.get("provider_name"), "logo": logo})
        except Exception:
            pass

    return sources
