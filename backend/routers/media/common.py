"""Shared helpers for the media endpoints: card state enrichment, effective
settings, TMDB key lookup, IMDb ratings and the media serialiser."""

import asyncio
import logging
from models.watchlist import MovieWatchlist

logger = logging.getLogger(__name__)
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func

from models.media import Media
from models.collection import Collection
from models.events import WatchEvent
from models.ratings import Rating
from models.base import MediaType, CollectionSource
from models.lists import List as UserList, ListItem
from models.media_request import MediaRequest, RequestStatus
from core import tmdb
from datetime import date
from models.users import User, UserSettings
from models.show import Show as ShowModel
from models.global_settings import GlobalSettings

# Keeps references to fire-and-forget tasks so they aren't garbage collected mid-run.
_background_tasks: set[asyncio.Task] = set()
_PLAYABLE_COLLECTION_SOURCES = {
    CollectionSource.jellyfin,
    CollectionSource.emby,
    CollectionSource.plex,
}


class SessionReportRequest(BaseModel):
    connection_id: int
    state: str  # "playing" | "progress" | "paused" | "stopped"
    position_ms: int = 0
    duration_ms: int = 0
    file_id: int | None = None
    plex_session_id: str | None = None  # Plex Universal Transcoder session ID for keepalive pings


# Simple TTL cache for the /for-you endpoint — keyed by user_id
_FOR_YOU_CACHE: dict[int, tuple[float, dict]] = {}
_FOR_YOU_TTL = 900  # 15 minutes

# TMDB genre name → ID mappings (used to convert filter names to discover API IDs)
MOVIE_GENRE_IDS: dict[str, int] = {
    "Action": 28, "Adventure": 12, "Animation": 16, "Comedy": 35,
    "Crime": 80, "Documentary": 99, "Drama": 18,
    "Fantasy": 14, "History": 36, "Horror": 27, "Music": 10402,
    "Mystery": 9648, "Romance": 10749, "Science Fiction": 878,
    "Thriller": 53, "War": 10752, "Western": 37,
}

TV_GENRE_IDS: dict[str, int] = {
    "Action & Adventure": 10759, "Animation": 16, "Comedy": 35,
    "Crime": 80, "Documentary": 99, "Drama": 18,
    "Mystery": 9648, "News": 10763, "Reality": 10764,
    "Sci-Fi & Fantasy": 10765, "Soap": 10766, "Talk": 10767,
    "War & Politics": 10768, "Western": 37,
}

MOVIE_GENRE_NAMES: dict[int, str] = {v: k for k, v in MOVIE_GENRE_IDS.items()}
TV_GENRE_NAMES: dict[int, str] = {v: k for k, v in TV_GENRE_IDS.items()}


def _genre_weight(genre_ids: list[int], liked: set[str], disliked: set[str], name_map: dict[int, str]) -> float:
    """Weighted random score for an item based on user genre preferences.

    Liked genres add +2, disliked genres subtract 1.5.  Items with only
    disliked genres get a near-zero weight; mixed items can still surface.
    """
    if not liked and not disliked:
        return 1.0
    score = 1.0
    for gid in genre_ids:
        name = name_map.get(gid)
        if name in liked:
            score += 2.0
        elif name in disliked:
            score -= 1.5
    return max(0.05, score)


def _filter_disliked(
    results: list[dict],
    disliked: set[str],
    liked: set[str],
    name_map: dict[int, str],
) -> list[dict]:
    """Drop items whose only genres are disliked and none are liked."""
    if not disliked:
        return results
    out = []
    for r in results:
        gids = r.get("genre_ids", [])
        names = {name_map.get(gid) for gid in gids} - {None}
        has_liked = bool(names & liked)
        has_only_disliked = bool(names) and names <= disliked
        if not has_only_disliked or has_liked:
            out.append(r)
    return out


TV_STATUS_IDS: dict[str, int] = {
    "Returning Series": 0, "Planned": 1, "In Production": 2,
    "Ended": 3, "Canceled": 4,
}


# TMDB id -> IMDb id, so repeat visits skip the external_ids call.
_imdb_id_cache: dict[tuple[str, int], str | None] = {}
# (type, TMDB id) being looked up now, so repeat page loads don't queue them again.
_imdb_in_flight: set[tuple[str, int]] = set()


