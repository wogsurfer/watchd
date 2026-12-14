"""Plex library sync and language backfill."""

import asyncio
import logging
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy import select, update, func, cast
from sqlalchemy.dialects.postgresql import JSONB

from db import engine
from models.media import Media
from models.collection import Collection, CollectionFile
from models.users import UserSettings
from models.connections import MediaServerConnection
from models.sync import SyncJob, SyncStatus
from models.ratings import Rating, RatingChanges
from models.library_selections import PlexLibrarySelection
from datetime import datetime
from models.base import MediaType, CollectionSource
from core import plex, tmdb
from core.image_cache import pre_cache_all_collected_bg

logger = logging.getLogger("uvicorn.error")

from routers.sync.common import (
    SyncCancelled,
    TMDB_CONCURRENCY,
    _get_effective_tmdb_key,
    _get_or_create_series_rating_media,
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

_BACKFILL_CHUNK = 50  # HTTP calls per chunk; commit + progress update after each

async def _backfill_plex_languages(user_id: int, connection_id: int, p_url: str, p_token: str, job_id: int | None = None) -> int:
    """Fetch full item detail from Plex for CollectionFiles that have no language data yet.

    Runs in its own DB session so the main sync connection is released before this
    long-running phase starts. Processes in chunks to avoid holding a transaction open
    across thousands of outbound HTTP calls.
    """
    async_session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with async_session() as db:
        result = await db.execute(
            select(CollectionFile)
            .join(Collection, Collection.id == CollectionFile.collection_id)
            .where(
                Collection.user_id == user_id,
                CollectionFile.source == CollectionSource.plex,
                CollectionFile.connection_id == connection_id,
                CollectionFile.source_id.isnot(None),
                (CollectionFile.audio_languages == None) | (CollectionFile.audio_languages.cast(JSONB) == cast([], JSONB)),
            )
        )
        files = result.scalars().all()
        if not files:
            return 0

        total = len(files)
        print(f"  Backfilling language data for {total} Plex file(s)...")

        if job_id is not None:
            await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(processed_items=0, total_items=total))
            await db.commit()

        sem = asyncio.Semaphore(10)

        async def _fetch_quality(cf: CollectionFile) -> tuple[int, dict]:
            async with sem:
                item = await plex.get_item(p_url, p_token, cf.source_id)
                if not item:
                    return cf.id, {}
                return cf.id, plex.extract_quality(item.get("Media", []))

        done = 0
        for chunk_start in range(0, total, _BACKFILL_CHUNK):
            chunk = files[chunk_start:chunk_start + _BACKFILL_CHUNK]
            cf_map = {cf.id: cf for cf in chunk}

            results = await asyncio.gather(*[_fetch_quality(cf) for cf in chunk], return_exceptions=True)

            for res in results:
                if isinstance(res, Exception):
                    continue
                cf_id, quality = res
                cf = cf_map.get(cf_id)
                if cf and quality:
                    if quality.get("audio_languages"):
                        cf.audio_languages = quality["audio_languages"]
                    if quality.get("subtitle_languages"):
                        cf.subtitle_languages = quality["subtitle_languages"]

            done += len(chunk)
            await db.commit()

            if job_id is not None:
                await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(processed_items=done))
                await db.commit()

        return total


async def run_plex_sync(user_id: int, job_id: int, movie_limit: int, show_limit: int, connection_id: int | None = None):
    async with _sync_semaphore:
        await _run_plex_sync(user_id, job_id, movie_limit, show_limit, connection_id)


