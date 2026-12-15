"""Show, season and episode pages by TVDB id, and their refresh."""

import asyncio
from fastapi import Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, or_, and_

from models.events import WatchEvent
from models.collection import Collection, CollectionFile
from models.ratings import Rating

from db import get_db
from models.media import Media
from models.base import MediaType
from models.show import Show as ShowModel
from models.users import User, UserSettings
from models.episode_order import EpisodeOrderMapping
from routers.media import get_user_tmdb_key, check_tmdb_key, get_where_to_watch, _effective_sonarr, _get_global_settings, _shared_settings

from dependencies import get_current_user
from core import tvdb as tvdb_client
from core.episode_order import ensure_episode_order_mapping
from core.translations import (
    get_user_metadata_language,
)


from routers.shows._router import router

from routers.shows.common import (
    _enrich_tvdb_seasons,
    get_user_tvdb_key,
)

@router.get("/tvdb/{tvdb_id}")
async def get_tvdb_show(
    tvdb_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    api_key = await get_user_tvdb_key(db, current_user.id)
    if not api_key:
        raise HTTPException(status_code=400, detail="TVDB API key not configured")

    metadata_lang = await get_user_metadata_language(db, current_user.id)
    tvdb_lang = tvdb_client.tvdb_language(metadata_lang)

    try:
        raw = await tvdb_client.get_series(tvdb_id, api_key)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"TVDB fetch failed: {e}")

    show_data = tvdb_client.format_series(raw, language=tvdb_lang)
    cast = tvdb_client.format_cast(raw)

    series_tmdb_id = show_data.get("tmdb_id_cross")
    series_tmdb_id = int(series_tmdb_id) if series_tmdb_id else None
    show_result = await db.execute(
        select(ShowModel).where(
            or_(
                ShowModel.tvdb_id == tvdb_id,
                ShowModel.tmdb_id == series_tmdb_id,
            )
        )
    )
    show = show_result.scalar_one_or_none()

    mapping_result = await db.execute(
        select(EpisodeOrderMapping).where(
            EpisodeOrderMapping.series_tmdb_id == series_tmdb_id
        )
    ) if series_tmdb_id else None
    mappings = list(mapping_result.scalars().all()) if mapping_result else []
    tmdb_api_key = await get_user_tmdb_key(db, current_user.id)
    show_data["seasons"], tmdb_show = await _enrich_tvdb_seasons(
        show_data["seasons"],
        mappings,
        tvdb_api_key=api_key,
        tvdb_language=tvdb_lang,
        series_tmdb_id=series_tmdb_id,
        tmdb_api_key=tmdb_api_key,
        metadata_language=metadata_lang,
    )
    mapping_by_tmdb = {
        (mapping.tmdb_season_number, mapping.tmdb_episode_number): mapping
        for mapping in mappings
    }

    collected_positions: dict[int, set[int]] = {}
    watched_positions: dict[int, set[int]] = {}
    season_ratings: dict[int, float] = {}
    if show:
        local_eps_result = await db.execute(
            select(Media).where(
                Media.show_id == show.id,
                Media.media_type == MediaType.episode,
            )
        )
        local_eps = list(local_eps_result.scalars().all())
        local_media_ids = [episode.id for episode in local_eps]
        collected_ids: set[int] = set()
        watched_ids: set[int] = set()
        if local_media_ids:
            collected_result = await db.execute(
                select(Collection.media_id).where(
                    Collection.user_id == current_user.id,
                    Collection.media_id.in_(local_media_ids),
                )
            )
            watched_result = await db.execute(
                select(WatchEvent.media_id).where(
                    WatchEvent.user_id == current_user.id,
                    WatchEvent.media_id.in_(local_media_ids),
                )
            )
            collected_ids = {row[0] for row in collected_result.all()}
            watched_ids = {row[0] for row in watched_result.all()}

        for episode in local_eps:
            mapping = mapping_by_tmdb.get(
                (episode.season_number, episode.episode_number)
            )
            if mapping:
                target_season = mapping.tvdb_season_number
                target_episode = mapping.tvdb_episode_number
            else:
                # No mapping for this specific episode — fall back to its own
                # TMDB position rather than dropping it from the counts entirely.
                target_season = episode.season_number
                target_episode = episode.episode_number
            if target_season is None or target_episode is None:
                continue
            if episode.id in collected_ids:
                collected_positions.setdefault(target_season, set()).add(target_episode)
            if episode.id in watched_ids:
                watched_positions.setdefault(target_season, set()).add(target_episode)

        if series_tmdb_id:
            show_media_result = await db.execute(
                select(Media).where(
                    Media.tmdb_id == series_tmdb_id,
                    Media.media_type == MediaType.series,
                )
            )
            show_media = show_media_result.scalar_one_or_none()
            if show_media:
                rating_result = await db.execute(
                    select(Rating.season_number, Rating.rating).where(
                        Rating.user_id == current_user.id,
                        Rating.media_id == show_media.id,
                        Rating.episode_order == "tvdb",
                        Rating.season_number.isnot(None),
                    )
                )
                season_ratings = dict(rating_result.all())

    season_states: dict = {}
    season_ep_counts = {
        season["season_number"]: season.get("episode_count", 0)
        for season in show_data["seasons"]
    }
    for season_number_value in set(
        list(season_ep_counts)
        + list(collected_positions)
        + list(watched_positions)
    ):
        collected = len(collected_positions.get(season_number_value, set()))
        watched = len(watched_positions.get(season_number_value, set()))
        total = season_ep_counts.get(season_number_value, 0)
        effective_total = total if total > 0 else collected
        season_states[season_number_value] = {
            "in_library": collected > 0,
            "collection_pct": min(100, int((collected / effective_total) * 100)) if effective_total > 0 else 0,
            "watched": watched >= effective_total if effective_total > 0 else False,
            "watch_pct": min(100, int((watched / effective_total) * 100)) if effective_total > 0 else 0,
            "user_rating": season_ratings.get(season_number_value),
        }

    in_library = bool(season_states and any(v["in_library"] for v in season_states.values()))

    # Derive overall watched / collection_pct from season states (skip season 0 specials)
    lib_seasons = [v for sn, v in season_states.items() if sn != 0 and v["in_library"]]
    watched_overall = bool(lib_seasons) and all(v["watched"] for v in lib_seasons)
    total_pct = sum(v["collection_pct"] for sn, v in season_states.items() if sn != 0)
    non_special_seasons = len([sn for sn in season_states if sn != 0])
    collection_pct = int(total_pct / non_special_seasons) if non_special_seasons else 0
    total_watch_pct = sum(v["watch_pct"] for sn, v in season_states.items() if sn != 0)
    watch_pct = int(total_watch_pct / non_special_seasons) if non_special_seasons else 0

    # Sonarr state
    gs = _shared_settings(current_user, await _get_global_settings(db))
    settings_q = await db.execute(select(UserSettings).where(UserSettings.user_id == current_user.id))
    settings = settings_q.scalar_one_or_none()
    sonarr_cfg = _effective_sonarr(settings, gs)
    is_monitored = False
    request_enabled = sonarr_cfg is not None
    if sonarr_cfg:
        try:
            import httpx as _httpx
            from core.radarr import _base
            url = _base(sonarr_cfg.sonarr_url)
            async with _httpx.AsyncClient(timeout=5.0) as client:
                res = await client.get(
                    f"{url}/api/v3/series/lookup",
                    params={"apiKey": sonarr_cfg.sonarr_token, "term": f"tvdb:{tvdb_id}"},
                )
                if res.status_code == 200:
                    for entry in res.json():
                        if entry.get("id"):
                            is_monitored = True
                            break
        except Exception:
            pass

    where_to_watch = (
        await get_where_to_watch(
            db,
            current_user.id,
            series_tmdb_id,
            MediaType.series,
            show=show,
        )
        if show and series_tmdb_id
        else []
    )

    # Networks (name only; TVDB doesn't provide logos)
    networks = [{"id": None, "name": n.get("name"), "logo_path": None, "origin_country": None}
                for n in (raw.get("networks") or []) if n.get("name")]

    return {
        **show_data,
        "id": show.id if show else None,
        "tmdb_id": series_tmdb_id,
        "type": "series",
        "tagline": None,
        "tmdb_rating": tmdb_show.get("vote_average"),
        "imdb_id": show_data.get("imdb_id"),
        "tmdb_id_cross": show_data.get("tmdb_id_cross"),
        "episode_order": "tvdb",
        "adult": False,
        "in_library": in_library,
        "watched": watched_overall,
        "in_lists": [],
        "collection_pct": collection_pct,
        "watch_pct": watch_pct,
        "is_monitored": is_monitored,
        "request_enabled": request_enabled,
        "request_status": None,
        "user_rating": None,
        "season_states": season_states,
        "seasons": {},
        "seasons_meta": show_data["seasons"],
        "cast": cast,
        "networks": networks,
        "where_to_watch": where_to_watch,
    }


