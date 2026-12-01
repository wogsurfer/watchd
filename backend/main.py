import asyncio
import os
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from contextlib import asynccontextmanager
from sqlalchemy.ext.asyncio import AsyncSession
from db import engine, Base
import models # noqa: F401
from routers import app_update
from routers import (
    awards,
    canon,
    pipeline,
    webhooks,
    media,
    history,
    dashboard,
    calendar,
    ratings,
    sync,
    shows,
    auth,
    lists,
    oidc,
    profile,
    trakt,
    simkl,
    mdblist,
    comments,
    admin,
    compat,
    soundtrack,
    physical,
    watchlist,
)

from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware
from core.limiter import limiter

from sqlalchemy import or_, select, update, delete
from models.sync import SyncJob, SyncStatus
from models.base import CollectionSource
from models.playback_session import PlaybackSession


async def _auto_sync_scheduler():
    from datetime import datetime, timedelta, timezone

    from db import async_sessionmaker
    from models.connections import MediaServerConnection
    from routers.sync import (
        _run_full_push,
        run_emby_sync,
        run_jellyfin_sync,
        run_nuvio_sync,
        run_plex_sync,
    )

    check_interval = 300  # seconds between scheduler ticks
    source_map = {
        "jellyfin": CollectionSource.jellyfin,
        "emby": CollectionSource.emby,
        "plex": CollectionSource.plex,
        "nuvio": CollectionSource.nuvio,
    }
    runner_map = {
        "jellyfin": run_jellyfin_sync,
        "emby": run_emby_sync,
        "plex": run_plex_sync,
        "nuvio": run_nuvio_sync,
    }

    while True:
        await asyncio.sleep(check_interval)
        try:
            async_session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
            async with async_session() as db:
                result = await db.execute(
                    select(MediaServerConnection).where(
                        or_(
                            MediaServerConnection.auto_sync_interval.isnot(None),
                            MediaServerConnection.auto_push_interval.isnot(None),
                        )
                    )
                )
                connections = result.scalars().all()
                now = datetime.now(timezone.utc).replace(tzinfo=None)

                for conn in connections:
                    source = source_map.get(conn.type)
                    pull_runner = runner_map.get(conn.type)
                    if not source or not pull_runner:
                        continue

                    active_q = await db.execute(
                        select(SyncJob)
                        .where(
                            SyncJob.user_id == conn.user_id,
                            SyncJob.source == source,
                            SyncJob.connection_id == conn.id,
                            SyncJob.status.in_([SyncStatus.pending, SyncStatus.running]),
                        )
                        .limit(1)
                    )
                    if active_q.scalar_one_or_none():
                        continue

                    schedules: list[tuple[str, float, object]] = []
                    if conn.auto_sync_interval is not None:
                        schedules.append(("pull", conn.auto_sync_interval, pull_runner))
                    if (
                        conn.auto_push_interval is not None
                        and (
                            conn.push_collection
                            or conn.push_watched
                            or conn.push_playback
                            or conn.push_ratings
                        )
                    ):
                        schedules.append(("push", conn.auto_push_interval, _run_full_push))

                    due: list[tuple[datetime, str, object]] = []
                    for job_type, interval, runner in schedules:
                        last_q = await db.execute(
                            select(SyncJob)
                            .where(
                                SyncJob.user_id == conn.user_id,
                                SyncJob.source == source,
                                SyncJob.connection_id == conn.id,
                                SyncJob.job_type == job_type,
                                SyncJob.status.in_([SyncStatus.completed, SyncStatus.failed]),
                            )
                            .order_by(SyncJob.updated_at.desc())
                            .limit(1)
                        )
                        last_job = last_q.scalar_one_or_none()
                        next_run = (
                            last_job.updated_at + timedelta(hours=interval)
                            if last_job
                            else datetime.min
                        )
                        if next_run <= now:
                            due.append((next_run, job_type, runner))

                    if not due:
                        continue
                    _, job_type, runner = min(due, key=lambda item: item[0])
                    job = SyncJob(
                        user_id=conn.user_id,
                        source=source,
                        status=SyncStatus.pending,
                        connection_id=conn.id,
                        job_type=job_type,
                    )
                    db.add(job)
                    await db.flush()
                    job_id = job.id
                    await db.commit()

                    print(
                        f"Auto-{job_type}: queuing {conn.type} for user {conn.user_id}, "
                        f"connection {conn.id} (job {job_id})"
                    )
                    if job_type == "push":
                        asyncio.create_task(runner(conn.user_id, conn.id, job_id))
                    else:
                        asyncio.create_task(runner(conn.user_id, job_id, 0, 0, conn.id))

        except Exception as e:
            print(f"Auto-sync scheduler error: {e}")
            import traceback
            traceback.print_exc()