async def add_imdb_ratings(db: AsyncSession, user_id: int, items: list[dict], wait: float = 1.5) -> None:
    """Fill imdb_rating on movie and show items that lack it, for the poster
    cards' IMDb score. Waits at most `wait` seconds; slower lookups finish in
    the background. Ratings for items in the library are stored on the Media
    row, so each is only looked up once."""
    from routers.watchlist import _save_imdb_ratings

    todo = [
        i for i in items
        if i.get("tmdb_id") and i.get("type") in ("movie", "series") and i.get("imdb_rating") is None
    ]
    if not todo:
        return
    # Set the key now: a lookup finishing after the response is built then
    # only changes a value, never the dict's size mid-serialisation.
    for item in todo:
        item["imdb_rating"] = None

    # Stored ratings and IMDb ids for items already in the database.
    media_ids = [i["id"] for i in todo if isinstance(i.get("id"), int)]
    stored: dict[int, tuple] = {}
    if media_ids:
        rows = await db.execute(
            select(
                Media.id,
                Media.tmdb_data["imdb_rating"].astext,
                func.coalesce(
                    Media.tmdb_data["imdb_id"].astext,
                    Media.tmdb_data["external_ids"]["imdb_id"].astext,
                ),
            ).where(Media.id.in_(media_ids))
        )
        stored = {mid: (rating, imdb_id) for mid, rating, imdb_id in rows.all()}

    lookups = []
    for item in todo:
        rating, imdb_id = stored.get(item.get("id"), (None, None))
        if rating not in (None, "null"):
            item["imdb_rating"] = float(rating)
            continue
        key = ("movie" if item["type"] == "movie" else "series", item["tmdb_id"])
        if imdb_id:
            _imdb_id_cache.setdefault(key, imdb_id)
        if key not in _imdb_in_flight:
            lookups.append((item, key))
    if not lookups:
        return

    tmdb_key = await get_user_tmdb_key(db, user_id)

    async def lookup(item: dict, key: tuple[str, int]) -> None:
        _imdb_in_flight.add(key)
        try:
            if key not in _imdb_id_cache:
                ext = await tmdb.get_external_ids(key[1], key[0], api_key=tmdb_key)
                _imdb_id_cache[key] = ext.get("imdb_id")
            imdb_id = _imdb_id_cache[key]
            rating = await tmdb.get_imdb_rating(imdb_id) if imdb_id else None
            item["imdb_rating"] = rating
            if rating is not None and isinstance(item.get("id"), int):
                await _save_imdb_ratings({item["id"]: rating})
        except Exception as e:
            print(f"IMDb rating failed for {key}: {e}")
        finally:
            _imdb_in_flight.discard(key)

    tasks = [asyncio.create_task(lookup(item, key)) for item, key in lookups]
    _, pending = await asyncio.wait(tasks, timeout=wait)
    _background_tasks.update(pending)
    for task in pending:
        task.add_done_callback(_background_tasks.discard)


def without_hidden_seasons(show: dict, hidden: list) -> dict:
    """A TMDB show record with the seasons taken out by hand removed. When
    TMDB's last aired episode is in one, the last episode of the latest season
    left before it stands in."""
    if not hidden:
        return show
    seasons = [s for s in show.get("seasons") or [] if s.get("season_number") not in hidden]
    last = show.get("last_episode_to_air") or {}
    if last.get("season_number") in hidden:
        earlier = [
            s for s in seasons
            if 0 < (s.get("season_number") or 0) < last["season_number"] and s.get("episode_count")
        ]
        top = max(earlier, key=lambda s: s["season_number"], default=None)
        last = {"season_number": top["season_number"], "episode_number": top["episode_count"]} if top else None
    return {**show, "seasons": seasons, "last_episode_to_air": last}