@router.get("/tvdb/{tvdb_id}/season/{season_number}")
async def get_tvdb_season(
    tvdb_id: int,
    season_number: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    api_key = await get_user_tvdb_key(db, current_user.id)
    if not api_key:
        raise HTTPException(status_code=400, detail="TVDB API key not configured")

    metadata_lang = await get_user_metadata_language(db, current_user.id)
    tvdb_lang = tvdb_client.tvdb_language(metadata_lang)

    try:
        raw_series, raw_episodes = await asyncio.gather(
            tvdb_client.get_series(tvdb_id, api_key),
            tvdb_client.get_series_episodes(tvdb_id, season_number, api_key, language=tvdb_lang),
        )
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"TVDB fetch failed: {e}")

    show_data = tvdb_client.format_series(raw_series, language=tvdb_lang)
    eps = [tvdb_client.format_episode(e) for e in raw_episodes]

    series_tmdb_id = show_data.get("tmdb_id_cross")
    series_tmdb_id = int(series_tmdb_id) if series_tmdb_id else None
    show_result = await db.execute(
        select(ShowModel).where(
            or_(
                ShowModel.tvdb_id == tvdb_id,
                ShowModel.tmdb_id == series_tmdb_id,
            )
        )
    )
    show = show_result.scalar_one_or_none()

    mapping_result = await db.execute(
        select(EpisodeOrderMapping).where(
            EpisodeOrderMapping.series_tmdb_id == series_tmdb_id,
            EpisodeOrderMapping.tvdb_season_number == season_number,
        )
    ) if series_tmdb_id else None
    mappings = list(mapping_result.scalars().all()) if mapping_result else []
    base_season_meta = next(
        (
            season
            for season in show_data["seasons"]
            if season["season_number"] == season_number
        ),
        {},
    )
    tmdb_api_key = await get_user_tmdb_key(db, current_user.id)
    enriched_seasons, _ = await _enrich_tvdb_seasons(
        [base_season_meta] if base_season_meta else [],
        mappings,
        tvdb_api_key=api_key,
        tvdb_language=tvdb_lang,
        series_tmdb_id=series_tmdb_id,
        tmdb_api_key=tmdb_api_key,
        metadata_language=metadata_lang,
    )
    season_meta = enriched_seasons[0] if enriched_seasons else base_season_meta
    show_data["seasons"] = [
        season_meta if season["season_number"] == season_number else season
        for season in show_data["seasons"]
    ]
    mapping_by_tvdb_id = {mapping.tvdb_id: mapping for mapping in mappings}
    mapping_by_position = {
        (mapping.tvdb_season_number, mapping.tvdb_episode_number): mapping
        for mapping in mappings
    }

    local_ep_map: dict[tuple[int, int], Media] = {}
    if show:
        ep_result = await db.execute(
            select(Media).where(
                Media.show_id == show.id,
                Media.media_type == MediaType.episode,
            )
        )
        local_eps = list(ep_result.scalars().all())
        local_ep_map = {
            (episode.season_number, episode.episode_number): episode
            for episode in local_eps
            if episode.season_number is not None and episode.episode_number is not None
        }

    mapped_rows: list[tuple[dict, EpisodeOrderMapping | None, Media | None]] = []
    for episode in eps:
        mapping = mapping_by_tvdb_id.get(episode.get("tvdb_id"))
        if not mapping:
            mapping = mapping_by_position.get(
                (season_number, episode.get("episode_number"))
            )
        if mapping:
            local_episode = local_ep_map.get(
                (mapping.tmdb_season_number, mapping.tmdb_episode_number)
            )
        else:
            # No mapping for this specific TVDB episode — fall back to matching
            # by raw position rather than reporting it as missing from the library.
            local_episode = local_ep_map.get(
                (season_number, episode.get("episode_number"))
            )
        mapped_rows.append((episode, mapping, local_episode))

    local_media_ids = list({
        local_episode.id
        for _, _, local_episode in mapped_rows
        if local_episode
    })
    watched_ep_ids: set[int] = set()
    collected_ep_ids: set[int] = set()
    episode_ratings: dict[int, float] = {}
    if local_media_ids:
        watched_q = await db.execute(
            select(WatchEvent.media_id)
            .where(
                WatchEvent.user_id == current_user.id,
                WatchEvent.media_id.in_(local_media_ids),
            )
            .distinct()
        )
        watched_ep_ids = {row[0] for row in watched_q.all()}
        collected_q = await db.execute(
            select(Collection.media_id)
            .where(
                Collection.user_id == current_user.id,
                Collection.media_id.in_(local_media_ids),
            )
            .distinct()
        )
        collected_ep_ids = {row[0] for row in collected_q.all()}
        episode_ratings_q = await db.execute(
            select(Rating.media_id, Rating.rating).where(
                Rating.user_id == current_user.id,
                Rating.media_id.in_(local_media_ids),
                Rating.season_number.is_(None),
            )
        )
        episode_ratings = dict(episode_ratings_q.all())

    season_user_rating = None
    if series_tmdb_id:
        show_media_result = await db.execute(
            select(Media).where(
                Media.tmdb_id == series_tmdb_id,
                Media.media_type == MediaType.series,
            )
        )
        show_media = show_media_result.scalar_one_or_none()
        if show_media:
            season_rating_result = await db.execute(
                select(Rating.rating).where(
                    Rating.user_id == current_user.id,
                    Rating.media_id == show_media.id,
                    Rating.season_number == season_number,
                    Rating.episode_order == "tvdb",
                )
            )
            season_user_rating = season_rating_result.scalar_one_or_none()

    enriched_eps = []
    for episode, mapping, local_episode in mapped_rows:
        enriched_eps.append({
            **episode,
            "id": local_episode.id if local_episode else None,
            "tmdb_id": mapping.tmdb_episode_id if mapping else (
                local_episode.tmdb_id if local_episode else None
            ),
            "show_tmdb_id": series_tmdb_id,
            "tmdb_season_number": mapping.tmdb_season_number if mapping else season_number,
            "tmdb_episode_number": mapping.tmdb_episode_number if mapping else episode.get("episode_number"),
            "in_library": local_episode.id in collected_ep_ids if local_episode else False,
            "watched": local_episode.id in watched_ep_ids if local_episode else False,
            "user_rating": episode_ratings.get(local_episode.id) if local_episode else None,
            "in_lists": [],
        })

    total_eps = len(eps)
    season_in_library = bool(collected_ep_ids)
    season_collection_pct = min(100, int((len(collected_ep_ids) / total_eps) * 100)) if total_eps else 0
    season_watched = total_eps > 0 and len(watched_ep_ids) >= total_eps
    season_watch_pct = min(100, int((len(watched_ep_ids) / total_eps) * 100)) if total_eps else 0

    return {
        "tvdb_id": tvdb_id,
        "season_number": season_number,
        "name": season_meta.get("name") or f"Season {season_number}",
        "overview": season_meta.get("overview"),
        "tmdb_rating": season_meta.get("tmdb_rating"),
        "poster_path": season_meta.get("poster_path"),
        "backdrop_path": show_data["backdrop_path"],
        "air_date": season_meta.get("air_date"),
        "episodes": enriched_eps,
        "season_in_library": season_in_library,
        "season_watched": season_watched,
        "season_watch_pct": season_watch_pct,
        "season_collection_pct": season_collection_pct,
        "season_user_rating": season_user_rating,
        "show_in_library": show is not None,
        "show": {
            "id": show.id if show else None,
            "tvdb_id": tvdb_id,
            "tmdb_id": series_tmdb_id,
            "episode_order": "tvdb",
            "title": show_data["title"],
            "poster_path": show_data["poster_path"],
            "backdrop_path": show_data["backdrop_path"],
            "seasons_meta": show_data["seasons"],
        },
    }