async def _manual_session_completer():
    from db import async_sessionmaker
    from routers.history import auto_complete_manual_sessions

    while True:
        await asyncio.sleep(60)
        try:
            async_session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
            async with async_session() as db:
                await auto_complete_manual_sessions(db)
        except Exception as e:
            print(f"Manual session completer error: {e}")


async def _watchlist_poller():
    import logging
    log = logging.getLogger("uvicorn.error")

    try:
        from db import async_sessionmaker
        from models.connections import MediaServerConnection
        from models.users import UserSettings
        from models.global_settings import GlobalSettings
        from routers.media import _effective_radarr, _effective_sonarr, _shared_settings
        from models.users import User
        from core import plex as plex_client
        from core import radarr as radarr_client
        from core import sonarr as sonarr_client
    except Exception as e:
        log.error(f"Watchlist poller: failed to import dependencies: {e}")
        return

    CHECK_INTERVAL = 300
    log.info("Watchlist poller: started")

    while True:
        await asyncio.sleep(CHECK_INTERVAL)
        try:
            async_session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
            async with async_session() as db:
                result = await db.execute(
                    select(MediaServerConnection).where(
                        MediaServerConnection.type == "plex",
                        or_(
                            MediaServerConnection.watchlist_to_radarr.is_(True),
                            MediaServerConnection.watchlist_to_sonarr.is_(True),
                        ),
                    )
                )
                connections = result.scalars().all()

                for conn in connections:
                    try:
                        settings_q = await db.execute(
                            select(UserSettings).where(UserSettings.user_id == conn.user_id)
                        )
                        user_settings = settings_q.scalar_one_or_none()
                        gs_q = await db.execute(select(GlobalSettings).where(GlobalSettings.id == 1))
                        global_settings = _shared_settings(await db.get(User, conn.user_id), gs_q.scalar_one_or_none())

                        radarr_cfg = _effective_radarr(user_settings, global_settings) if conn.watchlist_to_radarr else None
                        sonarr_cfg = _effective_sonarr(user_settings, global_settings) if conn.watchlist_to_sonarr else None

                        if not radarr_cfg and not sonarr_cfg:
                            log.info(f"Watchlist poller: connection {conn.id} — Radarr/Sonarr not configured, skipping")
                            continue

                        synced: set = set(conn.watchlist_synced_ids or [])
                        newly_synced: set = set()

                        async def _send_to_arr(item_type: str, guids, title: str, cache_key: str):
                            """Send one item to Radarr or Sonarr and mark it synced."""
                            tmdb_id = plex_client.extract_tmdb_id(guids)
                            if not tmdb_id:
                                return
                            if cache_key in synced or cache_key in newly_synced:
                                return
                            if item_type == "movie" and radarr_cfg:
                                try:
                                    await radarr_client.add_movie(
                                        url=radarr_cfg.radarr_url,
                                        token=radarr_cfg.radarr_token,
                                        tmdb_id=tmdb_id,
                                        title=title,
                                        root_folder=radarr_cfg.radarr_root_folder,
                                        quality_profile_id=radarr_cfg.radarr_quality_profile,
                                        tags=radarr_cfg.radarr_tags,
                                    )
                                    newly_synced.add(cache_key)
                                    log.info(f"Watchlist: queued movie tmdb:{tmdb_id} in Radarr for user {conn.user_id}")
                                except Exception as e:
                                    log.error(f"Watchlist: Radarr error for tmdb:{tmdb_id}: {e}")
                            elif item_type == "show" and sonarr_cfg:
                                tvdb_id = plex_client.extract_tvdb_id(guids)
                                if not tvdb_id:
                                    return
                                try:
                                    await sonarr_client.add_series(
                                        url=sonarr_cfg.sonarr_url,
                                        token=sonarr_cfg.sonarr_token,
                                        tvdb_id=int(tvdb_id),
                                        root_folder=sonarr_cfg.sonarr_root_folder,
                                        quality_profile_id=sonarr_cfg.sonarr_quality_profile,
                                        tags=sonarr_cfg.sonarr_tags,
                                        season_folder=sonarr_cfg.sonarr_season_folder if sonarr_cfg.sonarr_season_folder is not None else True,
                                    )
                                    newly_synced.add(cache_key)
                                    log.info(f"Watchlist: queued show tvdb:{tvdb_id} in Sonarr for user {conn.user_id}")
                                except Exception as e:
                                    log.error(f"Watchlist: Sonarr error for tvdb:{tvdb_id}: {e}")

                        # Admin's own watchlist via REST (returns GUIDs directly)
                        own_watchlist = await plex_client.get_watchlist(conn.token)
                        for item in own_watchlist:
                            item_type = item.get("type")
                            guids = plex_client.get_guids(item)
                            tmdb_id = plex_client.extract_tmdb_id(guids)
                            if not tmdb_id:
                                continue
                            cache_key = f"{item_type}:{tmdb_id}"
                            await _send_to_arr(item_type, guids, item.get("title", ""), cache_key)

                        # Friends' watchlists via GraphQL (requires per-item enrichment for GUIDs)
                        if conn.watchlist_all_users:
                            all_friends = await plex_client.get_all_friends(conn.token)
                            monitored = set(conn.watchlist_monitored_users or [])
                            friends = [f for f in all_friends if f["watchlist_id"] in monitored] if monitored else []
                            for friend in friends:
                                friend_items = await plex_client.get_friend_watchlist(conn.token, friend["watchlist_id"])
                                for fi in friend_items:
                                    plex_id = fi.get("id")
                                    if not plex_id:
                                        continue
                                    cache_key = f"plex:{plex_id}"
                                    if cache_key in synced or cache_key in newly_synced:
                                        continue
                                    enriched = await plex_client.enrich_plex_item(conn.token, plex_id)
                                    if not enriched:
                                        continue
                                    item_type = fi.get("type", "").lower()
                                    guids = plex_client.get_guids(enriched)
                                    await _send_to_arr(item_type, guids, fi.get("title", ""), cache_key)

                        if newly_synced:
                            conn.watchlist_synced_ids = list(synced | newly_synced)
                            await db.commit()

                    except Exception as e:
                        log.error(f"Watchlist poller: error on connection {conn.id}: {e}", exc_info=True)

        except Exception as e:
            log.error(f"Watchlist poller error: {e}", exc_info=True)


