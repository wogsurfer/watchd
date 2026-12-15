"""The show page and its recommendations."""

import asyncio
from fastapi import Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, case, and_
from sqlalchemy.orm import aliased

from models.events import WatchEvent
from models.collection import Collection
from models.ratings import Rating

from db import get_db
from models.media import Media
from models.base import MediaType
from models.show import Show as ShowModel
from models.users import User
from routers.media import format_media, get_user_tmdb_key, check_tmdb_key, enrich_with_state, _extract_show_content_rating, get_where_to_watch

from dependencies import get_current_user
from core import source_work
from core import tmdb
from core import tvdb as tvdb_client
from core.episode_order import get_episode_order
from core.translations import (
    get_user_metadata_language,
    get_media_translations,
    upsert_show_translation,
    apply_media_translations,
)


from routers.shows._router import router

from routers.shows.common import (
    _format_show_crew,
    _show_cast,
    format_show,
    get_user_tvdb_key,
)

@router.get("/{series_tmdb_id}")
async def get_show(
    series_tmdb_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    # 1. Try to find locally
    show_result = await db.execute(
        select(ShowModel).where(ShowModel.tmdb_id == series_tmdb_id)
    )
    show = show_result.scalar_one_or_none()
    order_preference = await get_episode_order(db, current_user.id, series_tmdb_id)
    # Your discs of the series (its season sets), for "On disc".
    from core.physical import title_discs
    discs = await title_discs(db, current_user.id, series_tmdb_id, "tv")
    selected_episode_order = order_preference.episode_order if order_preference else "tmdb"

    if show:
        # Fetch local episodes
        episodes_result = await db.execute(
            select(Media)
            .where(Media.media_type == MediaType.episode)
            .where(Media.show_id == show.id)
            .order_by(Media.season_number.asc(), Media.episode_number.asc())
        )
        episodes = episodes_result.scalars().all()

        seasons_meta = {
            s["season_number"]: s for s in (show.tmdb_data or {}).get("seasons", [])
        }

        seasons: dict = {}
        for ep in episodes:
            s_num = ep.season_number or 0
            season_poster = (
                seasons_meta.get(s_num, {}).get("poster_path") or show.poster_path
            )
            ep_formatted = format_media(ep)
            ep_formatted["poster_path"] = ep.poster_path or season_poster
            seasons.setdefault(s_num, []).append(ep_formatted)

        # Fetch networks + recommendations from TMDB if key is available
        networks = []
        recommendations = []
        cast = []
        awards = []
        tmdb_extra: dict | None = None
        api_key = await get_user_tmdb_key(db, current_user.id)
        tvdb_api_key = await get_user_tvdb_key(db, current_user.id)
        metadata_lang = await get_user_metadata_language(db, current_user.id)
        tmdb_show_task = (
            asyncio.create_task(
                tmdb.get_show(
                    series_tmdb_id,
                    api_key=api_key,
                    language=metadata_lang,
                )
            )
            if check_tmdb_key(api_key)
            else None
        )

        tvdb_genres = []
        if tvdb_api_key and show.tvdb_id:
            try:
                tvdb_raw = await tvdb_client.get_series(
                    show.tvdb_id,
                    tvdb_api_key,
                )
                tvdb_formatted = tvdb_client.format_series(
                    tvdb_raw,
                    language=tvdb_client.tvdb_language(metadata_lang),
                )
                tvdb_genres = [
                    g
                    for g in tvdb_formatted.get("genres", [])
                    if g.lower() not in {"family", "kids", "children"}
                ]
            except Exception as e:
                print(f"TVDB genre fetch failed for {show.tvdb_id}: {e}")

        if check_tmdb_key(api_key):
            try:
                tmdb_extra = await tmdb_show_task

                production_countries = [
                    {
                        "iso_3166_1": c.get("iso_3166_1"),
                        "name": c.get("name"),
                    }
                    for c in tmdb_extra.get("production_countries", [])
                ]

                
                networks = [
                    {
                        "id": n["id"],
                        "name": n["name"],
                        "logo_path": tmdb.poster_url(n.get("logo_path"), size="w500")
                        if n.get("logo_path")
                        else None,
                        "origin_country": n.get("origin_country"),
                    }
                    for n in tmdb_extra.get("networks", [])
                ]
                recommendations = [
                    {
                        "id": None,
                        "tmdb_id": r["id"],
                        "type": "series",
                        "title": r.get("name") or r.get("title"),
                        "original_title": r.get("original_name")
                        or r.get("original_title"),
                        "overview": r.get("overview"),
                        "poster_path": tmdb.poster_url(r.get("poster_path")),
                        "backdrop_path": tmdb.poster_url(
                            r.get("backdrop_path"), size="w1280"
                        ),
                        "release_date": r.get("first_air_date")
                        or r.get("release_date"),
                        "tmdb_rating": r.get("vote_average"),
                        "adult": r.get("adult", False),
                    }
                    for r in tmdb_extra.get("recommendations", {}).get("results", [])[
                        :12
                    ]
                ]
                await enrich_with_state(db, current_user.id, recommendations)

                cast, guest_stars = await _show_cast(show, tmdb_extra, api_key, db)

                if metadata_lang:
                    try:
                        await upsert_show_translation(
                            db, show.id, metadata_lang,
                            tmdb_extra.get("name"),
                            tmdb_extra.get("overview"),
                            tmdb_extra.get("tagline"),
                            tmdb_extra.get("poster_path"),
                        )
                        await db.commit()
                    except Exception:
                        pass
            except Exception:
                pass

        state_item: dict = {"tmdb_id": series_tmdb_id, "type": "series"}
        # Pass last_episode_to_air from the already-fetched tmdb_extra so enrich_with_state
        # doesn't make a redundant second TMDB call for the same data.
        if tmdb_extra and tmdb_extra.get("last_episode_to_air"):
            state_item["_last_episode_to_air"] = tmdb_extra["last_episode_to_air"]
        await enrich_with_state(db, current_user.id, [state_item])

        # --- Per-season states ---
        season_states: dict = {}

        # Collected and watched episode counts per season in one query
        coll_a  = aliased(Collection)
        watch_a = aliased(WatchEvent)
        season_stats_q = await db.execute(
            select(
                Media.season_number,
                func.count(func.distinct(
                    case((coll_a.id.isnot(None), Media.episode_number), else_=None)
                )).label("collected"),
                func.count(func.distinct(
                    case((watch_a.id.isnot(None), Media.episode_number), else_=None)
                )).label("watched"),
            )
            .outerjoin(coll_a, and_(coll_a.media_id == Media.id, coll_a.user_id == current_user.id))
            .outerjoin(watch_a, and_(watch_a.media_id == Media.id, watch_a.user_id == current_user.id))
            .where(
                Media.show_id == show.id,
                Media.media_type == MediaType.episode,
                Media.season_number.isnot(None),
                Media.episode_number.isnot(None),
            )
            .group_by(Media.season_number)
        )
        coll_per_season: dict = {}
        watched_per_season: dict = {}
        for sn, collected, watched in season_stats_q.all():
            coll_per_season[sn] = collected
            watched_per_season[sn] = watched

        # Season user ratings (stored against the show's Media row with season_number)
        show_media_q = await db.execute(
            select(Media).where(Media.tmdb_id == series_tmdb_id, Media.media_type == MediaType.series)
        )
        show_media = show_media_q.scalar_one_or_none()

        # Show-level user rating
        show_user_rating = None
        if show_media:
            rating_q = await db.execute(
                select(Rating.rating)
                .where(
                    Rating.media_id == show_media.id,
                    Rating.user_id == current_user.id,
                    Rating.season_number.is_(None),
                    Rating.episode_order.is_(None),
                )
            )
            show_user_rating = rating_q.scalar_one_or_none()

        if show_media and not show_media.adult and (tmdb_extra or {}).get("adult", False):
            show_media.adult = True
            await db.commit()
        season_ratings: dict = {}
        if show_media:
            ratings_q = await db.execute(
                select(Rating.season_number, func.max(Rating.rating))
                .where(
                    Rating.media_id == show_media.id,
                    Rating.user_id == current_user.id,
                    Rating.season_number.isnot(None),
                    Rating.episode_order.is_(None),
                )
                .group_by(Rating.season_number)
            )
            season_ratings = dict(ratings_q.all())

        # Episode counts per season from stored TMDB metadata
        season_ep_counts: dict = {
            s["season_number"]: s.get("episode_count", 0)
            for s in (show.tmdb_data or {}).get("seasons", [])
        }

        # For shows that are still airing, adjust the counts to only include aired episodes
        last_ep = (tmdb_extra or show.tmdb_data or {}).get("last_episode_to_air")
        if last_ep:
            last_sn = last_ep.get("season_number")
            last_en = last_ep.get("episode_number")
            if last_sn in season_ep_counts:
                # Capped at the last aired episode number for the current season
                season_ep_counts[last_sn] = last_en
            # Future seasons have 0 aired episodes
            for sn in season_ep_counts:
                if sn > last_sn:
                    season_ep_counts[sn] = 0

        # Seasons you own on disc are fully collected.
        from core.physical import season_discs
        owned_on_disc = await season_discs(db, current_user.id, series_tmdb_id)

        # Build season states for all known seasons
        for sn in set(list(coll_per_season.keys()) + list(season_ep_counts.keys())):
            collected = coll_per_season.get(sn, 0)
            watched = watched_per_season.get(sn, 0)
            total = season_ep_counts.get(sn, 0)
            if sn in owned_on_disc:
                collected = max(collected, total)
            
            # Use distinct (season, episode) from user's collection for calculation
            # to be consistent with how total is calculated (unique episodes in season).
            season_states[sn] = {
                # The disc holding this season, when you own it.
                "disc_id": owned_on_disc.get(sn),
                "in_library": collected > 0,
                "collection_pct": min(100, int((collected / total) * 100)) if total > 0 else 0,
                "watched": watched >= total if total > 0 else False,
                # Rounded down, and never 0% or 100% while partly watched.
                "watch_pct": (
                    max(1, min(99, watched * 100 // total)) if 0 < watched < total
                    else min(100, watched * 100 // total) if total > 0
                    else 0
                ),
                "watched_count": min(watched, total) if total > 0 else watched,
                "episode_count": total,  # aired so far
                "user_rating": season_ratings.get(sn),
            }

        # Enhance seasons_meta with live TMDB data (id, rating, overview, air_date)
        tmdb_season_map: dict = {}
        if tmdb_extra:
            tmdb_season_map = {s["season_number"]: s for s in tmdb_extra.get("seasons", [])}
        base_seasons_meta = (show.tmdb_data or {}).get("seasons", [])
        enhanced_seasons_meta = [
            {
                **s,
                "tmdb_season_id": tmdb_season_map.get(s["season_number"], {}).get("id"),
                "tmdb_rating": tmdb_season_map.get(s["season_number"], {}).get("vote_average"),
                # Prefer live TMDB (translated) overview; fall back to DB value
                "overview": tmdb_season_map.get(s["season_number"], {}).get("overview") or s.get("overview"),
                "air_date": s.get("air_date") or tmdb_season_map.get(s["season_number"], {}).get("air_date"),
            }
            for s in base_seasons_meta
        ]

        where_to_watch = await get_where_to_watch(
            db, current_user.id, series_tmdb_id, MediaType.series, show=show, tmdb_key=api_key
        )

        # Overlay episode translations for the seasons dict
        if metadata_lang:
            all_ep_ids = [ep["id"] for ep_list in seasons.values() for ep in ep_list if ep.get("id")]
            if all_ep_ids:
                ep_trans = await get_media_translations(db, all_ep_ids, metadata_lang)
                for ep_list in seasons.values():
                    apply_media_translations(ep_list, ep_trans)


        # First and last time the user watched this show
        watch_dates_q = await db.execute(
            select(
                func.min(WatchEvent.watched_at),
                func.max(WatchEvent.watched_at),
            )
            .join(Media, Media.id == WatchEvent.media_id)
            .join(ShowModel, ShowModel.id == Media.show_id)
            .where(
                WatchEvent.user_id == current_user.id,
                WatchEvent.completed.is_(True),
                ShowModel.tmdb_id == series_tmdb_id,
                Media.media_type == MediaType.episode,
                Media.season_number.isnot(None),
                Media.episode_number.isnot(None),
            )
        )
        watch_start_date, watch_end_date = watch_dates_q.one()

        watch_sources_q = await db.execute(
            select(WatchEvent.watch_source)
            .join(Media, Media.id == WatchEvent.media_id)
            .join(ShowModel, ShowModel.id == Media.show_id)
            .where(
                WatchEvent.user_id == current_user.id,
                WatchEvent.completed.is_(True),
                ShowModel.tmdb_id == series_tmdb_id,
                Media.media_type == MediaType.episode,
                WatchEvent.watched_at.isnot(None),
                WatchEvent.watch_source.isnot(None),
            )
            .distinct()
            .order_by(WatchEvent.watch_source.asc())
        )

        watch_sources = [
            source for source in watch_sources_q.scalars().all()
            if source
        ]


        show_dict = format_show(show)

        # Most shows have no IMDb rating stored yet: look it up once and keep it.
        imdb_id = (show.tmdb_data or {}).get("external_ids", {}).get("imdb_id")
        if show_dict.get("imdb_rating") is None and imdb_id:
            rating = await tmdb.get_imdb_rating(imdb_id)
            if rating:
                show.tmdb_data = {**(show.tmdb_data or {}), "imdb_rating": rating}
                await db.commit()
                show_dict["imdb_rating"] = rating

        if tvdb_genres:
            show_dict["genres"] = tvdb_genres
        if metadata_lang and tmdb_extra:
            for field, tmdb_key in [("title", "name"), ("overview", "overview"), ("tagline", "tagline")]:
                val = tmdb_extra.get(tmdb_key)
                if val:
                    show_dict[field] = val

        return {
            "discs": discs,
            **show_dict,
            "episode_order": selected_episode_order,
            "tvdb_id": (
                (order_preference.tvdb_id if order_preference else None)
                or show.tvdb_id
                or (tmdb_extra or show.tmdb_data or {}).get("external_ids", {}).get("tvdb_id")
            ),
            "seasons_meta": enhanced_seasons_meta,
            "original_language": (show.tmdb_data or {}).get("original_language") or (tmdb_extra or {}).get("original_language"),
            "first_air_date": (tmdb_extra or show.tmdb_data or {}).get("first_air_date"),
            "last_air_date": (tmdb_extra or show.tmdb_data or {}).get("last_air_date"),
            "production_countries": (tmdb_extra or show.tmdb_data or {}).get("production_countries", []),
            "production_companies": [
    {
                    "id": c.get("id"),
                    "name": c.get("name"),
                    "logo_path": tmdb.poster_url(c.get("logo_path"), size="w500")
                    if c.get("logo_path")
                    else None,
                }
                for c in (tmdb_extra or show.tmdb_data or {}).get("production_companies", [])
            ],
            "age_rating": _extract_show_content_rating(tmdb_extra) if tmdb_extra else None,
            "imdb_id": (tmdb_extra or show.tmdb_data or {}).get("external_ids", {}).get("imdb_id"),
            "adult": (tmdb_extra or show.tmdb_data or {}).get("adult", False),
            "in_library": state_item.get("collection_pct", 0) > 0 if state_item else False,
            "watched": state_item.get("watched", False) if state_item else False,
            "watch_start_date": watch_start_date.isoformat() if watch_start_date else None,
            "watch_end_date": watch_end_date.isoformat() if watch_end_date else None,
            "watch_sources": watch_sources,
            "in_lists": state_item.get("in_lists", []),
            "collection_pct": state_item.get("collection_pct", 0),
            "watch_pct": state_item.get("watch_pct", 0),
            "is_monitored": state_item.get("is_monitored", False),
            "request_enabled": state_item.get("request_enabled", False),
            "request_status": state_item.get("request_status"),
            "user_rating": state_item.get("user_rating"),
            "season_states": season_states,
            "seasons": {f"season_{k}": v for k, v in sorted(seasons.items())},
            "created_by": [
                {"tmdb_id": c["id"], "name": c["name"], "profile_path": tmdb.poster_url(c.get("profile_path"), size="w185")}
                for c in (tmdb_extra or show.tmdb_data or {}).get("created_by", [])
            ],
            "crew": await source_work.with_source_credits(
                _format_show_crew(tmdb_extra or show.tmdb_data or {}), "tv", series_tmdb_id,
                await get_user_tmdb_key(db, current_user.id), cast,
            ),
            "cast": cast,
            "guest_stars": guest_stars,
            "awards": awards,
            "networks": networks,
            "where_to_watch": where_to_watch,
        }

    # 2. If not local, fetch from TMDB
    api_key = await get_user_tmdb_key(db, current_user.id)
    if not check_tmdb_key(api_key):
        raise HTTPException(
            status_code=404, detail="Show not found and TMDB key not configured"
        )

    try:
        data = await tmdb.get_show(series_tmdb_id, api_key=api_key)

        cast, guest_stars = await _show_cast(None, data, api_key, db)

        networks = [
            {
                "id": n["id"],
                "name": n["name"],
                "logo_path": tmdb.poster_url(n.get("logo_path"), size="w500")
                if n.get("logo_path")
                else None,
                "origin_country": n.get("origin_country"),
            }
            for n in data.get("networks", [])
        ]

        state_item_tmdb: dict = {"tmdb_id": series_tmdb_id, "type": "series"}
        await enrich_with_state(db, current_user.id, [state_item_tmdb])

        where_to_watch = await get_where_to_watch(
            db, current_user.id, series_tmdb_id, MediaType.series, tmdb_key=api_key
        )

        return {
            "discs": discs,
            "id": None,
            "tmdb_id": series_tmdb_id,
            "episode_order": selected_episode_order,
            "tvdb_id": (
                (order_preference.tvdb_id if order_preference else None)
                or data.get("external_ids", {}).get("tvdb_id")
            ),
            "title": data.get("name"),
            "original_title": data.get("original_name"),
            "overview": data.get("overview"),
            "poster_path": tmdb.poster_url(data.get("poster_path")),
            "backdrop_path": tmdb.poster_url(data.get("backdrop_path"), size="w1280"),
            "tmdb_rating": data.get("vote_average"),
            "status": data.get("status"),
            "tagline": data.get("tagline"),
            "first_air_date": data.get("first_air_date"),
            "last_air_date": data.get("last_air_date"),
            "production_countries": data.get("production_countries", []),
            "genres": [g["name"] for g in data.get("genres", [])],
            "original_language": data.get("original_language"),
            "age_rating": _extract_show_content_rating(data),
            "imdb_id": data.get("external_ids", {}).get("imdb_id"),
            "adult": data.get("adult", False),
            "in_library": state_item_tmdb.get("collection_pct", 0) > 0,
            "watched": state_item_tmdb.get("watched", False),
            "in_lists": state_item_tmdb.get("in_lists", []),
            "collection_pct": state_item_tmdb.get("collection_pct", 0),
            "is_monitored": state_item_tmdb.get("is_monitored", False),
            "request_enabled": state_item_tmdb.get("request_enabled", False),
            "request_status": state_item_tmdb.get("request_status"),
            "user_rating": state_item_tmdb.get("user_rating"),
            "created_by": [
                {"tmdb_id": c["id"], "name": c["name"], "profile_path": tmdb.poster_url(c.get("profile_path"), size="w185")}
                for c in data.get("created_by", [])
            ],
            "crew": await source_work.with_source_credits(_format_show_crew(data), "tv", series_tmdb_id, api_key, cast),
            "cast": cast,
            "guest_stars": guest_stars,
            "networks": networks,
            "seasons_meta": [
                {
                    "season_number": s["season_number"],
                    "poster_path": tmdb.poster_url(s.get("poster_path")),
                    "episode_count": s["episode_count"],
                    "name": s["name"],
                    "air_date": s.get("air_date"),
                    "overview": s.get("overview"),
                    "tmdb_rating": s.get("vote_average"),
                }
                for s in data.get("seasons", [])
            ],
            "seasons": {},
            "season_states": {},
            "where_to_watch": where_to_watch,
        }
    except Exception as e:
        raise HTTPException(status_code=404, detail=f"TMDB Show not found: {e}")


@router.get("/{series_tmdb_id}/recommendations")
async def get_show_recommendations(
    series_tmdb_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Fetch series recommendations from TMDB and enrich with state."""
    tmdb_key = await get_user_tmdb_key(db, current_user.id)
    if not check_tmdb_key(tmdb_key):
        return {"results": []}

    try:
        data = await tmdb.get_show(series_tmdb_id, api_key=tmdb_key)
        recs_raw = data.get("recommendations", {}).get("results", [])[:12]
        recommendations = [
            {
                "id": None,
                "tmdb_id": r["id"],
                "type": "series",
                "title": r.get("name") or r.get("title"),
                "original_title": r.get("original_name") or r.get("original_title"),
                "overview": r.get("overview"),
                "poster_path": tmdb.poster_url(r.get("poster_path")),
                "backdrop_path": tmdb.poster_url(r.get("backdrop_path"), size="w1280"),
                "release_date": r.get("first_air_date") or r.get("release_date"),
                "tmdb_rating": r.get("vote_average"),
            }
            for r in recs_raw
        ]
        await enrich_with_state(db, current_user.id, recommendations)
        return {"results": recommendations}
    except Exception:
        return {"results": []}