@router.get("/tvdb/{tvdb_id}/season/{season_number}/episode/{episode_number}")
async def get_tvdb_episode(
    tvdb_id: int,
    season_number: int,
    episode_number: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    api_key = await get_user_tvdb_key(db, current_user.id)
    if not api_key:
        raise HTTPException(status_code=400, detail="TVDB API key not configured")

    metadata_lang = await get_user_metadata_language(db, current_user.id)
    tvdb_lang = tvdb_client.tvdb_language(metadata_lang)

    try:
        raw_series, raw_episodes = await asyncio.gather(
            tvdb_client.get_series(tvdb_id, api_key),
            tvdb_client.get_series_episodes(tvdb_id, season_number, api_key, language=tvdb_lang),
        )
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"TVDB fetch failed: {e}")

    show_data = tvdb_client.format_series(raw_series, language=tvdb_lang)
    eps = [tvdb_client.format_episode(e) for e in raw_episodes]
    ep_data = next((e for e in eps if e.get("episode_number") == episode_number), None)
    if not ep_data:
        raise HTTPException(status_code=404, detail="Episode not found")

    series_tmdb_id = show_data.get("tmdb_id_cross")
    series_tmdb_id = int(series_tmdb_id) if series_tmdb_id else None
    show_result = await db.execute(
        select(ShowModel).where(
            or_(
                ShowModel.tvdb_id == tvdb_id,
                ShowModel.tmdb_id == series_tmdb_id,
            )
        )
    )
    show = show_result.scalar_one_or_none()
    mapping_result = await db.execute(
        select(EpisodeOrderMapping).where(
            EpisodeOrderMapping.series_tmdb_id == series_tmdb_id,
            or_(
                EpisodeOrderMapping.tvdb_id == ep_data.get("tvdb_id"),
                and_(
                    EpisodeOrderMapping.tvdb_season_number == season_number,
                    EpisodeOrderMapping.tvdb_episode_number == episode_number,
                ),
            ),
        )
    ) if series_tmdb_id else None
    mapping = mapping_result.scalars().first() if mapping_result else None
    canonical_season = mapping.tmdb_season_number if mapping else season_number
    canonical_episode = mapping.tmdb_episode_number if mapping else episode_number

    in_library = False
    watched = False
    user_rating = None
    local_ep_id = None
    local_ep = None
    library_info = None
    play_count = 0

    if show:
        local_ep_q = await db.execute(
            select(Media).where(
                Media.show_id == show.id,
                Media.media_type == MediaType.episode,
                Media.season_number == canonical_season,
                Media.episode_number == canonical_episode,
            )
        )
        local_ep = local_ep_q.scalars().first()
        if local_ep:
            local_ep_id = local_ep.id
            coll_q = await db.execute(
                select(func.count()).select_from(Collection).where(
                    Collection.media_id == local_ep.id,
                    Collection.user_id == current_user.id,
                )
            )
            in_library = coll_q.scalar_one() > 0
            watched_q = await db.execute(
                select(func.count()).select_from(WatchEvent).where(
                    WatchEvent.media_id == local_ep.id,
                    WatchEvent.user_id == current_user.id,
                )
            )
            play_count = watched_q.scalar_one()
            watched = play_count > 0
            rating_q = await db.execute(
                select(Rating.rating).where(
                    Rating.media_id == local_ep.id,
                    Rating.user_id == current_user.id,
                    Rating.season_number.is_(None),
                )
            )
            user_rating = rating_q.scalar_one_or_none()

            if in_library:
                coll_file_q = await db.execute(
                    select(CollectionFile)
                    .join(Collection, Collection.id == CollectionFile.collection_id)
                    .where(
                        Collection.media_id == local_ep.id,
                        Collection.user_id == current_user.id,
                    )
                    .order_by(CollectionFile.added_at.desc())
                )
                coll_file = coll_file_q.scalars().first()
                if coll_file:
                    library_info = {
                        "resolution": coll_file.resolution,
                        "video_codec": coll_file.video_codec,
                        "audio_codec": coll_file.audio_codec,
                        "audio_channels": coll_file.audio_channels,
                        "audio_languages": coll_file.audio_languages,
                        "subtitle_languages": coll_file.subtitle_languages,
                    }

    cast = tvdb_client.format_cast(raw_series)
    season_meta = next((s for s in show_data["seasons"] if s["season_number"] == season_number), {})

    return {
        **ep_data,
        "id": local_ep_id,
        "tmdb_id": mapping.tmdb_episode_id if mapping else (
            local_ep.tmdb_id if local_ep else None
        ),
        "show_tmdb_id": series_tmdb_id,
        "tmdb_season_number": canonical_season,
        "tmdb_episode_number": canonical_episode,
        "in_library": in_library,
        "watched": watched,
        "user_rating": user_rating,
        "play_count": play_count,
        "in_lists": [],
        "library": library_info,
        "cast": cast,
        "episodes": [{"episode_number": e["episode_number"], "name": e["name"]} for e in eps],
        "show": {
            "id": show.id if show else None,
            "tvdb_id": tvdb_id,
            "tmdb_id": series_tmdb_id,
            "episode_order": "tvdb",
            "title": show_data["title"],
            "poster_path": show_data["poster_path"],
            "backdrop_path": show_data["backdrop_path"],
        },
        "season": {
            "name": season_meta.get("name") or f"Season {season_number}",
            "season_number": season_number,
            "poster_path": season_meta.get("poster_path"),
        },
    }