async def _warm_award_index(async_session):
    """Start the TVDB award index loading (or building) in the background, with
    the global TVDB key, or failing that the first user's."""
    import os
    from core import tvdb
    from models.global_settings import GlobalSettings
    from models.users import UserSettings
    try:
        async with async_session() as db:
            gs = (await db.execute(select(GlobalSettings).where(GlobalSettings.id == 1))).scalar_one_or_none()
            key = (gs and gs.tvdb_api_key) or os.getenv("TVDB_API_KEY")
            if not key:
                key = (await db.execute(
                    select(UserSettings.tvdb_api_key).where(UserSettings.tvdb_api_key.is_not(None), UserSettings.tvdb_api_key != "").limit(1)
                )).scalar_one_or_none()
        if key:
            tvdb.warm_award_index(key)
    except Exception as e:
        print(f"Award index warm-up skipped: {e!r}")


async def _physical_ratings_refresher():
    """Keep the IMDb ratings of every disc in the physical collection
    current: a few minutes after start-up, then every six hours, it looks up
    the ratings not checked for a week (and any never checked)."""
    import logging
    from datetime import date, timedelta
    from db import AsyncSessionLocal
    from core.physical import IMDB_REFRESH_DAYS, refresh_imdb_ratings
    from models.physical import PhysicalItem
    from routers.media import get_user_tmdb_key

    log = logging.getLogger("uvicorn.error")
    await asyncio.sleep(120)
    while True:
        try:
            stale = (date.today() - timedelta(days=IMDB_REFRESH_DAYS)).isoformat()
            async with AsyncSessionLocal() as db:
                items = (await db.execute(
                    select(PhysicalItem).where(PhysicalItem.is_set.is_(False), or_(
                        PhysicalItem.specs["imdb_checked"].astext.is_(None),
                        PhysicalItem.specs["imdb_checked"].astext < stale,
                    ))
                )).scalars().all()
                by_user: dict[int, list] = {}
                for item in items:
                    by_user.setdefault(item.user_id, []).append(item)
                for user_id, user_items in by_user.items():
                    api_key = await get_user_tmdb_key(db, user_id)
                    for start in range(0, len(user_items), 50):
                        got = await refresh_imdb_ratings(db, user_items[start:start + 50], api_key)
                        await db.commit()
                        log.info(f"IMDb ratings: {got} of {len(user_items[start:start + 50])} discs updated for user {user_id}")
        except Exception as e:
            log.error(f"IMDb ratings refresh error: {e}", exc_info=True)
        await asyncio.sleep(6 * 3600)


