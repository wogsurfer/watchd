"""Pushing changes from one connection out to your other connections."""

import asyncio
import logging
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from models.media import Media
from models.show import Show
from models.collection import Collection, CollectionFile
from models.users import UserSettings
from models.connections import MediaServerConnection
from models.ratings import Rating, RatingChanges, RatingKey
from datetime import datetime
from models.base import MediaType, CollectionSource
from core import jellyfin, emby, plex, nuvio
import core.trakt as trakt_client

logger = logging.getLogger("uvicorn.error")

from routers.sync.common import (
    _MAX_IN_PARAMS,
    _get_effective_tmdb_key,
    _latest_watched_at,
    _nuvio_push_locks,
    _resolve_tmdb_season_ids,
    _select_in_chunks,
)
from routers.sync.nuvio_push import (
    _build_nuvio_library_items,
    _build_nuvio_watched_items,
    _ensure_nuvio_imdb_ids,
    _nuvio_library_content_id,
    _nuvio_profile_id,
    _push_nuvio_library_delta,
)

async def _fan_out_changes_to_other_connections(
    db: AsyncSession,
    user_id: int,
    exclude_connection_id: int | None,
    new_watched_ids: set[int],
    new_ratings: RatingChanges,
    settings: "UserSettings | None" = None,
    exclude_cloud_source: CollectionSource | None = None,
    removed_ratings: set[RatingKey] | None = None,
    new_collected_ids: set[int] | None = None,
    removed_collected_ids: set[int] | None = None,
) -> None:
    """Push an inbound sync delta to every enabled media server and cloud target.

    ``exclude_connection_id`` prevents media-server echo. ``exclude_cloud_source``
    prevents a cloud pull from writing the same delta back to its source.
    """
    removed_ratings = removed_ratings or set()
    new_collected_ids = new_collected_ids or set()
    removed_collected_ids = removed_collected_ids or set()
    if not new_watched_ids and not new_ratings and not removed_ratings and not new_collected_ids and not removed_collected_ids:
        return

    all_changed_ids = (
        set(new_watched_ids)
        | {media_id for media_id, _ in new_ratings}
        | {media_id for media_id, _ in removed_ratings}
        | new_collected_ids
        | removed_collected_ids
    )
    media_items = await _select_in_chunks(
        db,
        lambda chunk: select(Media).where(Media.id.in_(chunk)),
        list(all_changed_ids),
    )
    media_by_id: dict[int, Media] = {media.id: media for media in media_items}

    # Load parent shows for episode media — needed by both Trakt and MDBList fan-out
    # to identify episodes (which have no meaningful standalone tmdb id on either API).
    show_ids = {m.show_id for m in media_items if m.show_id}
    shows_by_id: dict[int, "Show"] = {}
    if show_ids:
        shows_list = await _select_in_chunks(
            db,
            lambda chunk: select(Show).where(Show.id.in_(chunk)),
            list(show_ids),
        )
        shows_by_id = {s.id: s for s in shows_list}

    # ── Media server fan-out ─────────────────────────────────────────────────
    conns_filter = [MediaServerConnection.user_id == user_id]
    if exclude_connection_id is not None:
        conns_filter.append(MediaServerConnection.id != exclude_connection_id)
    other_conns_result = await db.execute(
        select(MediaServerConnection).where(*conns_filter)
    )
    other_conns = other_conns_result.scalars().all()
    push_candidates = [
        conn
        for conn in other_conns
        if getattr(conn, "push_collection", False) or conn.push_watched or conn.push_ratings
    ]

    push_tasks = []
    server_rating_changes = {key: 0.0 for key in removed_ratings}
    server_rating_changes.update(new_ratings)

    if push_candidates:
        # Chunk the IN clause to stay under asyncpg's 32767-parameter limit.
        # A large first-time sync can produce tens of thousands of changed IDs.
        source_ids_map: dict[tuple[CollectionSource, int], list[str]] = {}
        all_changed_list = list(all_changed_ids)
        for i in range(0, len(all_changed_list), _MAX_IN_PARAMS):
            chunk = all_changed_list[i : i + _MAX_IN_PARAMS]
            files_result = await db.execute(
                select(CollectionFile.source_id, CollectionFile.source, Collection.media_id)
                .join(Collection, Collection.id == CollectionFile.collection_id)
                .where(
                    Collection.user_id == user_id,
                    Collection.media_id.in_(chunk),
                    CollectionFile.source_id.isnot(None),
                )
            )
            for source_id, source_type, media_id in files_result.all():
                source_ids_map.setdefault((source_type, media_id), []).append(source_id)

        sem = asyncio.Semaphore(20)

        async def _guarded(coro):
            async with sem:
                return await coro

        nuvio_watched_items: list[dict] | None = None
        has_nuvio_collection_target = any(
            conn.type == "nuvio" and conn.push_collection
            for conn in push_candidates
        )
        nuvio_api_key = (
            await _get_effective_tmdb_key(db, settings)
            if any(
                conn.type == "nuvio" and (conn.push_watched or conn.push_collection)
                for conn in push_candidates
            )
            else None
        )
        collection_changed_ids = new_collected_ids | removed_collected_ids
        collection_shows_by_tmdb: dict[int, Show] = {}
        if has_nuvio_collection_target:
            collection_series_tmdb_ids = {
                media.tmdb_id
                for media_id in collection_changed_ids
                if (media := media_by_id.get(media_id))
                if media.media_type == MediaType.series and media.tmdb_id is not None
            }
            if collection_series_tmdb_ids:
                collection_shows = await _select_in_chunks(
                    db,
                    lambda chunk: select(Show).where(Show.tmdb_id.in_(chunk)),
                    list(collection_series_tmdb_ids),
                )
                collection_shows_by_tmdb = {
                    show.tmdb_id: show
                    for show in collection_shows
                    if show.tmdb_id is not None
                }
            await _ensure_nuvio_imdb_ids(
                [
                    media
                    for media_id in collection_changed_ids
                    if (media := media_by_id.get(media_id))
                ],
                shows_by_id,
                nuvio_api_key,
                collection_shows_by_tmdb,
            )
        nuvio_changed_content_ids = {
            content_id
            for media_id in collection_changed_ids
            if (media := media_by_id.get(media_id))
            if (
                content_id := _nuvio_library_content_id(
                    media,
                    (
                        shows_by_id.get(media.show_id)
                        if media.media_type == MediaType.episode
                        else collection_shows_by_tmdb.get(media.tmdb_id)
                    ),
                )
            )
        }
        nuvio_library_items = (
            await _build_nuvio_library_items(db, user_id, api_key=nuvio_api_key)
            if nuvio_changed_content_ids
            and has_nuvio_collection_target
            else []
        )

        async def _push_to_nuvio(conn: MediaServerConnection, items: list[dict]) -> bool:
            lock = _nuvio_push_locks.setdefault(conn.id, asyncio.Lock())
            async with lock:
                session = await nuvio.push_watched_items(
                    conn.url,
                    conn.token,
                    _nuvio_profile_id(conn),
                    items,
                )
                conn.token = session.refresh_token
            return True

        for conn in push_candidates:
            if conn.type == "nuvio":
                if conn.push_watched:
                    if nuvio_watched_items is None:
                        nuvio_watched_items = await _build_nuvio_watched_items(
                            db,
                            user_id,
                            new_watched_ids,
                            api_key=nuvio_api_key,
                        )
                    if nuvio_watched_items:
                        push_tasks.append(_guarded(_push_to_nuvio(conn, nuvio_watched_items)))
                if conn.push_collection and nuvio_changed_content_ids:
                    push_tasks.append(
                        _guarded(
                            _push_nuvio_library_delta(
                                conn,
                                nuvio_library_items,
                                nuvio_changed_content_ids,
                            )
                        )
                    )
                continue
            conn_source = CollectionSource(conn.type)
            if conn.push_watched:
                for mid in new_watched_ids:
                    for sid in source_ids_map.get((conn_source, mid), []):
                        if conn.type == "plex":
                            push_tasks.append(_guarded(plex.mark_watched(conn.url, conn.token, sid)))
                        elif conn.type == "jellyfin":
                            push_tasks.append(_guarded(jellyfin.mark_watched(conn.url, conn.token, conn.server_user_id, sid)))
                        elif conn.type == "emby":
                            push_tasks.append(_guarded(emby.mark_watched(conn.url, conn.token, conn.server_user_id, sid)))
            if conn.push_ratings:
                for (mid, season_number), rating in server_rating_changes.items():
                    media = media_by_id.get(mid)
                    if season_number is not None:
                        if conn.type == "plex" and media and media.tmdb_id:
                            async def _set_plex_season_rating(
                                target_conn: MediaServerConnection = conn,
                                target_media: Media = media,
                                target_season: int = season_number,
                                target_rating: float = rating,
                            ) -> bool:
                                rating_key = await plex.resolve_season_rating_key(
                                    target_conn.url,
                                    target_conn.token,
                                    target_media.tmdb_id,
                                    target_season,
                                )
                                if not rating_key:
                                    return False
                                return await plex.set_rating(
                                    target_conn.url,
                                    target_conn.token,
                                    rating_key,
                                    target_rating,
                                )

                            push_tasks.append(_guarded(_set_plex_season_rating()))
                        continue
                    for sid in source_ids_map.get((conn_source, mid), []):
                        if conn.type == "plex":
                            push_tasks.append(_guarded(plex.set_rating(conn.url, conn.token, sid, rating)))
                        elif conn.type == "jellyfin":
                            push_tasks.append(_guarded(jellyfin.set_rating(conn.url, conn.token, conn.server_user_id, sid, rating)))
                        elif conn.type == "emby":
                            push_tasks.append(_guarded(emby.set_rating(conn.url, conn.token, conn.server_user_id, sid, rating)))

    season_tmdb_ids: dict[RatingKey, int] = {}
    # ── Trakt fan-out ────────────────────────────────────────────────────────
    push_trakt_watched = settings and exclude_cloud_source != CollectionSource.trakt and settings.trakt_push_watched and settings.trakt_access_token and settings.trakt_client_id
    push_trakt_ratings = settings and exclude_cloud_source != CollectionSource.trakt and settings.trakt_push_ratings and settings.trakt_access_token and settings.trakt_client_id
    push_trakt_collection = settings and exclude_cloud_source != CollectionSource.trakt and settings.trakt_push_collection and settings.trakt_access_token and settings.trakt_client_id

    if (push_trakt_watched or push_trakt_ratings or push_trakt_collection) and all_changed_ids:
        trakt_history_movies: list[tuple[int, datetime | None]] = []
        trakt_history_episodes: list[tuple[int, int, int, datetime | None]] = []
        if push_trakt_watched:
            trakt_watched_at_by_media = await _latest_watched_at(db, user_id, list(new_watched_ids))
            for mid in new_watched_ids:
                media = media_by_id.get(mid)
                if not media or not media.tmdb_id:
                    continue
                watched_at = trakt_watched_at_by_media.get(mid)
                if media.media_type == MediaType.movie:
                    trakt_history_movies.append((media.tmdb_id, watched_at))
                elif media.media_type == MediaType.episode and media.show_id and media.season_number is not None and media.episode_number is not None:
                    show = shows_by_id.get(media.show_id)
                    if show and show.tmdb_id:
                        trakt_history_episodes.append((show.tmdb_id, media.season_number, media.episode_number, watched_at))

        if trakt_history_movies or trakt_history_episodes:
            push_tasks.append(trakt_client.add_to_history_batch(
                settings.trakt_client_id, settings.trakt_access_token,
                trakt_history_movies, trakt_history_episodes,
            ))

        if push_trakt_collection:
            trakt_collection_add_movies: list[int] = []
            trakt_collection_add_episodes: list[tuple[int, int, int]] = []
            for mid in new_collected_ids:
                media = media_by_id.get(mid)
                if not media or not media.tmdb_id:
                    continue
                if media.media_type == MediaType.movie:
                    trakt_collection_add_movies.append(media.tmdb_id)
                elif media.media_type == MediaType.episode and media.show_id and media.season_number is not None and media.episode_number is not None:
                    show = shows_by_id.get(media.show_id)
                    if show and show.tmdb_id:
                        trakt_collection_add_episodes.append((show.tmdb_id, media.season_number, media.episode_number))

            if trakt_collection_add_movies or trakt_collection_add_episodes:
                push_tasks.append(trakt_client.add_to_collection_batch(
                    settings.trakt_client_id, settings.trakt_access_token,
                    trakt_collection_add_movies, trakt_collection_add_episodes,
                ))

            trakt_collection_remove_movies: list[int] = []
            trakt_collection_remove_episodes: list[tuple[int, int, int]] = []
            for mid in removed_collected_ids:
                media = media_by_id.get(mid)
                if not media or not media.tmdb_id:
                    continue
                if media.media_type == MediaType.movie:
                    trakt_collection_remove_movies.append(media.tmdb_id)
                elif media.media_type == MediaType.episode and media.show_id and media.season_number is not None and media.episode_number is not None:
                    show = shows_by_id.get(media.show_id)
                    if show and show.tmdb_id:
                        trakt_collection_remove_episodes.append((show.tmdb_id, media.season_number, media.episode_number))

            if trakt_collection_remove_movies or trakt_collection_remove_episodes:
                push_tasks.append(trakt_client.remove_from_collection_batch(
                    settings.trakt_client_id, settings.trakt_access_token,
                    trakt_collection_remove_movies, trakt_collection_remove_episodes,
                ))

        trakt_movie_ratings: list[tuple[int, float]] = []
        trakt_show_ratings: list[tuple[int, float]] = []
        trakt_season_ratings: list[tuple[int, float]] = []
        if push_trakt_ratings:
            all_rating_keys = set(new_ratings) | removed_ratings
            season_tmdb_ids = await _resolve_tmdb_season_ids(
                media_by_id,
                all_rating_keys,
                await _get_effective_tmdb_key(db, settings),
            )
            for key, rating in new_ratings.items():
                mid, season_number = key
                media = media_by_id.get(mid)
                if not media or not media.tmdb_id:
                    continue
                if season_number is not None:
                    if season_tmdb_id := season_tmdb_ids.get(key):
                        trakt_season_ratings.append((season_tmdb_id, rating))
                elif media.media_type == MediaType.movie:
                    trakt_movie_ratings.append((media.tmdb_id, rating))
                elif media.media_type == MediaType.series:
                    trakt_show_ratings.append((media.tmdb_id, rating))

        if trakt_movie_ratings or trakt_show_ratings or trakt_season_ratings:
            push_tasks.append(
                trakt_client.set_ratings_batch(
                    settings.trakt_client_id,
                    settings.trakt_access_token,
                    trakt_movie_ratings,
                    trakt_show_ratings,
                    trakt_season_ratings,
                )
            )

        if push_trakt_ratings:
            removed_trakt_movies: list[int] = []
            removed_trakt_shows: list[int] = []
            removed_trakt_seasons: list[int] = []
            for key in removed_ratings:
                media_id, season_number = key
                media = media_by_id.get(media_id)
                if not media or not media.tmdb_id:
                    continue
                if season_number is not None:
                    if season_tmdb_id := season_tmdb_ids.get(key):
                        removed_trakt_seasons.append(season_tmdb_id)
                elif media.media_type == MediaType.movie:
                    removed_trakt_movies.append(media.tmdb_id)
                elif media.media_type == MediaType.series:
                    removed_trakt_shows.append(media.tmdb_id)
            if removed_trakt_movies or removed_trakt_shows or removed_trakt_seasons:
                push_tasks.append(
                    trakt_client.remove_ratings_batch(
                        settings.trakt_client_id,
                        settings.trakt_access_token,
                        removed_trakt_movies,
                        removed_trakt_shows,
                        removed_trakt_seasons,
                    )
                )

    # ── MDBList fan-out ──────────────────────────────────────────────────────
    push_mdblist_watched = settings and exclude_cloud_source != CollectionSource.mdblist and settings.mdblist_push_watched and settings.mdblist_api_key
    push_mdblist_ratings = settings and exclude_cloud_source != CollectionSource.mdblist and settings.mdblist_push_ratings and settings.mdblist_api_key
    push_mdblist_collection = settings and exclude_cloud_source != CollectionSource.mdblist and settings.mdblist_push_collection and settings.mdblist_api_key

    if (push_mdblist_watched or push_mdblist_ratings or push_mdblist_collection) and all_changed_ids:
        from core import mdblist as mdblist_client
        from routers.mdblist import _empty_payload, _merge_show_entries, _payload_item, _rating_removal_item

        mdblist_media_by_id = media_by_id

        if push_mdblist_watched:
            watched_at_by_media = await _latest_watched_at(db, user_id, list(new_watched_ids))

            watched_payload = _empty_payload()
            for media_id in new_watched_ids:
                media = mdblist_media_by_id.get(media_id)
                item = (
                    _payload_item(
                        media,
                        show=shows_by_id.get(media.show_id),
                        watched_at=watched_at_by_media.get(media_id, datetime.utcnow()),
                    )
                    if media
                    else None
                )
                if item:
                    watched_payload[item[0]].append(item[1])
            watched_payload["shows"] = _merge_show_entries(watched_payload["shows"])
            push_tasks.append(mdblist_client.push_watched(settings.mdblist_api_key, watched_payload))

        if push_mdblist_collection and new_collected_ids:
            collected_at_result = await db.execute(
                select(Collection.media_id, Collection.added_at).where(
                    Collection.user_id == user_id,
                    Collection.media_id.in_(list(new_collected_ids)),
                )
            )
            collected_at_by_media = {media_id: added_at for media_id, added_at in collected_at_result.all()}

            collection_add_payload = _empty_payload()
            for media_id in new_collected_ids:
                media = mdblist_media_by_id.get(media_id)
                item = (
                    _payload_item(
                        media,
                        show=shows_by_id.get(media.show_id),
                        collected_at=collected_at_by_media.get(media_id, datetime.utcnow()),
                    )
                    if media
                    else None
                )
                if item:
                    collection_add_payload[item[0]].append(item[1])
            collection_add_payload["shows"] = _merge_show_entries(collection_add_payload["shows"])
            push_tasks.append(mdblist_client.push_collection(settings.mdblist_api_key, collection_add_payload))

        if push_mdblist_collection and removed_collected_ids:
            collection_remove_payload = _empty_payload()
            for media_id in removed_collected_ids:
                media = mdblist_media_by_id.get(media_id)
                item = _payload_item(media, show=shows_by_id.get(media.show_id)) if media else None
                if item:
                    collection_remove_payload[item[0]].append(item[1])
            collection_remove_payload["shows"] = _merge_show_entries(collection_remove_payload["shows"])
            push_tasks.append(mdblist_client.remove_collection(settings.mdblist_api_key, collection_remove_payload))

        if push_mdblist_ratings and new_ratings:
            rated_media_ids = list({media_id for media_id, _ in new_ratings})
            rated_at_by_key: dict[RatingKey, datetime] = {}
            for i in range(0, len(rated_media_ids), _MAX_IN_PARAMS):
                chunk = rated_media_ids[i : i + _MAX_IN_PARAMS]
                rated_at_result = await db.execute(
                    select(Rating.media_id, Rating.season_number, Rating.rated_at).where(
                        Rating.user_id == user_id,
                        Rating.media_id.in_(chunk),
                        Rating.episode_order.is_(None),
                    )
                )
                rated_at_by_key.update(
                    {
                        (media_id, season_number): rated_at
                        for media_id, season_number, rated_at in rated_at_result.all()
                    }
                )
            ratings_payload = _empty_payload()
            for key, rating in new_ratings.items():
                media_id, season_number = key
                media = mdblist_media_by_id.get(media_id)
                item = (
                    _payload_item(
                        media,
                        show=shows_by_id.get(media.show_id),
                        rating=rating,
                        rated_at=rated_at_by_key.get(key),
                        season_number=season_number,
                    )
                    if media
                    else None
                )
                if item:
                    ratings_payload[item[0]].append(item[1])
            ratings_payload["shows"] = _merge_show_entries(ratings_payload["shows"])
            push_tasks.append(mdblist_client.push_ratings(settings.mdblist_api_key, ratings_payload))

        if push_mdblist_ratings and removed_ratings:
            removed_payload = _empty_payload()
            for media_id, season_number in removed_ratings:
                media = mdblist_media_by_id.get(media_id)
                item = (
                    _rating_removal_item(media, season_number, show=shows_by_id.get(media.show_id))
                    if media
                    else None
                )
                if item:
                    removed_payload[item[0]].append(item[1])
            removed_payload["shows"] = _merge_show_entries(removed_payload["shows"])
            push_tasks.append(
                mdblist_client.remove_ratings(
                    settings.mdblist_api_key,
                    removed_payload,
                )
            )

    # ── Simkl fan-out ────────────────────────────────────────────────────────
    push_simkl_watched = (
        settings
        and exclude_cloud_source != CollectionSource.simkl
        and settings.simkl_push_watched
        and settings.simkl_access_token
        and settings.simkl_client_id
    )
    push_simkl_ratings = (
        settings
        and exclude_cloud_source != CollectionSource.simkl
        and settings.simkl_push_ratings
        and settings.simkl_access_token
        and settings.simkl_client_id
    )
    if push_simkl_watched or push_simkl_ratings:
        from core import simkl as simkl_client

        if push_simkl_watched and new_watched_ids:
            simkl_watched_at_by_media = await _latest_watched_at(db, user_id, list(new_watched_ids))
            for mid in new_watched_ids:
                media = media_by_id.get(mid)
                if not media or not media.tmdb_id:
                    continue
                # Simkl has no unknown-date representation, and watched_at=None means
                # "stamp as now" on its side — skip rather than fabricate a date.
                watched_at = simkl_watched_at_by_media.get(mid)
                if watched_at is None:
                    continue
                if media.media_type == MediaType.movie:
                    push_tasks.append(
                        simkl_client.add_movie_to_history(
                            settings.simkl_client_id, settings.simkl_access_token, media.tmdb_id, watched_at,
                        )
                    )
                elif media.media_type == MediaType.episode and media.show_id and media.season_number is not None and media.episode_number is not None:
                    show = shows_by_id.get(media.show_id)
                    if show and show.tmdb_id:
                        push_tasks.append(
                            simkl_client.add_episode_to_history(
                                settings.simkl_client_id, settings.simkl_access_token,
                                show.tmdb_id, media.season_number, media.episode_number, watched_at,
                            )
                        )

        for key, rating in new_ratings.items():
            media_id, season_number = key
            if season_number is not None:
                continue
            media = media_by_id.get(media_id)
            if not media or not media.tmdb_id:
                continue
            if media.media_type == MediaType.movie:
                push_tasks.append(
                    simkl_client.set_movie_rating(
                        settings.simkl_client_id,
                        settings.simkl_access_token,
                        media.tmdb_id,
                        rating,
                    )
                )
            elif media.media_type == MediaType.series:
                push_tasks.append(
                    simkl_client.set_show_rating(
                        settings.simkl_client_id,
                        settings.simkl_access_token,
                        media.tmdb_id,
                        rating,
                    )
                )
        for media_id, season_number in removed_ratings:
            if season_number is not None:
                continue
            media = media_by_id.get(media_id)
            if not media or not media.tmdb_id:
                continue
            if media.media_type == MediaType.movie:
                push_tasks.append(
                    simkl_client.remove_movie_rating(
                        settings.simkl_client_id,
                        settings.simkl_access_token,
                        media.tmdb_id,
                    )
                )
            elif media.media_type == MediaType.series:
                push_tasks.append(
                    simkl_client.remove_show_rating(
                        settings.simkl_client_id,
                        settings.simkl_access_token,
                        media.tmdb_id,
                    )
                )

    if push_tasks:
        target_count = len(push_candidates)
        target_count += 1 if (push_trakt_watched or push_trakt_ratings) else 0
        target_count += 1 if (push_mdblist_watched or push_mdblist_ratings) else 0
        target_count += 1 if (push_simkl_watched or push_simkl_ratings) else 0
        print(f"  Fanning out {len(push_tasks)} changes to {target_count} other connection(s)...")
        results = await asyncio.gather(*push_tasks, return_exceptions=True)
        failed = sum(1 for r in results if isinstance(r, Exception))
        if failed:
            print(f"  {failed}/{len(push_tasks)} fan-out push tasks failed (non-fatal)")
        if any(conn.type == "nuvio" for conn in push_candidates):
            await db.commit()