@router.post("/tvdb/{tvdb_id}/refresh")
async def refresh_tvdb_show_metadata(
    tvdb_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    api_key = await get_user_tvdb_key(db, current_user.id)
    if not api_key:
        raise HTTPException(status_code=400, detail="TVDB API key not configured")

    show_result = await db.execute(select(ShowModel).where(ShowModel.tvdb_id == tvdb_id))
    show = show_result.scalar_one_or_none()
    if not show:
        raise HTTPException(status_code=404, detail="Show not found in local library")

    try:
        raw = await tvdb_client.get_series(tvdb_id, api_key)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"TVDB fetch failed: {e}")

    if show.tmdb_id:
        tmdb_api_key = await get_user_tmdb_key(db, current_user.id)
        if not check_tmdb_key(tmdb_api_key):
            raise HTTPException(status_code=400, detail="TMDB API key not configured")
        try:
            mapping = await ensure_episode_order_mapping(
                db,
                show.tmdb_id,
                tmdb_api_key,
                api_key,
                force=True,
            )
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Episode mapping failed: {exc}")
        await db.commit()
        return {
            "message": "Episode mapping refreshed successfully",
            "mapping": mapping,
        }

    show_fmt = tvdb_client.format_series(raw)
    show.title = show_fmt["title"] or show.title
    show.original_title = show_fmt.get("original_title")
    show.overview = show_fmt.get("overview")
    show.poster_path = show_fmt.get("poster_path")
    show.backdrop_path = show_fmt.get("backdrop_path")
    show.status = show_fmt.get("status")
    show.first_air_date = show_fmt.get("first_air_date")
    show.last_air_date = show_fmt.get("last_air_date")
    show.tmdb_data = {
        **(show.tmdb_data or {}),
        "seasons": show_fmt.get("seasons", []),
        "genres": show_fmt.get("genres", []),
        "source": "tvdb",
    }
    await db.commit()
    return {"message": "Metadata refreshed successfully"}