async def _episode_details_refresher():
    """Keep recent and upcoming episodes' titles, synopses and stills current
    (see core.episode_refresh): a few minutes after start-up, then every six hours."""
    import logging
    from db import AsyncSessionLocal
    from core.episode_refresh import refresh_recent_episodes
    from models.users import User
    from routers.media import get_user_tmdb_key

    log = logging.getLogger("uvicorn.error")
    await asyncio.sleep(180)
    while True:
        try:
            async with AsyncSessionLocal() as db:
                user_id = (await db.execute(select(User.id).order_by(User.id).limit(1))).scalar_one_or_none()
                api_key = await get_user_tmdb_key(db, user_id) if user_id else None
                if api_key:
                    count = await refresh_recent_episodes(db, api_key)
                    await db.commit()
                    log.info(f"Episode details: {count} recent episodes refreshed")
        except Exception as e:
            log.error(f"Episode details refresh error: {e}", exc_info=True)
        await asyncio.sleep(6 * 3600)


async def _cast_split_refresher():
    """Keep each show's cast and guest stars current (see core.cast_split):
    the shows you're watching first, then those on your lists, then the rest;
    a few minutes after start-up, then daily (each show only when it's due)."""
    import logging
    from datetime import datetime, timedelta, UTC
    from core import cast_split, tmdb
    from db import AsyncSessionLocal
    from models.base import MediaType
    from models.events import WatchEvent
    from models.lists import ListItem
    from models.media import Media
    from models.show import Show
    from models.users import User
    from routers.media import get_user_tmdb_key

    log = logging.getLogger("uvicorn.error")
    await asyncio.sleep(240)
    while True:
        try:
            async with AsyncSessionLocal() as db:
                user_id = (await db.execute(select(User.id).order_by(User.id).limit(1))).scalar_one_or_none()
                api_key = await get_user_tmdb_key(db, user_id) if user_id else None
                shows = (await db.execute(select(Show))).scalars().all()
                # Watched in the last 90 days, then on a list, then everything else.
                since = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=90)
                watching = set((await db.execute(
                    select(Media.show_id).join(WatchEvent, WatchEvent.media_id == Media.id)
                    .where(WatchEvent.watched_at >= since, Media.show_id.isnot(None)).distinct()
                )).scalars().all())
                listed = set((await db.execute(
                    select(Media.tmdb_id).join(ListItem, ListItem.media_id == Media.id)
                    .where(Media.media_type == MediaType.series)
                )).scalars().all())
                due = [s for s in shows if s.tmdb_id and not cast_split.is_fresh(s.tmdb_data, s.status)]
                due.sort(key=lambda s: (s.id not in watching, s.tmdb_id not in listed))
                done = 0
                for show in due if api_key else []:
                    try:
                        data = await tmdb.get_show(show.tmdb_id, api_key=api_key)
                        split = await cast_split.build(show.tmdb_id, data, api_key)
                    except Exception:
                        continue
                    if split:
                        show.tmdb_data = {**(show.tmdb_data or {}), "cast_split": split}
                        await db.commit()
                        done += 1
                log.info(f"Cast and guest stars: {done} of {len(due)} shows brought up to date")
        except Exception as e:
            log.error(f"Cast refresh error: {e}", exc_info=True)
        await asyncio.sleep(24 * 3600)


async def _emby_poster_refresher():
    """Keep each show's Emby poster on its latest season's (services/emby/season_posters):
    a few minutes after start-up, then daily; only shows with a newer season change."""
    import logging
    from core.config import settings
    from services.emby.season_posters import latest_season_posters

    log = logging.getLogger("uvicorn.error")
    await asyncio.sleep(300)
    while True:
        if settings.emby_server and settings.emby_api_key:
            try:
                counts = await latest_season_posters()
                log.info(f"Emby season posters: {counts}")
            except Exception as e:
                log.error(f"Emby season posters error: {e}", exc_info=True)
        await asyncio.sleep(24 * 3600)