async def _run_plex_sync(user_id: int, job_id: int, movie_limit: int, show_limit: int, connection_id: int | None = None):
    print(f"Starting Plex sync for user {user_id}, job {job_id}")
    async_session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with async_session() as db:
        try:
            await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(status=SyncStatus.running, processed_items=0, total_items=0))
            await db.commit()

            if connection_id is not None:
                conn_result = await db.execute(
                    select(MediaServerConnection).where(
                        MediaServerConnection.id == connection_id,
                        MediaServerConnection.user_id == user_id,
                        MediaServerConnection.type == "plex",
                    )
                )
            else:
                conn_result = await db.execute(
                    select(MediaServerConnection).where(
                        MediaServerConnection.user_id == user_id,
                        MediaServerConnection.type == "plex",
                    ).order_by(MediaServerConnection.id.asc()).limit(1)
                )
            conn = conn_result.scalar_one_or_none()

            settings_result = await db.execute(select(UserSettings).where(UserSettings.user_id == user_id))
            settings = settings_result.scalar_one_or_none()
            tmdb_api_key = await _get_effective_tmdb_key(db, settings)

            if not conn or not conn.url or not conn.token:
                err = "Missing Plex connection (URL or Token)"
                await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(status=SyncStatus.failed, error_message=err))
                await db.commit()
                return

            p_url = conn.url
            p_token = conn.token

            print(f"  Fetching Plex libraries...")
            libraries = await plex.get_libraries(p_url, p_token)

            sel_result = await db.execute(
                select(PlexLibrarySelection).where(PlexLibrarySelection.connection_id == conn.id)
            )
            selected_keys = {row.library_key for row in sel_result.scalars().all()}
            if selected_keys:
                libraries = [lib for lib in libraries if lib.get("key") in selected_keys]

            print(f"  Found {len(libraries)} libraries to sync")
            stats = {"movies": 0, "episodes": 0, "ratings": 0, "skipped": 0, "errors": 0}
            all_warnings: list[dict] = []
            total_discovered = 0
            _new_watched: set[int] = set()
            _new_ratings: RatingChanges = {}
            _new_collected: set[int] = set()
            ratings_result = await db.execute(
                select(Rating).where(
                    Rating.user_id == user_id,
                    Rating.episode_order.is_(None),
                )
            )
            existing_ratings = {
                (rating.media_id, rating.season_number): rating
                for rating in ratings_result.scalars().all()
            }

            for lib in libraries:
                lib_type = lib.get("type")
                lib_key = lib.get("key")
                lib_title = lib.get("title")
                print(f"  Processing library: {lib_title} ({lib_type})")

                if lib_type == "movie":
                    items = await plex.get_movies(p_url, p_token, lib_key)
                    if movie_limit:
                        items = items[:movie_limit]

                    movies_without_tmdb = [
                        m for m in items
                        if not plex.extract_tmdb_id(m.get("Guid", []))
                        and (plex.extract_imdb_id(m.get("Guid", [])) or m.get("title"))
                    ]
                    if movies_without_tmdb:
                        print(f"    Resolving {len(movies_without_tmdb)} movies via IMDb/title fallback...")
                        semaphore = asyncio.Semaphore(TMDB_CONCURRENCY)

                        async def resolve_movie_tmdb_id(m: dict) -> None:
                            async with semaphore:
                                guids = m.get("Guid", [])
                                imdb_id = plex.extract_imdb_id(guids)
                                try:
                                    if imdb_id:
                                        res = await tmdb.find_by_external_id(imdb_id, "imdb_id", api_key=tmdb_api_key)
                                        if res.get("movie_results"):
                                            tid = res["movie_results"][0]["id"]
                                            m.setdefault("Guid", []).append({"id": f"tmdb://{tid}"})
                                            return
                                    title = m.get("title")
                                    year = m.get("year")
                                    if title:
                                        res = await tmdb.search_movies(title, year=year, api_key=tmdb_api_key)
                                        if res.get("results"):
                                            best = res["results"][0]
                                            for r in res["results"]:
                                                if r.get("title", "").lower() == title.lower():
                                                    best = r
                                                    break
                                            tid = best["id"]
                                            m.setdefault("Guid", []).append({"id": f"tmdb://{tid}"})
                                except Exception as e:
                                    print(f"    Could not resolve movie '{m.get('title')}': {e}")

                        await asyncio.gather(*[resolve_movie_tmdb_id(m) for m in movies_without_tmdb])

                    total_discovered += len(items)
                    await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(total_items=total_discovered))
                    await db.commit()

                    w = await sync_items(items, MediaType.movie, CollectionSource.plex, db, stats, user_id, job_id, api_key=tmdb_api_key,
                        sync_collection=conn.sync_collection, sync_watched=conn.sync_watched, sync_ratings=conn.sync_ratings,
                        new_watched_ids=_new_watched, new_ratings=_new_ratings, new_collected_ids=_new_collected, connection_id=conn.id)
                    all_warnings.extend(w)

                elif lib_type == "show":
                    shows = await plex.get_shows(p_url, p_token, lib_key)
                    if show_limit:
                        shows = shows[:show_limit]

                    series_tmdb_map = {
                        s.get("ratingKey"): plex.extract_tmdb_id(plex.get_guids(s))
                        for s in shows if plex.extract_tmdb_id(plex.get_guids(s))
                    }

                    shows_without_tmdb = [
                        s for s in shows
                        if s.get("ratingKey") not in series_tmdb_map
                        and (plex.extract_tvdb_id(plex.get_guids(s)) or plex.extract_imdb_id(plex.get_guids(s)))
                    ]

                    if shows_without_tmdb:
                        print(f"    Resolving {len(shows_without_tmdb)} shows via TVDB/IMDb fallback...")
                        semaphore = asyncio.Semaphore(TMDB_CONCURRENCY)

                        async def resolve_show_tmdb_id(s: dict) -> None:
                            async with semaphore:
                                guids = plex.get_guids(s)
                                tvdb_id = plex.extract_tvdb_id(guids)
                                imdb_id = plex.extract_imdb_id(guids)
                                try:
                                    if tvdb_id:
                                        res = await tmdb.find_by_external_id(tvdb_id, "tvdb_id", api_key=tmdb_api_key)
                                        if res.get("tv_results"):
                                            series_tmdb_map[s["ratingKey"]] = res["tv_results"][0]["id"]
                                            return
                                    if imdb_id:
                                        res = await tmdb.find_by_external_id(imdb_id, "imdb_id", api_key=tmdb_api_key)
                                        if res.get("tv_results"):
                                            series_tmdb_map[s["ratingKey"]] = res["tv_results"][0]["id"]
                                            return
                                    title = s.get("title") or s.get("titleSort")
                                    if title:
                                        res = await tmdb.search_shows(title, api_key=tmdb_api_key)
                                        if res.get("results"):
                                            series_tmdb_map[s["ratingKey"]] = res["results"][0]["id"]
                                except Exception as e:
                                    print(f"    Could not resolve show '{s.get('title')}': {e}")

                        await asyncio.gather(*[resolve_show_tmdb_id(s) for s in shows_without_tmdb])

                    total_discovered += len(series_tmdb_map)
                    await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(total_items=total_discovered))
                    await db.commit()

                    print(f"    Mapping {len(series_tmdb_map)} shows to TMDB...")
                    show_map, show_id_to_tmdb = await sync_shows_batch(
                        series_tmdb_map, db, api_key=tmdb_api_key
                    )
                    print(f"    Mapped {len(show_map)}/{len(series_tmdb_map)} shows.")

                    if conn.sync_ratings:
                        seasons = await plex.get_seasons(p_url, p_token, lib_key)
                        show_titles = {
                            str(show.get("ratingKey")): str(show.get("title") or "")
                            for show in shows
                        }
                        rated_seasons = [
                            season
                            for season in seasons
                            if season.get("userRating") is not None
                        ]
                        total_discovered += len(rated_seasons)
                        for season in rated_seasons:
                            parent_key = str(season.get("parentRatingKey") or "")
                            show_id = show_map.get(parent_key)
                            show_tmdb_id = show_id_to_tmdb.get(show_id) if show_id else None
                            season_number = season.get("index")
                            if show_tmdb_id is None or season_number is None:
                                stats["skipped"] += 1
                                continue
                            try:
                                async with db.begin_nested():
                                    media = await _get_or_create_series_rating_media(
                                        db,
                                        show_tmdb_id,
                                        show_titles.get(parent_key, ""),
                                        tmdb_api_key,
                                    )
                                    key = (media.id, int(season_number))
                                    rating_value = float(season["userRating"])
                                    current = existing_ratings.get(key)
                                    if current and current.rating == rating_value:
                                        stats["skipped"] += 1
                                        continue
                                    if current:
                                        current.rating = rating_value
                                        current.rated_at = datetime.utcnow()
                                    else:
                                        current = Rating(
                                            user_id=user_id,
                                            media_id=media.id,
                                            season_number=int(season_number),
                                            rating=rating_value,
                                        )
                                        db.add(current)
                                        existing_ratings[key] = current
                                    _new_ratings[key] = rating_value
                                    stats["ratings"] += 1
                            except Exception as exc:
                                logger.warning(
                                    "Error importing Plex season rating show=%s season=%s: %s",
                                    show_tmdb_id,
                                    season_number,
                                    exc,
                                )
                                stats["errors"] += 1

                    unmatched_shows = [s for s in shows if str(s.get("ratingKey")) not in show_map]
                    for s in unmatched_shows:
                        all_warnings.append({
                            "title": s.get("title"),
                            "media_type": "series",
                            "source_id": str(s.get("ratingKey")),
                            "plex_guids": [g.get("id", "") for g in plex.get_guids(s) if isinstance(g, dict)],
                            "reason": "Unmatched on source — no TMDB ID available for the series",
                        })

                    print(f"    Fetching episodes for {lib_title}...")
                    items = await plex.get_episodes(p_url, p_token, lib_key)
                    filtered_episodes = [i for i in items if str(i.get("grandparentRatingKey")) in show_map]
                    unmatched_ratingkeys = {str(s.get("ratingKey")) for s in shows if str(s.get("ratingKey")) not in show_map}
                    unmatched_series_episodes = [i for i in items if str(i.get("grandparentRatingKey")) in unmatched_ratingkeys]

                    total_discovered = total_discovered - len(series_tmdb_map) + len(filtered_episodes) + len(unmatched_series_episodes)
                    await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(total_items=total_discovered))
                    await db.commit()

                    w = await sync_items(
                        filtered_episodes, MediaType.episode, CollectionSource.plex,
                        db, stats, user_id, job_id, show_map,
                        api_key=tmdb_api_key, show_id_to_tmdb=show_id_to_tmdb,
                        sync_collection=conn.sync_collection, sync_watched=conn.sync_watched, sync_ratings=conn.sync_ratings,
                        new_watched_ids=_new_watched, new_ratings=_new_ratings, new_collected_ids=_new_collected, connection_id=conn.id,
                    )
                    all_warnings.extend(w)

                    if unmatched_series_episodes:
                        w = await sync_items(
                            unmatched_series_episodes, MediaType.episode, CollectionSource.plex,
                            db, stats, user_id, job_id, {},
                            api_key=tmdb_api_key, show_id_to_tmdb={},
                            sync_collection=conn.sync_collection, sync_watched=conn.sync_watched, sync_ratings=conn.sync_ratings,
                            new_watched_ids=_new_watched, new_ratings=_new_ratings, new_collected_ids=_new_collected, connection_id=conn.id,
                        )
                        all_warnings.extend(w)

            # ── Plex watchlist → Scrob list ──────────────────────────────────
            if conn.plex_sync_watchlist:
                from models.lists import List as ListModel, ListItem
                PLEX_WATCHLIST_SLUG = "__plex_watchlist__"
                print(f"  Fetching Plex watchlist...")
                try:
                    wl_items = await plex.get_watchlist(p_token)
                    print(f"  {len(wl_items)} items in Plex watchlist")

                    wl_result = await db.execute(
                        select(ListModel).where(
                            ListModel.user_id == user_id,
                            ListModel.trakt_slug == PLEX_WATCHLIST_SLUG,
                        )
                    )
                    watchlist = wl_result.scalar_one_or_none()
                    if not watchlist:
                        watchlist = ListModel(user_id=user_id, name="Plex - Watchlist", trakt_slug=PLEX_WATCHLIST_SLUG)
                        db.add(watchlist)
                        await db.flush()

                    existing_result = await db.execute(
                        select(ListItem.media_id).where(ListItem.list_id == watchlist.id)
                    )
                    wl_existing_ids: set[int] = {row[0] for row in existing_result}

                    # Build set of TMDB IDs currently on Plex watchlist
                    plex_tmdb_ids: set[int] = set()
                    for item in wl_items:
                        for guid in item.get("Guid", []):
                            gid = guid.get("id", "")
                            if gid.startswith("tmdb://"):
                                try:
                                    plex_tmdb_ids.add(int(gid[7:]))
                                except ValueError:
                                    pass

                    # Remove items no longer on Plex watchlist
                    if wl_existing_ids:
                        stale_result = await db.execute(
                            select(Media).where(
                                Media.id.in_(wl_existing_ids),
                                Media.tmdb_id.notin_(plex_tmdb_ids) if plex_tmdb_ids else Media.tmdb_id.isnot(None),
                            )
                        )
                        for stale in stale_result.scalars():
                            await db.execute(
                                ListItem.__table__.delete().where(
                                    ListItem.list_id == watchlist.id,
                                    ListItem.media_id == stale.id,
                                )
                            )
                            wl_existing_ids.discard(stale.id)

                    # Add new items
                    for item in wl_items:
                        item_type = item.get("type")  # "movie" or "show"
                        tmdb_id_item: int | None = None
                        for guid in item.get("Guid", []):
                            gid = guid.get("id", "")
                            if gid.startswith("tmdb://"):
                                try:
                                    tmdb_id_item = int(gid[7:])
                                except ValueError:
                                    pass
                        if not tmdb_id_item:
                            continue
                        try:
                            if item_type == "movie":
                                media_result = await db.execute(
                                    select(Media).where(Media.tmdb_id == tmdb_id_item, Media.media_type == MediaType.movie)
                                )
                                media = media_result.scalar_one_or_none()
                                if not media:
                                    d = await tmdb.get_movie(tmdb_id_item, api_key=tmdb_api_key)
                                    media = Media(
                                        tmdb_id=tmdb_id_item,
                                        media_type=MediaType.movie,
                                        title=d.get("title") or item.get("title", ""),
                                        poster_path=tmdb.poster_url(d.get("poster_path")),
                                        backdrop_path=tmdb.poster_url(d.get("backdrop_path"), size="w1280"),
                                        release_date=d.get("release_date"),
                                        tmdb_rating=d.get("vote_average"),
                                        overview=d.get("overview"),
                                        adult=d.get("adult", False),
                                    )
                                    db.add(media)
                                    await db.flush()
                            elif item_type == "show":
                                media_result = await db.execute(
                                    select(Media).where(Media.tmdb_id == tmdb_id_item, Media.media_type == MediaType.series)
                                )
                                media = media_result.scalar_one_or_none()
                                if not media:
                                    d = await tmdb.get_show(tmdb_id_item, api_key=tmdb_api_key)
                                    media = Media(
                                        tmdb_id=tmdb_id_item,
                                        media_type=MediaType.series,
                                        title=d.get("name") or item.get("title", ""),
                                        poster_path=tmdb.poster_url(d.get("poster_path")),
                                        backdrop_path=tmdb.poster_url(d.get("backdrop_path"), size="w1280"),
                                        release_date=d.get("first_air_date"),
                                        tmdb_rating=d.get("vote_average"),
                                        overview=d.get("overview"),
                                        adult=d.get("adult", False),
                                    )
                                    db.add(media)
                                    await db.flush()
                            else:
                                continue

                            if media and media.id not in wl_existing_ids:
                                db.add(ListItem(list_id=watchlist.id, media_id=media.id))
                                wl_existing_ids.add(media.id)
                        except Exception as exc:
                            print(f"  Warning: failed to sync Plex watchlist item tmdb={tmdb_id_item}: {exc}")

                    await db.commit()
                    print(f"  Plex watchlist sync complete.")
                except Exception as exc:
                    print(f"  Warning: Plex watchlist sync failed: {exc}")
                    await db.rollback()

            backfilled = await _backfill_plex_languages(user_id, conn.id, p_url, p_token, job_id)
            if backfilled:
                print(f"Plex sync job {job_id}: backfilled language data for {backfilled} file(s).")
            print(f"Plex sync job {job_id} completed. Stats: {stats}")
            await _fan_out_changes_to_other_connections(db, user_id, conn.id, _new_watched, _new_ratings, settings=settings, new_collected_ids=_new_collected)
            all_warnings = await _stamp_matched_show_warnings(db, user_id, all_warnings)
            await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(status=SyncStatus.completed, stats=stats, warnings=all_warnings or None, updated_at=func.now()))
            await db.commit()
            asyncio.create_task(pre_cache_all_collected_bg())
        except SyncCancelled:
            print(f"Plex sync job {job_id} cancelled")
            await db.rollback()
            await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(status=SyncStatus.cancelled, stats=stats, updated_at=func.now()))
            await db.commit()
        except Exception as e:
            print(f"Plex sync job {job_id} failed: {e}")
            import traceback
            traceback.print_exc()
            await db.rollback()
            await db.execute(update(SyncJob).where(SyncJob.id == job_id).values(status=SyncStatus.failed, error_message=str(e)[:900]))
            await db.commit()