async def enrich_with_state(
    db: AsyncSession,
    user_id: int,
    items: list[dict],
) -> list[dict]:
    """Add watched, in_lists, collection_pct, and is_monitored fields to a list of media items."""
    movie_tmdb_ids = [i["tmdb_id"] for i in items if i.get("type") == "movie" and i.get("tmdb_id")]
    show_tmdb_ids  = [i["tmdb_id"] for i in items if i.get("type") == "series" and i.get("tmdb_id")]
    ep_tmdb_ids    = [i["tmdb_id"] for i in items if i.get("type") == "episode" and i.get("tmdb_id")]
    all_tmdb_ids   = [i["tmdb_id"] for i in items if i.get("tmdb_id")]

    # Movies not on TMDB (no tmdb_id, e.g. fan films with TVDB details) are
    # rated by media id; everything below is keyed by TMDB id.
    local_ids = [
        i["id"] for i in items
        if not i.get("tmdb_id") and i.get("type") == "movie" and isinstance(i.get("id"), int)
    ]
    local_ratings: dict[int, float] = {}
    if local_ids:
        local_q = await db.execute(
            select(Rating.media_id, func.max(Rating.rating))
            .where(
                Rating.user_id == user_id,
                Rating.media_id.in_(local_ids),
                Rating.season_number.is_(None),
            )
            .group_by(Rating.media_id)
        )
        local_ratings = dict(local_q.all())

    def apply_local_ratings() -> list[dict]:
        for item in items:
            if item.get("id") in local_ratings and not item.get("tmdb_id"):
                item["user_rating"] = local_ratings[item["id"]]
        return items

    if not all_tmdb_ids:
        return apply_local_ratings()

    # --- Radarr / Sonarr state (Request button logic) ---
    settings_q = await db.execute(select(UserSettings).where(UserSettings.user_id == user_id))
    settings = settings_q.scalar_one_or_none()
    gs = _shared_settings(await db.get(User, user_id), await _get_global_settings(db))

    monitored_status = {} # tmdb_id -> bool
    request_enabled_map = {} # tmdb_id -> bool

    radarr_cfg = _effective_radarr(settings, gs)
    sonarr_cfg = _effective_sonarr(settings, gs)
    if radarr_cfg or sonarr_cfg:
        radarr_ready = radarr_cfg is not None
        sonarr_ready = sonarr_cfg is not None
        for item in items:
            tid = item.get("tmdb_id")
            t = item.get("type")
            if t == "movie": request_enabled_map[tid] = radarr_ready
            elif t == "series": request_enabled_map[tid] = sonarr_ready

    # --- Pending/rejected request state ---
    request_status_map: dict[int, str] = {}
    if len(items) == 1:
        item = items[0]
        tid = item.get("tmdb_id")
        t   = item.get("type")
        if t in ("movie", "series") and tid:
            req_q = await db.execute(
                select(MediaRequest)
                .where(
                    MediaRequest.user_id == user_id,
                    MediaRequest.tmdb_id == tid,
                    MediaRequest.media_type == t,
                    MediaRequest.status.in_([RequestStatus.pending, RequestStatus.rejected]),
                )
                .order_by(MediaRequest.updated_at.desc())
                .limit(1)
            )
            req = req_q.scalar_one_or_none()
            if req:
                request_status_map[tid] = req.status.value

    # --- Watched state ---
    watched_movies: set[int] = set()
    if movie_tmdb_ids:
        q = await db.execute(
            select(Media.tmdb_id)
            .join(WatchEvent, WatchEvent.media_id == Media.id)
            .where(WatchEvent.user_id == user_id, WatchEvent.completed == True, Media.tmdb_id.in_(movie_tmdb_ids), Media.media_type == MediaType.movie)
            .distinct()
        )
        watched_movies = {r[0] for r in q.all()}

    watched_shows: set[int] = set()
    show_watched_count_map: dict[int, int] = {}
    if show_tmdb_ids:
        # Count distinct watched episodes per show, deduplicated by (season, episode).
        # Use a join on ShowModel by tmdb_id to group episodes by their show's TMDB ID.
        # This handles cases where multiple Show rows might exist for the same TMDB ID.
        # Count distinct watched episodes per show, deduplicated by (season, episode).
        # We need to find all watched episodes for these shows. 
        # Most episodes will be linked via Media.show_id -> ShowModel.id -> ShowModel.tmdb_id.
        # But some might have a null show_id. We can find those by matching their TMDB ID
        # if we know which episode TMDB IDs belong to which show. 
        # To keep it efficient and avoid extra TMDB lookups, let's use the show_id join
        # but also allow matching by show_id directly if we have the local Show IDs.
        
        # 1. Get local Show IDs for the TMDB IDs we are interested in.
        show_id_map_q = await db.execute(
            select(ShowModel.tmdb_id, ShowModel.id)
            .where(ShowModel.tmdb_id.in_(show_tmdb_ids))
        )
        show_tmdb_to_local_id = {r[0]: r[1] for r in show_id_map_q.all()}

        watched_eps_sq = (
            select(ShowModel.tmdb_id.label("show_tmdb_id"), Media.season_number, Media.episode_number)
            .join(WatchEvent, WatchEvent.media_id == Media.id)
            .join(ShowModel, ShowModel.id == Media.show_id)
            .where(
                WatchEvent.user_id == user_id,
                WatchEvent.completed == True,
                Media.media_type == MediaType.episode,
                Media.season_number.isnot(None),
                Media.season_number != 0,
                Media.episode_number.isnot(None),
                ShowModel.tmdb_id.in_(show_tmdb_ids),
            )
            .group_by(ShowModel.tmdb_id, Media.season_number, Media.episode_number)
            .subquery()
        )
        watched_count_q = await db.execute(
            select(watched_eps_sq.c.show_tmdb_id, func.count())
            .group_by(watched_eps_sq.c.show_tmdb_id)
        )
        show_watched_count_map = {r[0]: r[1] for r in watched_count_q.all()}

        # 2. Add episodes that might have a null show_id but are watched.
        # This is harder without knowing episode TMDB IDs. 
        # But if the user marked them watched via Scrob, they SHOULD have show_id set.
        # Let's check if there are any episodes with null show_id that belong to these shows.
        # Actually, let's just make the existing logic more robust by ensuring show_id is set
        # when marking as watched (which we already do in history.py).

    watched_episodes: set[int] = set()
    if ep_tmdb_ids:
        q = await db.execute(
            select(Media.tmdb_id)
            .join(WatchEvent, WatchEvent.media_id == Media.id)
            .where(WatchEvent.user_id == user_id, WatchEvent.completed == True, Media.tmdb_id.in_(ep_tmdb_ids), Media.media_type == MediaType.episode)
            .distinct()
        )
        watched_episodes = {r[0] for r in q.all()}

    # --- List membership ---
    user_list_ids_q = await db.execute(
        select(UserList.id, UserList.trakt_slug)
        .where(UserList.user_id == user_id)
    )

    user_list_ids = []

    for list_id, trakt_slug in user_list_ids_q.all():
        user_list_ids.append(list_id)

    watchlist_result = await db.execute(
        select(MovieWatchlist.tmdb_id).where(
            MovieWatchlist.user_id == user_id,
        )
    )
    watchlist_tmdb_ids = set(watchlist_result.scalars().all())

    # Keyed by TMDB id and type: TMDB numbers films and shows separately, so a
    # film and a show can share an id (Cool Hand Luke and Black Books are both 903).
    list_membership: dict[tuple[int, str], list[int]] = {}
    if user_list_ids and all_tmdb_ids:
        q = await db.execute(
            select(Media.tmdb_id, Media.media_type, ListItem.list_id)
            .join(ListItem, ListItem.media_id == Media.id)
            .where(ListItem.list_id.in_(user_list_ids), Media.tmdb_id.in_(all_tmdb_ids))
            .distinct()
        )
        for row_tmdb_id, row_type, list_id in q.all():
            key = (row_tmdb_id, getattr(row_type, "value", row_type))
            list_membership.setdefault(key, []).append(list_id)

    # --- Collection pct and watched status for shows ---
    show_pct: dict[int, int] = {}
    show_aired_count: dict[int, int] = {}

    if show_tmdb_ids:
        # Total episodes from TMDB metadata.
        # Check local DB first for existing show rows.
        # Just the season list: the whole stored TMDB record (cast and all)
        # is large, and loading it for hundreds of shows took seconds.
        shows_meta_q = await db.execute(
            select(
                ShowModel.tmdb_id, ShowModel.tmdb_data["seasons"], ShowModel.status,
                ShowModel.tmdb_data["hidden_seasons"],
            )
            .where(ShowModel.tmdb_id.in_(show_tmdb_ids))
        )
        total_map: dict[int, int] = {}
        show_status_map: dict[int, str] = {}
        show_seasons_map: dict[int, list] = {}
        # Seasons taken out of a show by hand (a spin-off TMDB files as a season).
        hidden_seasons_map: dict[int, list] = {}

        for show_tmdb_id, seasons, status, hidden in shows_meta_q.all():
            if hidden:
                hidden_seasons_map[show_tmdb_id] = hidden
            seasons = seasons or []
            show_status_map[show_tmdb_id] = status or ""
            show_seasons_map[show_tmdb_id] = seasons
            total_map[show_tmdb_id] = sum(
                s.get("episode_count", 0) for s in seasons if s.get("season_number", 0) != 0
            )

        # 2. For shows not in local DB (or to ensure accuracy), fetch details from TMDB
        missing_show_ids = [tid for tid in show_tmdb_ids if tid not in total_map]
        
        # We also need to get ALL episode TMDB IDs for these shows to correctly identify
        # watched episodes that might not have a show_id link.
        # This is expensive, so we only do it if the user has watched episodes.
        tmdb_key = await get_user_tmdb_key(db, user_id)
        if show_tmdb_ids and check_tmdb_key(tmdb_key):
            async def fetch_show_and_seasons(tid: int):
                try:
                    data = await tmdb.get_show(tid, api_key=tmdb_key)
                    ep_ids = set()
                    # We need to fetch each season to get the episode IDs.
                    # This is too slow for 20 shows. 
                    # INSTEAD: Let's use the show_id join but ALSO try to match by TMDB ID 
                    # if we can find which episodes belong to which show.
                    # Actually, mark_show_watched ALREADY ENSURES show_id is set.
                    # If it's NOT set, it's a legacy or sync issue.
                    return tid, data, ep_ids
                except Exception:
                    return tid, None, set()

            if missing_show_ids:
                missing_results = await asyncio.gather(*[fetch_show_and_seasons(tid) for tid in missing_show_ids])
                for tid, data, _ in missing_results:
                    if data:
                        seasons = data.get("seasons", [])
                        show_status_map[tid] = data.get("status", "")
                        show_seasons_map[tid] = seasons
                        total_map[tid] = sum(
                            s.get("episode_count", 0) for s in seasons if s.get("season_number", 0) != 0
                        )

        # Count distinct watched episodes per show, deduplicated by (season, episode).
        # We find episodes by their show_id link.
        # Primary path: show_id -> ShowModel.id -> ShowModel.tmdb_id
        watched_eps_sq = (
            select(ShowModel.tmdb_id.label("show_tmdb_id"), Media.season_number, Media.episode_number)
            .join(WatchEvent, WatchEvent.media_id == Media.id)
            .join(ShowModel, ShowModel.id == Media.show_id)
            .where(
                WatchEvent.user_id == user_id,
                WatchEvent.completed == True,
                Media.media_type == MediaType.episode,
                Media.season_number.isnot(None),
                Media.season_number != 0,
                Media.episode_number.isnot(None),
                ShowModel.tmdb_id.in_(show_tmdb_ids),
            )
            .group_by(ShowModel.tmdb_id, Media.season_number, Media.episode_number)
            .subquery()
        )
        watched_count_q = await db.execute(
            select(watched_eps_sq.c.show_tmdb_id, func.count())
            .group_by(watched_eps_sq.c.show_tmdb_id)
        )
        show_watched_count_map = {r[0]: r[1] for r in watched_count_q.all()}

        # Count distinct collected episodes per show
        ep_dedup_sq = (
            select(ShowModel.tmdb_id.label("show_tmdb_id"), Media.season_number, Media.episode_number)
            .join(Collection, Collection.media_id == Media.id)
            .join(ShowModel, ShowModel.id == Media.show_id)
            .where(
                Collection.user_id == user_id,
                Media.media_type == MediaType.episode,
                Media.season_number.isnot(None),
                Media.season_number != 0,
                Media.episode_number.isnot(None),
                ShowModel.tmdb_id.in_(show_tmdb_ids),
            )
            .group_by(ShowModel.tmdb_id, Media.season_number, Media.episode_number)
            .subquery()
        )
        collected_q = await db.execute(
            select(ep_dedup_sq.c.show_tmdb_id, func.count())
            .group_by(ep_dedup_sq.c.show_tmdb_id)
        )
        collected_map = {r[0]: r[1] for r in collected_q.all()}

        # Season sets you own on disc count too: each covers the episodes of
        # the seasons its title names ("The Third Season", "Series One & Two").
        from core.physical import season_numbers
        from models.physical import PhysicalItem
        disc_rows = await db.execute(
            select(PhysicalItem.tmdb_id, PhysicalItem.title).where(
                PhysicalItem.user_id == user_id,
                PhysicalItem.status == "owned",
                PhysicalItem.is_set.is_(False),
                PhysicalItem.tmdb_id.in_(show_tmdb_ids),
                PhysicalItem.specs["tmdb_kind"].astext == "tv",
            )
        )
        disc_seasons: dict[int, set[int]] = {}
        for tid, title in disc_rows.all():
            numbered = [s for s in show_seasons_map.get(tid, []) if s.get("season_number")]
            last = max((s["season_number"] for s in numbered), default=0)
            disc_seasons.setdefault(tid, set()).update(season_numbers(title, last))
        for tid, seasons in disc_seasons.items():
            on_disc = sum(s.get("episode_count", 0) for s in show_seasons_map.get(tid, []) if s.get("season_number") in seasons)
            collected_map[tid] = max(collected_map.get(tid, 0), on_disc)

        for tmdb_id in show_tmdb_ids:
            total = total_map.get(tmdb_id, 0)
            collected = collected_map.get(tmdb_id, 0)
            show_pct[tmdb_id] = min(100, int((collected / total) * 100)) if total > 0 else 0

        # --- Aired counts for 'watched' logic ---
        # --- Accurate aired episode counts from TMDB ---
        show_aired_count: dict[int, int] = {}

        tmdb_key = await get_user_tmdb_key(db, user_id)

        if check_tmdb_key(tmdb_key):

            async def fetch_aired_count(tid: int):
                try:
                    show = without_hidden_seasons(
                        await tmdb.get_show_light(tid, api_key=tmdb_key),
                        hidden_seasons_map.get(tid) or [],
                    )

                    total_aired = 0
                    today = date.today()

                    # Episodes air in order, so everything up to TMDB's last aired
                    # episode has aired: whole earlier seasons plus that season's
                    # episodes up to it. One request instead of one per season.
                    last = show.get("last_episode_to_air") or {}
                    last_season = last.get("season_number")
                    last_episode = last.get("episode_number")
                    if isinstance(last_season, int) and last_season > 0 and isinstance(last_episode, int):
                        total_aired = last_episode + sum(
                            season.get("episode_count") or 0
                            for season in show.get("seasons", [])
                            if 0 < (season.get("season_number") or 0) < last_season
                        )
                        return tid, total_aired

                    for season in show.get("seasons", []):
                        season_number = season.get("season_number", 0)

                        # Ignore specials
                        if season_number == 0:
                            continue

                        season_data = await tmdb.get_season(
                            tid,
                            season_number,
                            api_key=tmdb_key,
                        )

                        for episode in season_data.get("episodes", []):
                            air_date = episode.get("air_date")

                            if not air_date:
                                continue

                            try:
                                if date.fromisoformat(air_date) <= today:
                                    total_aired += 1
                            except ValueError:
                                pass

                    return tid, total_aired

                except Exception as e:
                    print(f"TMDB aired count failed for {tid}: {e}")
                    return tid, 0

            # Only shows with watched episodes can be "watched", so skip the rest.
            aired_results = await asyncio.gather(
                *[
                    fetch_aired_count(tid)
                    for tid in show_tmdb_ids
                    if show_watched_count_map.get(tid, 0) > 0
                ]
            )

            show_aired_count = dict(aired_results)

        # Now we can accurately set watched_shows
        watched_shows = {
            tid for tid in show_tmdb_ids
            if show_watched_count_map.get(tid, 0) > 0
            and show_watched_count_map.get(tid, 0) >= show_aired_count.get(tid, 0)
        }

    # --- Collection state for movies/episodes ---
    collected_movie_ids: set[int] = set()
    if movie_tmdb_ids:
        coll_q = await db.execute(
            select(Media.tmdb_id)
            .join(Collection, Collection.media_id == Media.id)
            .where(Collection.user_id == user_id, Media.tmdb_id.in_(movie_tmdb_ids), Media.media_type == MediaType.movie)
            .distinct()
        )
        collected_movie_ids = {r[0] for r in coll_q.all()}

    collected_ep_ids: set[int] = set()
    if ep_tmdb_ids:
        coll_q = await db.execute(
            select(Media.tmdb_id)
            .join(Collection, Collection.media_id == Media.id)
            .where(Collection.user_id == user_id, Media.tmdb_id.in_(ep_tmdb_ids), Media.media_type == MediaType.episode)
            .distinct()
        )
        collected_ep_ids = {r[0] for r in coll_q.all()}

    # --- User ratings ---
    # Only fetch show/movie-level ratings (season_number IS NULL); season-specific ratings
    # are fetched separately in the show detail endpoints.
    user_ratings: dict[tuple, float] = {}
    if all_tmdb_ids:
        ratings_q = await db.execute(
            select(Media.tmdb_id, Media.media_type, func.max(Rating.rating))
            .join(Rating, Rating.media_id == Media.id)
            .where(
                Rating.user_id == user_id,
                Media.tmdb_id.in_(all_tmdb_ids),
                Rating.season_number.is_(None),
            )
            .group_by(Media.tmdb_id, Media.media_type)
        )
        for tmdb_id, media_type, rating_val in ratings_q.all():
            user_ratings[(tmdb_id, media_type.value)] = rating_val

    # --- Play count (detail view only) ---
    play_count_map: dict[int, int] = {}
    watch_source_map: dict[int, str | None] = {}
    if len(items) == 1:
        item0 = items[0]
        tid0 = item0.get("tmdb_id")
        t0 = item0.get("type")
        if tid0 and t0 in ("movie", "episode"):
            mt0 = MediaType.movie if t0 == "movie" else MediaType.episode
            pc_q = await db.execute(
                select(func.count(WatchEvent.id))
                .join(Media, Media.id == WatchEvent.media_id)
                .where(
                    WatchEvent.user_id == user_id,
                    Media.tmdb_id == tid0,
                    Media.media_type == mt0,
                )
            )
            play_count_map[tid0] = pc_q.scalar() or 0

            ws_q = await db.execute(
                select(WatchEvent.watch_source)
                .join(Media, Media.id == WatchEvent.media_id)
                .where(
                    WatchEvent.user_id == user_id,
                    Media.tmdb_id == tid0,
                    Media.media_type == mt0,
                    WatchEvent.completed == True,
                    WatchEvent.watch_source.isnot(None),
                )
                .order_by(WatchEvent.watched_at.desc())
                .limit(1)
            )
            watch_source_map[tid0] = ws_q.scalar_one_or_none()

    # --- Apply to items ---
    for item in items:
        tid = item.get("tmdb_id")
        t = item.get("type")
        if t == "movie":
            item["watched"] = tid in watched_movies
            in_lib = tid in collected_movie_ids
            item["in_library"] = in_lib
            item["collection_pct"] = 100 if in_lib else 0
        elif t == "series":
            item["watched"] = tid in watched_shows
            pct = show_pct.get(tid, 0)
            item["collection_pct"] = pct
            item["in_library"] = pct > 0
            _w = show_watched_count_map.get(tid, 0)
            _a = max(show_aired_count.get(tid, 0), _w)
            # Rounded down, and never 0% or 100% while partly watched (as on
            # Progress and Up Next).
            item["watch_pct"] = (
                max(1, min(99, _w * 100 // _a)) if 0 < _w < _a
                else _w * 100 // _a if _a
                else 0
            )
            item["episodes_watched"] = _w
            item["episodes_total"] = _a

        elif t == "episode":
            item["watched"] = tid in watched_episodes
            in_lib = tid in collected_ep_ids
            item["in_library"] = in_lib
            item["collection_pct"] = 100 if in_lib else 0
        else:
            item["watched"] = False
            item["collection_pct"] = 0
            item["in_library"] = False

        item["in_lists"] = list_membership.get((tid, t), [])
        item["in_watchlist"] = (
            t == "movie"
            and tid in watchlist_tmdb_ids
        )
        item["is_monitored"] = monitored_status.get(tid, False)
        item["request_enabled"] = request_enabled_map.get(tid, False)
        item["request_status"] = request_status_map.get(tid)
        item["user_rating"] = user_ratings.get((tid, t))
        item["play_count"] = play_count_map.get(tid, 0)
        item["watch_source"] = watch_source_map.get(tid)

    await add_imdb_ratings(db, user_id, items)
    return apply_local_ratings()


async def _get_global_settings(db: AsyncSession) -> GlobalSettings | None:
    if "global_settings" not in db.info:
        result = await db.execute(select(GlobalSettings).where(GlobalSettings.id == 1))
        db.info["global_settings"] = result.scalar_one_or_none()
    return db.info["global_settings"]


async def get_user_tmdb_key(db: AsyncSession, user_id: int) -> str | None:
    cache_key = f"tmdb_key_{user_id}"
    if cache_key not in db.info:
        result = await db.execute(select(UserSettings).where(UserSettings.user_id == user_id))
        settings_row = result.scalar_one_or_none()
        if settings_row and settings_row.tmdb_api_key:
            db.info[cache_key] = settings_row.tmdb_api_key
        else:
            gs = await _get_global_settings(db)
            db.info[cache_key] = gs.tmdb_api_key if gs else None
    return db.info[cache_key]


def _shared_settings(user: User | None, global_settings: GlobalSettings | None) -> GlobalSettings | None:
    """The server-wide Radarr/Sonarr connection, for the accounts allowed to
    use it. It is the install owner's, so only admins fall back to it; other
    accounts use Radarr/Sonarr only if they set up their own."""
    return global_settings if user is not None and user.is_admin else None


def _effective_radarr(user_settings: UserSettings | None, global_settings: GlobalSettings | None):
    """Return the settings object whose Radarr config is fully configured, user first."""
    for s in (user_settings, global_settings):
        if s and all([s.radarr_url, s.radarr_token, s.radarr_root_folder, s.radarr_quality_profile]):
            return s
    return None


def _effective_sonarr(user_settings: UserSettings | None, global_settings: GlobalSettings | None):
    """Return the settings object whose Sonarr config is fully configured, user first."""
    for s in (user_settings, global_settings):
        if s and all([s.sonarr_url, s.sonarr_token, s.sonarr_root_folder, s.sonarr_quality_profile]):
            return s
    return None


def check_tmdb_key(api_key: str | None) -> bool:
    if api_key:
        return True
    return bool(getattr(tmdb.settings, "tmdb_api_key", None))


def _extract_movie_certification(data: dict, country: str = "US") -> str | None:
    for entry in data.get("release_dates", {}).get("results", []):
        if entry.get("iso_3166_1") == country:
            for rd in entry.get("release_dates", []):
                cert = rd.get("certification", "").strip()
                if cert:
                    return cert
    return None


def _extract_movie_release_dates(data: dict, country: str = "US") -> dict:
    results = data.get("release_dates", {}).get("results", [])
    us_entry = next((e for e in results if e.get("iso_3166_1") == country), None)
    digital = physical = None
    if us_entry:
        for rd in us_entry.get("release_dates", []):
            t = rd.get("type")
            d = (rd.get("release_date") or "")[:10] or None
            if t == 4 and not digital:
                digital = d
            elif t == 5 and not physical:
                physical = d
    return {"digital": digital, "physical": physical}


def _extract_show_content_rating(data: dict, country: str = "US") -> str | None:
    for entry in data.get("content_ratings", {}).get("results", []):
        if entry.get("iso_3166_1") == country:
            rating = entry.get("rating", "").strip()
            if rating:
                return rating
    return None


def format_media(media: Media) -> dict:
    cast = []
    raw_cast = (media.tmdb_data or {}).get("cast", [])
    for c in raw_cast:
        cast.append(
            {
                "tmdb_id": c.get("id"),
                "name": c.get("name"),
                "character": c.get("character"),
                "profile_path": tmdb.poster_url(c.get("profile_path"))
                if c.get("profile_path")
                else None,
            }
        )

    return {
        "id": media.id,
        "tmdb_id": media.tmdb_id,
        "type": media.media_type,
        "title": media.title,
        "original_title": media.original_title,
        "overview": media.overview,
        "poster_path": media.poster_path,
        "backdrop_path": media.backdrop_path,
        "release_date": media.release_date,
        "runtime": media.runtime,
        "tmdb_rating": media.tmdb_rating,
        "imdb_rating": (media.tmdb_data or {}).get("imdb_rating"),
        "tagline": media.tagline,
        "status": media.status,
        "season_number": media.season_number,
        "episode_number": media.episode_number,
        "show_title": media.show.title if media.show else None,
        "show_tmdb_id": media.show.tmdb_id if media.show else None,
        "show_tvdb_id": media.show.tvdb_id if media.show else None,
        "show_poster_path": media.show.poster_path if media.show else None,
        "show_backdrop_path": media.show.backdrop_path if media.show else None,
        "genres": (media.tmdb_data or {}).get("genres", []),
        "cast": cast,
        "collection": (media.tmdb_data or {}).get("collection"),
        "adult": media.adult,
    }