@asynccontextmanager
async def lifespan(app: FastAPI):
    from core.tmdb import start_http_client, close_http_client

    # A quick-preview copy (scripts/dev-api.ps1) shares the live database, so
    # it leaves the running site's syncs, sessions and timers alone.
    if os.environ.get("WATCHD_PREVIEW") == "1":
        await start_http_client()
        yield
        await close_http_client()
        return

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    # Clean up stuck sync jobs and orphaned playback sessions on startup
    from db import async_sessionmaker
    async_session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with async_session() as db:
        await db.execute(
            update(SyncJob)
            .where(SyncJob.status.in_([SyncStatus.pending, SyncStatus.running]))
            .values(status=SyncStatus.failed, error_message="Aborted due to server restart")
        )
        # Media-server sessions can't survive a restart, but a manual "Watch
        # now" session is timed from its start and should keep running.
        await db.execute(delete(PlaybackSession).where(PlaybackSession.source != "manual"))
        await db.commit()

    await start_http_client()
    await _warm_award_index(async_session)
    scheduler_task = asyncio.create_task(_auto_sync_scheduler())
    watchlist_task = asyncio.create_task(_watchlist_poller())
    manual_session_task = asyncio.create_task(_manual_session_completer())
    ratings_task = asyncio.create_task(_physical_ratings_refresher())
    episodes_task = asyncio.create_task(_episode_details_refresher())
    cast_task = asyncio.create_task(_cast_split_refresher())
    emby_posters_task = asyncio.create_task(_emby_poster_refresher())
    from core.alerts import alerts_loop
    alerts_task = asyncio.create_task(alerts_loop(async_session))
    from core.show_list_moves import show_list_moves_loop
    show_lists_task = asyncio.create_task(show_list_moves_loop(async_session))
    from routers.profile import credits_refresh_loop
    credits_task = asyncio.create_task(credits_refresh_loop())
    from core.metadata_gaps import metadata_gaps_loop
    gaps_task = asyncio.create_task(metadata_gaps_loop(async_session))

    yield

    ratings_task.cancel()
    episodes_task.cancel()
    cast_task.cancel()
    emby_posters_task.cancel()
    alerts_task.cancel()
    show_lists_task.cancel()
    credits_task.cancel()
    gaps_task.cancel()

    scheduler_task.cancel()
    watchlist_task.cancel()
    manual_session_task.cancel()
    try:
        await scheduler_task
    except asyncio.CancelledError:
        pass
    try:
        await watchlist_task
    except asyncio.CancelledError:
        pass
    try:
        await manual_session_task
    except asyncio.CancelledError:
        pass
    await close_http_client()

from core.config import settings

# Rate limiter — keyed by client IP, in-memory storage (suitable for single-instance deploy).
app = FastAPI(title="Scrob", version="0.1.0", lifespan=lifespan)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
app.add_middleware(SlowAPIMiddleware)

# The backend is internal-only (localhost), but lock CORS to the configured
# frontend origin as defence-in-depth. The backend uses Bearer token auth only
# (no cookies), so allow_credentials is not needed.
app.add_middleware(
    CORSMiddleware,
    allow_origins=[settings.server_url],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth.router, prefix="/auth", tags=["auth"])
app.include_router(oidc.router, prefix="/auth/oidc", tags=["oidc"])
app.include_router(webhooks.router, prefix="/webhooks", tags=["webhooks"])
app.include_router(media.router, prefix="/media", tags=["media"])
app.include_router(history.router, prefix="/history", tags=["history"])
app.include_router(dashboard.router, prefix="/dashboard", tags=["dashboard"])
app.include_router(calendar.router, prefix="/calendar", tags=["calendar"])
app.include_router(ratings.router, prefix="/ratings", tags=["ratings"])
app.include_router(sync.router, prefix="/sync", tags=["sync"])
app.include_router(shows.router, prefix="/shows", tags=["shows"])
app.include_router(awards.router, prefix="/awards", tags=["awards"])
app.include_router(canon.router, prefix="/canon", tags=["canon"])
app.include_router(soundtrack.router, prefix="/soundtrack", tags=["soundtrack"])
app.include_router(physical.router, prefix="/physical", tags=["physical"])
app.include_router(lists.router, prefix="/lists", tags=["lists"])
app.include_router(profile.router, prefix="/profile", tags=["profile"])
app.include_router(trakt.router, prefix="/trakt", tags=["trakt"])
app.include_router(simkl.router, prefix="/simkl", tags=["simkl"])
app.include_router(mdblist.router, prefix="/mdblist", tags=["mdblist"])
app.include_router(comments.router, prefix="/comments", tags=["comments"])
app.include_router(admin.router, prefix="/admin", tags=["admin"])
app.include_router(compat.router, tags=["compat"])
app.include_router(
    watchlist.router,
    prefix="/watchlist",
    tags=["Watchlist"],
)
app.include_router(pipeline.router, prefix="/pipeline", tags=["pipeline"])
app.include_router(app_update.router, prefix="/app", tags=["app"])

@app.get("/health")
async def health():
    from sqlalchemy import text
    from fastapi.responses import JSONResponse
    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
    except Exception:
        return JSONResponse(status_code=503, content={"status": "error", "app": "Scrob"})
    return {"status": "ok", "app": "Scrob"}
