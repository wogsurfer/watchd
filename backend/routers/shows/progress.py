"""The Progress page, and refreshing airing shows' details for it."""

import asyncio
from collections import defaultdict
from datetime import datetime, date, timedelta, timezone
from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func
import time

from models.events import WatchEvent

from db import get_db
from models.media import Media
from models.base import MediaType
from models.show import Show as ShowModel
from models.users import User
from routers.media import get_user_tmdb_key, check_tmdb_key

from dependencies import get_current_user
from core import tmdb
from routers.calendar import get_tvmaze_episodes

from core.home_time import HOME_TZ

from routers.shows._router import router

from routers.shows.common import (
    format_show,
)

# Show id -> monotonic time its TMDB season list was last refreshed for Progress.
_PROGRESS_META_REFRESHED: dict[int, float] = {}
_PROGRESS_META_TTL = 6 * 60 * 60


async def _refresh_airing_show_meta(db: AsyncSession, user_id: int, shows) -> None:
    """Bring the stored TMDB season list up to date for shows still airing.

    Progress counts come from Show.tmdb_data, which is only written when a show
    is synced or opened. For a show that is still airing that copy goes stale:
    a new season is missing and the latest season's last aired episode is old,
    so the totals come out short. Refresh those shows (at most every 6 hours).
    """
    now = time.monotonic()
    recent_cutoff = (date.today() - timedelta(days=90)).isoformat()
    stale = [
        show for show in shows
        if show.tmdb_id
        and now - _PROGRESS_META_REFRESHED.get(show.id, float("-inf")) > _PROGRESS_META_TTL
        and (
            (show.status or "").strip().lower() not in {"ended", "canceled", "cancelled"}
            or str(show.last_air_date or "")[:10] >= recent_cutoff
        )
    ]
    if not stale:
        return
    try:
        api_key = await get_user_tmdb_key(db, user_id)
    except Exception:
        return
    if not check_tmdb_key(api_key):
        return

    gate = asyncio.Semaphore(8)

    async def fetch(show):
        async with gate:
            try:
                return show, await tmdb.get_show_light(show.tmdb_id, api_key=api_key)
            except Exception:
                return show, None

    changed = False
    for show, data in await asyncio.gather(*(fetch(show) for show in stale)):
        if not data or not data.get("seasons"):
            continue
        _PROGRESS_META_REFRESHED[show.id] = now
        old_seasons = {
            s.get("season_number"): s
            for s in (show.tmdb_data or {}).get("seasons", []) or []
            if isinstance(s, dict)
        }
        seasons = [
            {
                **old_seasons.get(s["season_number"], {}),
                "season_number": s["season_number"],
                "poster_path": tmdb.poster_url(s.get("poster_path"))
                or old_seasons.get(s["season_number"], {}).get("poster_path"),
                "episode_count": s.get("episode_count"),
                "name": s.get("name"),
                "air_date": s.get("air_date"),
                "overview": s.get("overview"),
            }
            for s in data["seasons"]
        ]
        show.status = data.get("status") or show.status
        show.last_air_date = data.get("last_air_date") or show.last_air_date
        show.tmdb_data = {
            **(show.tmdb_data or {}),
            "last_episode_to_air": data.get("last_episode_to_air"),
            "next_episode_to_air": data.get("next_episode_to_air"),
            "seasons": seasons,
        }
        changed = True
    if changed:
        await db.commit()


@router.get("/progress")
async def list_progress_shows(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """List shows the user has started watching, with progress data."""

    # Find shows where the user has completed at least one episode.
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

    result = await db.execute(
        select(ShowModel)
        .where(ShowModel.id.in_(select(watched_show_ids)))
        .order_by(func.lower(ShowModel.title).asc())
    )

    shows = result.scalars().all()

    if not shows:
        return {
            "results": [],
            "total_results": 0,
        }

    await _refresh_airing_show_meta(db, current_user.id, shows)

    show_ids = [show.id for show in shows]

    # Get every episode belonging to these shows.
    episode_result = await db.execute(
        select(Media)
        .where(
            Media.show_id.in_(show_ids),
            Media.media_type == MediaType.episode,
            Media.season_number.isnot(None),
            Media.season_number != 0,
            Media.episode_number.isnot(None),
        )
        .order_by(
            Media.show_id,
            Media.season_number,
            Media.episode_number,
        )
    )

    episodes = episode_result.scalars().all()

    # Get the local Media IDs for episodes completed by this user.
    # WatchEvent.media_id is the direct, reliable relationship.
    watched_result = await db.execute(
        select(Media.id)
        .join(WatchEvent, WatchEvent.media_id == Media.id)
        .where(
            WatchEvent.user_id == current_user.id,
            WatchEvent.completed.is_(True),
            Media.media_type == MediaType.episode,
        )
        .distinct()
    )

    watched_ids = set(watched_result.scalars().all())

    # Get the most recent completed watch time for each show.
    last_watched_result = await db.execute(
        select(
            Media.show_id,
            func.max(WatchEvent.watched_at),
        )
        .join(WatchEvent, WatchEvent.media_id == Media.id)
        .where(
            WatchEvent.user_id == current_user.id,
            WatchEvent.completed.is_(True),
            Media.media_type == MediaType.episode,
            Media.show_id.in_(show_ids),
        )
        .group_by(Media.show_id)
    )

    last_watched_by_show = {
        show_id: watched_at
        for show_id, watched_at in last_watched_result.all()
    }

    # Watching date range and sources per show, in one query each rather than per show.
    show_watch_filters = (
        WatchEvent.user_id == current_user.id,
        WatchEvent.completed == True,
        Media.show_id.in_(show_ids),
        Media.media_type == MediaType.episode,
        WatchEvent.watched_at.isnot(None),
    )
    watch_dates_result = await db.execute(
        select(Media.show_id, func.min(WatchEvent.watched_at), func.max(WatchEvent.watched_at))
        .join(Media, Media.id == WatchEvent.media_id)
        .where(*show_watch_filters)
        .group_by(Media.show_id)
    )
    watch_dates_by_show = {
        show_id: (first, last) for show_id, first, last in watch_dates_result.all()
    }
    watch_sources_result = await db.execute(
        select(Media.show_id, WatchEvent.watch_source)
        .join(Media, Media.id == WatchEvent.media_id)
        .where(*show_watch_filters, WatchEvent.watch_source.isnot(None))
        .distinct()
    )
    watch_sources_by_show = defaultdict(set)
    for show_id, source in watch_sources_result.all():
        if source:
            watch_sources_by_show[show_id].add(source)

    # Only consult TVMaze for episodes scheduled today whose local catalog
    # entry has a date but no precise airing timestamp. TVMaze timestamps are
    # converted to Malta time by the shared calendar helper.
    now_local = datetime.now(HOME_TZ)
    today_malta = now_local.date()
    today_iso = today_malta.isoformat()
    adjacent_malta_days = {
        today_malta,
        today_malta - timedelta(days=1),
    }
    schedule_show_ids = set()
    schedulable_statuses = {
        "returning series",
        "in production",
        "planned",
        "pilot",
    }
    for ep in episodes:
        if ep.release_date and str(ep.release_date)[:10] in {
            today_iso,
            (today_malta - timedelta(days=1)).isoformat(),
        }:
            schedule_show_ids.add(ep.show_id)
        if ep.first_aired_at:
            stored_airtime = ep.first_aired_at
            if stored_airtime.tzinfo is None:
                stored_airtime = stored_airtime.replace(tzinfo=timezone.utc)
            if stored_airtime.astimezone(HOME_TZ).date() in adjacent_malta_days:
                schedule_show_ids.add(ep.show_id)
    for show in shows:
        next_episode = (show.tmdb_data or {}).get("next_episode_to_air") or {}
        try:
            next_air_day = date.fromisoformat(str(next_episode.get("air_date"))[:10])
        except (TypeError, ValueError):
            next_air_day = None
        # TMDB date-only values may reflect the broadcaster's US calendar
        # date while the actual airtime falls on the next day in Malta.
        # Include yesterday when looking up today's Malta-local schedule.
        if (
            (show.status or "").strip().lower() in schedulable_statuses
            or (
                next_air_day is not None
                and next_air_day >= today_malta - timedelta(days=1)
            )
        ):
            schedule_show_ids.add(show.id)
    schedule_semaphore = asyncio.Semaphore(8)

    async def fetch_progress_schedule(show):
        async with schedule_semaphore:
            return show.id, await get_tvmaze_episodes(
                show.title,
                today_malta,
                date.max,
            )

    schedules = await asyncio.gather(*(
        fetch_progress_schedule(show)
        for show in shows
        if show.id in schedule_show_ids
    ))
    schedules_by_show = {
        show_id: {
            (int(ep["season"]), int(ep["episode"])): ep.get("air_datetime")
            for ep in scheduled
            if ep.get("season") is not None and ep.get("episode") is not None
        }
        for show_id, scheduled in schedules
    }
    scheduled_seasons_by_show = {
        show_id: {season_number for season_number, _episode_number in schedule}
        for show_id, schedule in schedules_by_show.items()
    }
    # TMDB's next_episode_to_air is also a useful signal when TVMaze has no
    # matching listing. Preserve the upcoming season's local aired episodes
    # instead of letting stale season-size metadata truncate them.
    for show in shows:
        next_episode = (show.tmdb_data or {}).get("next_episode_to_air") or {}
        try:
            next_air_day = date.fromisoformat(
                str(next_episode.get("air_date"))[:10]
            )
            next_season_number = int(next_episode["season_number"])
        except (KeyError, TypeError, ValueError):
            continue
        if next_air_day >= today_malta and next_season_number > 0:
            scheduled_seasons_by_show.setdefault(show.id, set()).add(
                next_season_number
            )

    # Build the response.
    show_data = []

    def episode_runtime(ep):
        if ep.runtime:
            return int(ep.runtime)

        tmdb_runtime = (ep.tmdb_data or {}).get("runtime")
        if tmdb_runtime:
            return int(tmdb_runtime)

        return 0

    episodes_by_show_id = defaultdict(list)
    for ep in episodes:
        episodes_by_show_id[ep.show_id].append(ep)

    for show in shows:
        # The local episode table can contain extras or stale records. Use
        # stored season sizes to constrain those rows, unless a precise
        # schedule shows that the cached size for a season may be stale.
        schedulable_statuses = {
            "returning series",
            "in production",
            "planned",
            "pilot",
        }
        is_schedulable_show = (
            (show.status or "").strip().lower() in schedulable_statuses
        )
        season_ep_counts = {
            int(s["season_number"]): int(s.get("episode_count", 0))
            for s in (show.tmdb_data or {}).get("seasons", [])
            if s.get("season_number") is not None
            and int(s["season_number"]) > 0
            and int(s.get("episode_count", 0) or 0) > 0
        }

        def has_aired(ep) -> bool:
            # Use the same precise U.S. broadcast schedule as Next Up first,
            # converted to Malta time. It must override stale dates or stored
            # timestamps that would otherwise make a future episode look aired.
            scheduled_at = schedules_by_show.get(show.id, {}).get(
                (int(ep.season_number), int(ep.episode_number))
            )
            if scheduled_at is not None:
                if scheduled_at.tzinfo is None:
                    scheduled_at = scheduled_at.replace(tzinfo=HOME_TZ)
                return scheduled_at.astimezone(HOME_TZ) <= now_local

            try:
                release_day = (
                    date.fromisoformat(str(ep.release_date)[:10])
                    if ep.release_date
                    else None
                )
            except (TypeError, ValueError):
                release_day = None

            # Fall back to the stored Trakt timestamp when the schedule has no
            # entry for this episode. Historical naive values are UTC. If that
            # timestamp conflicts with a release date several Malta days in
            # the past, prefer the unambiguous past date instead of letting a
            # stale future timestamp drop an episode that has already aired.
            if ep.first_aired_at:
                aired_at = ep.first_aired_at
                if aired_at.tzinfo is None:
                    aired_at = aired_at.replace(tzinfo=timezone.utc)
                aired_at = aired_at.astimezone(HOME_TZ)
                if aired_at <= now_local:
                    return True
                if release_day and release_day < today_malta - timedelta(days=1):
                    return True
                return False

            # U.S. date-only releases can be a day behind Malta. Only use an
            # exact converted schedule for the adjacent-day boundary.
            if release_day and release_day < today_malta - timedelta(days=1):
                return True
            if release_day and release_day > today_malta + timedelta(days=1):
                return False

            if not ep.release_date:
                ended_statuses = {"ended", "canceled", "cancelled"}
                if (show.status or "").strip().lower() not in ended_statuses:
                    return False
                try:
                    last_air_day = date.fromisoformat(
                        str(show.last_air_date)[:10]
                    )
                except (TypeError, ValueError):
                    return False
                return last_air_day < today_malta - timedelta(days=1)
            return False

        # Collapse duplicate local records by episode position. If one copy is
        # watched, prefer it so imported watch history is never lost.
        episodes_by_position = {}
        for ep in episodes_by_show_id.get(show.id, ()):
            season_number = int(ep.season_number)
            episode_number = int(ep.episode_number)
            canonical_season_count = season_ep_counts.get(season_number)
            # A watched episode is never an extra: TMDB sometimes numbers a
            # season shorter than the broadcast order the user watched in.
            if (
                canonical_season_count
                and episode_number > canonical_season_count
                and ep.id not in watched_ids
                and not is_schedulable_show
                and season_number not in scheduled_seasons_by_show.get(show.id, set())
            ):
                continue
            position = (season_number, episode_number)
            current = episodes_by_position.get(position)
            if current is None or (
                has_aired(ep) and not has_aired(current)
            ) or (
                has_aired(ep) == has_aired(current)
                and ep.id in watched_ids and current.id not in watched_ids
            ) or (
                has_aired(ep) == has_aired(current)
                and (ep.id in watched_ids) == (current.id in watched_ids)
                and not episode_runtime(current)
                and episode_runtime(ep)
            ):
                episodes_by_position[position] = ep

        all_show_episodes = list(episodes_by_position.values())
        # A completed watch event is definitive proof that the user had access
        # to the episode. Keep it in Progress even if stale airing metadata or
        # a mismatched schedule incorrectly labels that watched episode as
        # future; otherwise the episode page and Progress disagree.
        show_episodes = [
            ep for ep in all_show_episodes
            if has_aired(ep) or ep.id in watched_ids
        ]
        local_season_counts = {}
        for ep in show_episodes:
            season_number = int(ep.season_number)
            local_season_counts[season_number] = (
                local_season_counts.get(season_number, 0) + 1
            )
        season_air_dates = {
            int(season["season_number"]): season.get("air_date")
            for season in (show.tmdb_data or {}).get("seasons", [])
            if season.get("season_number") is not None
            and int(season["season_number"]) > 0
        }
        tmdb_data = show.tmdb_data or {}
        last_episode = tmdb_data.get("last_episode_to_air") or {}
        next_episode = tmdb_data.get("next_episode_to_air") or {}

        # TMDB's last_episode_to_air can lag behind an overnight release.
        # Use a precise TVMaze airtime for next_episode_to_air when available
        # so Progress counts the episode as soon as it has aired in Malta.
        aired_through: dict[int, int] = {}

        def record_aired_position(episode_data: dict) -> None:
            try:
                season_number = int(episode_data["season_number"])
                episode_number = int(episode_data["episode_number"])
            except (KeyError, TypeError, ValueError):
                return
            if season_number > 0 and episode_number > 0:
                aired_through[season_number] = max(
                    aired_through.get(season_number, 0), episode_number
                )

        # TVMaze schedule timestamps represent the U.S. broadcast moment in
        # an explicit timezone and are converted to Malta time by the shared
        # helper. Count any returned episode whose U.S. airtime has passed,
        # even when TMDB's cached next/last episode fields are stale.
        for position, scheduled_at in schedules_by_show.get(show.id, {}).items():
            if scheduled_at is None:
                continue
            if scheduled_at.tzinfo is None:
                scheduled_at = scheduled_at.replace(tzinfo=HOME_TZ)
            if scheduled_at.astimezone(HOME_TZ) <= now_local:
                record_aired_position({
                    "season_number": position[0],
                    "episode_number": position[1],
                })

        # TMDB's last_episode_to_air can itself be stale or point at an
        # episode whose U.S. release date is today/tomorrow. Trust it only
        # when no exact TVMaze schedule exists and its date is safely in the
        # past relative to Malta. Exact schedule timestamps were handled above.
        try:
            last_episode_position = (
                int(last_episode["season_number"]),
                int(last_episode["episode_number"]),
            )
            last_air_day = date.fromisoformat(
                str(last_episode.get("air_date"))[:10]
            )
        except (KeyError, TypeError, ValueError):
            last_episode_position = None
            last_air_day = None
        if (
            last_episode_position
            and last_episode_position not in schedules_by_show.get(show.id, {})
            and last_air_day
            and last_air_day < today_malta - timedelta(days=1)
        ):
            record_aired_position(last_episode)

        future_scheduled_seasons = {
            season_number
            for (season_number, _episode_number), scheduled_at
            in schedules_by_show.get(show.id, {}).items()
            if scheduled_at is not None
            and (
                scheduled_at.replace(tzinfo=HOME_TZ)
                if scheduled_at.tzinfo is None
                else scheduled_at.astimezone(HOME_TZ)
            ) > now_local
        }
        try:
            next_air_day = date.fromisoformat(str(next_episode.get("air_date"))[:10])
        except (TypeError, ValueError):
            next_air_day = None

        next_position = None
        try:
            next_position = (
                int(next_episode["season_number"]),
                int(next_episode["episode_number"]),
            )
        except (KeyError, TypeError, ValueError):
            pass

        if next_air_day and next_air_day >= today_malta and next_position:
            future_scheduled_seasons.add(next_position[0])

        next_episode_has_aired = bool(
            next_air_day and next_air_day < today_malta - timedelta(days=1)
        )
        if next_position and next_air_day in {
            today_malta,
            today_malta - timedelta(days=1),
        }:
            scheduled_at = schedules_by_show.get(show.id, {}).get(next_position)
            if scheduled_at is not None:
                if scheduled_at.tzinfo is None:
                    scheduled_at = scheduled_at.replace(tzinfo=HOME_TZ)
                next_episode_has_aired = scheduled_at.astimezone(HOME_TZ) <= now_local
        if next_position and next_episode_has_aired:
            record_aired_position(next_episode)

        # Use metadata counts for aired seasons as well as local episode rows.
        # The local catalog can be incomplete (especially for older seasons),
        # but absent rows are still unwatched episodes and must count toward
        # the user's progress.
        effective_season_counts: dict[int, int] = {}
        ended_statuses = {"ended", "canceled", "cancelled"}
        show_ended = (show.status or "").strip().lower() in ended_statuses
        latest_aired_season = max(aired_through, default=0)
        for season_number in set(season_ep_counts) | set(local_season_counts):
            metadata_count = season_ep_counts.get(season_number, 0)
            local_count = local_season_counts.get(season_number, 0)
            expected_count = 0

            if season_number in aired_through:
                # The schedule is the freshest source for an actively airing
                # season. A stale season episode_count must not cap it.
                expected_count = max(
                    local_count,
                    aired_through[season_number],
                )
            elif season_number in future_scheduled_seasons:
                # A season with a precise future U.S. broadcast must not be
                # treated as fully released just because stale season metadata
                # has an old air date. Count only episodes known to have aired.
                expected_count = local_count
            elif latest_aired_season and season_number < latest_aired_season:
                expected_count = metadata_count
            else:
                try:
                    season_first_air = date.fromisoformat(
                        str(season_air_dates.get(season_number))[:10]
                    )
                except (TypeError, ValueError):
                    season_first_air = None

                # A fully historic season has completed; its metadata gives
                # the correct total even when some episode rows are absent.
                if season_first_air and season_first_air < today_malta - timedelta(days=1):
                    expected_count = metadata_count
                elif show_ended and (
                    season_first_air is None or season_first_air <= today_malta
                ):
                    expected_count = metadata_count

            effective_count = max(local_count, expected_count)
            if effective_count > 0:
                effective_season_counts[season_number] = effective_count

        season_numbers = set(effective_season_counts)

        has_upcoming_episodes = any(
            not has_aired(ep) for ep in all_show_episodes
        )
        if next_air_day and next_air_day > today_malta:
            has_upcoming_episodes = True
        elif next_air_day in {today_malta, today_malta - timedelta(days=1)}:
            scheduled_at = schedules_by_show.get(show.id, {}).get(next_position)
            if scheduled_at is not None and scheduled_at > now_local:
                has_upcoming_episodes = True

        # Returning shows stay in Progress when the user has watched every
        # aired episode. Future episodes remain excluded from counts; this
        # flag keeps the caught-up show discoverable until its run ends.
        if (show.status or "").strip().lower() in {
            "returning series",
            "in production",
        }:
            has_upcoming_episodes = True

        total_count = sum(effective_season_counts.values())

        watched_episodes = [
            ep for ep in show_episodes
            if ep.id in watched_ids
        ]

        watched_positions_by_season: dict[int, set[int]] = {}
        for ep in watched_episodes:
            season_number = int(ep.season_number)
            episode_number = int(ep.episode_number)
            if episode_number <= effective_season_counts.get(season_number, 0):
                watched_positions_by_season.setdefault(season_number, set()).add(
                    episode_number
                )
        watched_count = sum(
            len(positions) for positions in watched_positions_by_season.values()
        )
        remaining_count = max(total_count - watched_count, 0)

        watched_runtime = sum(
            episode_runtime(ep)
            for ep in watched_episodes
        )

        # Unwatched episodes may not have individual runtime metadata yet.
        # Estimate those from known episode runtimes (or the show's published
        # episode_run_time) so missing data never turns real remaining time
        # into a misleading zero.
        known_runtimes = [
            episode_runtime(ep)
            for ep in all_show_episodes
            if episode_runtime(ep) > 0
        ]
        if not known_runtimes:
            show_runtimes = (show.tmdb_data or {}).get("episode_run_time") or []
            known_runtimes = [
                int(runtime)
                for runtime in show_runtimes
                if isinstance(runtime, (int, float)) and runtime > 0
            ]
        estimated_episode_runtime = (
            sorted(known_runtimes)[len(known_runtimes) // 2]
            if known_runtimes
            else None
        )
        unwatched_episodes = [
            ep for ep in show_episodes if ep.id not in watched_ids
        ]
        missing_episode_count = sum(
            max(
                0,
                effective_season_counts.get(season_number, 0)
                - local_season_counts.get(season_number, 0),
            )
            for season_number in effective_season_counts
        )
        missing_unwatched_runtime = any(
            episode_runtime(ep) <= 0 for ep in unwatched_episodes
        ) or missing_episode_count > 0
        cannot_estimate_runtime = (
            estimated_episode_runtime is None
            and (
                missing_episode_count > 0
                or any(episode_runtime(ep) <= 0 for ep in unwatched_episodes)
            )
        )
        remaining_runtime = (
            None
            if cannot_estimate_runtime
            else sum(
                episode_runtime(ep) or estimated_episode_runtime or 0
                for ep in unwatched_episodes
            ) + missing_episode_count * (estimated_episode_runtime or 0)
        )
        total_runtime = watched_runtime + (remaining_runtime or 0)
        remaining_runtime_estimated = bool(
            missing_unwatched_runtime and estimated_episode_runtime
        )
        watch_pct = (
            # Rounded down, and never 0% or 100% while partly watched, so a
            # long show one episode short does not read as finished.
            max(1, min(99, watched_count * 100 // total_count))
            if 0 < watched_count < total_count
            else watched_count * 100 // total_count if total_count
            else 0
        )

        # Group episodes into seasons.
        seasons = {}
        season_states = {}

        for ep in show_episodes:
            season_number = int(ep.season_number)
            is_watched = ep.id in watched_ids

            if season_number not in seasons:
                seasons[season_number] = []

            seasons[season_number].append({
                "id": ep.id,
                "tmdb_id": ep.tmdb_id,
                "title": ep.title,
                "season": season_number,
                "episode": int(ep.episode_number),
                "runtime": ep.runtime,
                "watched": is_watched,
                "poster_path": ep.poster_path,
                "backdrop_path": ep.backdrop_path,
            })

        for season_number in season_numbers:
            season_total = effective_season_counts.get(season_number, 0)
            season_watched = len(watched_positions_by_season.get(season_number, set()))

            season_states[season_number] = {
                "watched_count": season_watched,
                "episode_count": season_total,
                "has_aired": True,
                "watch_pct": (
                    max(1, min(99, season_watched * 100 // season_total))
                    if 0 < season_watched < season_total
                    else season_watched * 100 // season_total if season_total
                    else 0
                ),
            }

        show_info = format_show(show)

        # Poster of the season the user is up to, like the Up Next cards: the
        # season of the furthest watched episode, or the next season once that
        # one is finished.
        current_season = None
        if watched_positions_by_season:
            current_season = max(watched_positions_by_season)
            if (
                max(watched_positions_by_season[current_season])
                >= effective_season_counts.get(current_season, 0)
            ):
                current_season = min(
                    (n for n in effective_season_counts if n > current_season),
                    default=current_season,
                )
        season_poster = next(
            (
                s.get("poster_path")
                for s in tmdb_data.get("seasons", []) or []
                if isinstance(s, dict) and s.get("season_number") == current_season
            ),
            None,
        )
        show_info["season_poster_path"] = (
            season_poster
            if isinstance(season_poster, str) and season_poster.startswith("http")
            else tmdb.poster_url(season_poster)
        )

        # Watching dates + source
        first_watched, last_watched = watch_dates_by_show.get(show.id, (None, None))

        show_info["watch_start_date"] = (
            first_watched.date().isoformat() if first_watched else None
        )
        show_info["watch_end_date"] = (
            last_watched.date().isoformat() if last_watched else None
        )

        watch_sources = sorted(watch_sources_by_show.get(show.id, ()), key=str)

        show_info["watch_sources"] = watch_sources

        show_info.update({
            "episode_count": total_count,
            "watched_count": watched_count,
            "remaining_count": remaining_count,
            "last_watched_at": (
                last_watched_by_show.get(show.id).isoformat()
                if last_watched_by_show.get(show.id)
                else None
            ),
            "total_runtime": total_runtime,
            "watched_runtime": watched_runtime,
            "remaining_runtime": remaining_runtime,
            "remaining_runtime_estimated": remaining_runtime_estimated,
            "has_upcoming_episodes": has_upcoming_episodes,
            "watch_pct": watch_pct,
            "seasons": seasons,
            "season_states": season_states,
        })

        show_data.append(show_info)

    return {
        "results": show_data,
        "total_results": len(show_data),
    }
