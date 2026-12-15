"""Season and episode pages."""

from datetime import date
from fastapi import Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, or_

from models.events import WatchEvent
from models.collection import Collection, CollectionFile
from models.ratings import Rating
from models.lists import List as UserList, ListItem

from db import get_db
from models.media import Media
from models.base import MediaType
from models.show import Show as ShowModel
from models.users import User
from routers.media import format_media, get_user_tmdb_key, check_tmdb_key, enrich_with_state

from dependencies import get_current_user
from core.episode_badges import last_season, season_badges
from core import tmdb
from core import tvdb as tvdb_client
from core.translations import (
    get_user_metadata_language,
    upsert_media_translation,
)


from routers.shows._router import router

from routers.shows.common import (
    build_show_info,
    format_show,
    get_user_tvdb_key,
)

@router.get("/{series_tmdb_id}/season/{season_number}")
async def get_show_season(
    series_tmdb_id: int,
    season_number: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    # 1. Try to find show and local episodes for this season
    show_result = await db.execute(
        select(ShowModel).where(ShowModel.tmdb_id == series_tmdb_id)
    )
    show = show_result.scalar_one_or_none()

    local_episodes = []
    if show:
        ep_result = await db.execute(
            select(Media)
            .where(Media.media_type == MediaType.episode)
            .where(Media.show_id == show.id)
            .where(Media.season_number == season_number)
            .order_by(Media.episode_number.asc())
        )
        local_episodes = ep_result.scalars().all()

    # 2. Always fetch full season data from TMDB for consistent metadata
    api_key = await get_user_tmdb_key(db, current_user.id)
    metadata_lang = await get_user_metadata_language(db, current_user.id)

    season_owned_on_disc = False
    season_disc_id = None
    try:
        if check_tmdb_key(api_key):
            import asyncio

            # Fetch season and show info (if not local) in parallel
            if not show:
                tmdb_data, tmdb_show_data = await asyncio.gather(
                    tmdb.get_season(series_tmdb_id, season_number, api_key=api_key, language=metadata_lang),
                    tmdb.get_show(series_tmdb_id, api_key=api_key, language=metadata_lang),
                )
                show_info = {
                    "id": None,
                    "tmdb_id": series_tmdb_id,
                    "title": tmdb_show_data.get("name"),
                    "poster_path": tmdb.poster_url(tmdb_show_data.get("poster_path")),
                    "backdrop_path": tmdb.poster_url(
                        tmdb_show_data.get("backdrop_path"), size="w1280"
                    ),
                    "networks": tmdb_show_data.get("networks", []),
                    "imdb_id": tmdb_show_data.get("external_ids", {}).get("imdb_id"),
                }
            else:
                tmdb_data = await tmdb.get_season(
                    series_tmdb_id, season_number, api_key=api_key, language=metadata_lang
                )
                show_info = format_show(show)
                show_info["imdb_id"] = (show.tmdb_data or {}).get("external_ids", {}).get("imdb_id")

            imdb_id = (show_info or {}).get("imdb_id")
            imdb_rating = await tmdb.get_imdb_rating(imdb_id) if imdb_id else None

            # Bulk fetch watched state and ratings for episodes in this season
            tmdb_episodes = tmdb_data.get("episodes", [])
            total_in_season = len(tmdb_episodes)
            today_str = date.today().isoformat()
            total_aired_in_season = sum(
                1 for ep in tmdb_episodes
                if ep.get("air_date") and ep["air_date"] <= today_str
            )
            season_ep_tmdb_ids = [
                ep.get("id") for ep in tmdb_episodes if ep.get("id")
            ]

            watched_ep_tmdb_ids: set[int] = set()
            episode_ratings: dict = {}

            if season_ep_tmdb_ids:
                watched_q = await db.execute(
                    select(Media.tmdb_id)
                    .join(WatchEvent, WatchEvent.media_id == Media.id)
                    .where(
                        WatchEvent.user_id == current_user.id,
                        WatchEvent.completed == True,
                        Media.media_type == MediaType.episode,
                        Media.tmdb_id.in_(season_ep_tmdb_ids),
                    )
                    .distinct()
                )
                watched_ep_tmdb_ids = {r[0] for r in watched_q.all()}

            # Fetch list membership per episode
            episode_in_lists: dict[int, list[int]] = {}
            local_media_ids = [ep.id for ep in local_episodes] if local_episodes else []
            if local_media_ids:
                user_lists_q = await db.execute(
                    select(UserList.id).where(UserList.user_id == current_user.id)
                )
                user_list_ids = [r[0] for r in user_lists_q.all()]
                if user_list_ids:
                    ep_lists_q = await db.execute(
                        select(Media.tmdb_id, ListItem.list_id)
                        .join(ListItem, ListItem.media_id == Media.id)
                        .where(
                            Media.id.in_(local_media_ids),
                            ListItem.list_id.in_(user_list_ids),
                        )
                        .distinct()
                    )
                    for ep_tmdb_id, list_id in ep_lists_q.all():
                        episode_in_lists.setdefault(ep_tmdb_id, []).append(list_id)

            # Merge local library status
            local_map = {ep.episode_number: ep for ep in local_episodes}

            # Subquery to check which (season, episode) pairs are in the user collection.
            # Primary path: match by show_id. The outerjoin also catches rows where show_id
            # points to a different DB row for the same TMDB show (duplicate show rows).
            coll_show_conditions = [ShowModel.tmdb_id == series_tmdb_id]
            if show:
                coll_show_conditions.insert(0, Media.show_id == show.id)
            user_coll_eps_q = await db.execute(
                select(Media.season_number, Media.episode_number)
                .join(Collection, Collection.media_id == Media.id)
                .outerjoin(ShowModel, ShowModel.id == Media.show_id)
                .where(
                    Collection.user_id == current_user.id,
                    Media.media_type == MediaType.episode,
                    Media.season_number == season_number,
                    or_(*coll_show_conditions)
                )
                .distinct()
            )
            user_collected_eps = {(r[0], r[1]) for r in user_coll_eps_q.all()}

            # Fallback: also match by TMDB episode ID for rows where show_id is null.
            if season_ep_tmdb_ids:
                tmdb_id_coll_q = await db.execute(
                    select(Media.season_number, Media.episode_number)
                    .join(Collection, Collection.media_id == Media.id)
                    .where(
                        Collection.user_id == current_user.id,
                        Media.media_type == MediaType.episode,
                        Media.tmdb_id.in_(season_ep_tmdb_ids),
                        Media.show_id.is_(None),
                    )
                    .distinct()
                )
                user_collected_eps |= {(r[0], r[1]) for r in tmdb_id_coll_q.all()}

            # A season you own on disc: all its episodes are in your collection.
            from core.physical import season_discs
            season_disc_id = (await season_discs(db, current_user.id, series_tmdb_id)).get(season_number)
            season_owned_on_disc = season_disc_id is not None
            if season_owned_on_disc:
                user_collected_eps |= {(season_number, ep.get("episode_number")) for ep in tmdb_episodes if ep.get("episode_number")}

            async def fetch_episode_imdb_rating(ep):
                ep_num = ep.get("episode_number")
                if ep_num is None:
                    return None, None

                try:
                    external_ids = await tmdb.get_episode_external_ids(
                        series_tmdb_id,
                        season_number,
                        ep_num,
                        api_key=api_key,
                    )

                    imdb_id = external_ids.get("imdb_id")
                    rating = await tmdb.get_imdb_rating(imdb_id) if imdb_id else None
                    return ep_num, rating
                except Exception:
                    return ep_num, None

            imdb_ratings = dict(
                await asyncio.gather(
                    *(fetch_episode_imdb_rating(ep) for ep in tmdb_episodes)
                )
            )

            badges = season_badges(
                tmdb_data,
                show.status if show else tmdb_show_data.get("status"),
                last_season(show.tmdb_data if show else tmdb_show_data),
            )

            episodes = []
            for ep in tmdb_episodes:
                ep_num = ep.get("episode_number")
                local_ep = local_map.get(ep_num)
                local_media_id = local_ep.id if local_ep else None
                
                is_in_library = (season_number, ep_num) in user_collected_eps

                episodes.append(
                    {
                        "id": local_media_id,
                        "tmdb_id": ep.get("id"),
                        "type": "episode",
                        "title": ep.get("name"),
                        "overview": ep.get("overview"),
                        "poster_path": tmdb.poster_url(
                            ep.get("still_path"), size="w500"
                        ),
                        "air_date": ep.get("air_date"),
                        "episode_number": ep_num,
                        "season_number": season_number,
                        "tmdb_rating": ep.get("vote_average"),
                        "imdb_rating": imdb_ratings.get(ep_num),
                        "badge": badges.get(ep_num),
                        "in_library": is_in_library,
                        "runtime": ep.get("runtime"),
                        "watched": ep.get("id") in watched_ep_tmdb_ids,
                        "user_rating": episode_ratings.get(local_media_id) if local_media_id else None,
                        "in_lists": episode_in_lists.get(ep.get("id"), []),
                    }
                )

            # Store episode translations for library browsing
            if metadata_lang:
                try:
                    for ep_item in episodes:
                        if ep_item.get("id"):
                            await upsert_media_translation(
                                db, ep_item["id"], metadata_lang,
                                ep_item.get("title"),
                                ep_item.get("overview"),
                                None,
                                None,
                            )
                    await db.commit()
                except Exception:
                    pass

            show_state: dict = {"tmdb_id": series_tmdb_id, "type": "series"}
            await enrich_with_state(db, current_user.id, [show_state])

            # Season-level stats: watched, in_library, collection_pct, user_rating
            collected_in_season = 0
            if show:
                # Count collected episodes in this season.
                # Primary path: match by show_id.
                coll_q = await db.execute(
                    select(func.count(func.distinct(Media.episode_number)))
                    .join(Collection, Collection.media_id == Media.id)
                    .where(
                        Media.show_id == show.id,
                        Media.season_number == season_number,
                        Collection.user_id == current_user.id,
                        Media.media_type == MediaType.episode,
                        Media.episode_number.isnot(None),
                    )
                )
                collected_in_season = coll_q.scalar_one()

                # Fallback: count any collected episodes matched only by TMDB ID (show_id null).
                # This covers rows created before show_id was reliably set on manual collects.
                if season_ep_tmdb_ids:
                    null_show_coll_q = await db.execute(
                        select(Media.episode_number)
                        .join(Collection, Collection.media_id == Media.id)
                        .where(
                            Collection.user_id == current_user.id,
                            Media.media_type == MediaType.episode,
                            Media.tmdb_id.in_(season_ep_tmdb_ids),
                            Media.show_id.is_(None),
                            Media.episode_number.isnot(None),
                        )
                        .distinct()
                    )
                    null_show_ep_nums = {r[0] for r in null_show_coll_q.all()}
                    
                    # Merge: avoid double-counting episodes already found via show_id.
                    already_by_show_q = await db.execute(
                        select(Media.episode_number)
                        .join(Collection, Collection.media_id == Media.id)
                        .where(
                            Media.show_id == show.id,
                            Media.season_number == season_number,
                            Collection.user_id == current_user.id,
                            Media.media_type == MediaType.episode,
                            Media.episode_number.isnot(None),
                        )
                        .distinct()
                    )
                    already_ep_nums = {r[0] for r in already_by_show_q.all()}
                    extra = null_show_ep_nums - already_ep_nums
                    collected_in_season += len(extra)
            elif season_ep_tmdb_ids:
                # If no local show, just count by TMDB IDs
                coll_q = await db.execute(
                    select(func.count(func.distinct(Media.episode_number)))
                    .join(Collection, Collection.media_id == Media.id)
                    .where(
                        Collection.user_id == current_user.id,
                        Media.media_type == MediaType.episode,
                        Media.tmdb_id.in_(season_ep_tmdb_ids),
                        Media.episode_number.isnot(None),
                    )
                )
                collected_in_season = coll_q.scalar_one()

            aired_denom = total_aired_in_season if total_aired_in_season > 0 else total_in_season
            if season_owned_on_disc:
                collected_in_season = max(collected_in_season, aired_denom)
            season_in_library = collected_in_season > 0
            season_collection_pct = min(100, int((collected_in_season / aired_denom) * 100)) if aired_denom > 0 else 0

            # Count unique episodes in this season that have been watched
            # episodes list contains "watched": True/False for each episode.
            watched_count = sum(1 for ep in episodes if ep.get("watched"))
            season_watched = watched_count >= aired_denom if aired_denom > 0 else False
            season_watch_pct = min(100, int((watched_count / aired_denom) * 100)) if aired_denom > 0 else 0

            # Season user rating (stored against show's Media row with season_number)
            season_user_rating = None
            show_media_q = await db.execute(
                select(Media).where(Media.tmdb_id == series_tmdb_id, Media.media_type == MediaType.series)
            )
            show_media = show_media_q.scalar_one_or_none()
            if show_media:
                rating_q = await db.execute(
                    select(Rating.rating).where(
                        Rating.media_id == show_media.id,
                        Rating.user_id == current_user.id,
                        Rating.season_number == season_number,
                        Rating.episode_order.is_(None),
                    )
                )
                season_user_rating = rating_q.scalar_one_or_none()

            return {
                "id": tmdb_data.get("id"),
                "tmdb_id": series_tmdb_id,
                "season_number": season_number,
                "name": tmdb_data.get("name"),
                "overview": tmdb_data.get("overview"),
                "poster_path": tmdb.poster_url(tmdb_data.get("poster_path")),
                "backdrop_path": tmdb.poster_url(
                    tmdb_data.get("backdrop_path"), size="w1280"
                ),
                "imdb_id": (show_info or {}).get("imdb_id"),
                "air_date": tmdb_data.get("air_date"),
                "tmdb_rating": tmdb_data.get("vote_average"),
                "imdb_rating": imdb_rating,
                "episodes": episodes,
                "show": show_info,
                "show_watched": show_state.get("watched", False),
                "season_watched": season_watched,
                "season_watch_pct": season_watch_pct,
                "season_in_library": season_in_library,
                "season_disc_id": season_disc_id,
                "season_collection_pct": season_collection_pct,
                "season_user_rating": season_user_rating,
                "show_in_lists": show_state.get("in_lists", []),
                "show_in_library": show_state.get("collection_pct", 0) > 0,
                "show_collection_pct": show_state.get("collection_pct", 0),
                "show_request_enabled": show_state.get("request_enabled", False),
                "show_is_monitored": show_state.get("is_monitored", False),
            }
        elif show:
            # Fallback to local only if no TMDB key
            return {
                "season_number": season_number,
                "name": f"Season {season_number}",
                "episodes": [format_media(ep) for ep in local_episodes],
                "show": format_show(show),
            }
        else:
            raise HTTPException(status_code=404, detail="Show not found")
    except Exception as e:
        if isinstance(e, HTTPException):
            raise e
        raise HTTPException(status_code=404, detail=f"Season not found: {e}")


@router.get("/{series_tmdb_id}/season/{season_number}/{episode_number}")
async def get_episode_detail(
    series_tmdb_id: int,
    season_number: int,
    episode_number: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    api_key = await get_user_tmdb_key(db, current_user.id)
    if not check_tmdb_key(api_key):
        raise HTTPException(status_code=404, detail="TMDB API Key not configured")
    metadata_lang = await get_user_metadata_language(db, current_user.id)

    try:
        import asyncio

        show_result = await db.execute(
            select(ShowModel).where(ShowModel.tmdb_id == series_tmdb_id)
        )
        show = show_result.scalar_one_or_none()

        if show:
            ep_data, show_tmdb = await asyncio.gather(
                tmdb.get_episode(
                    series_tmdb_id, season_number, episode_number, api_key=api_key, language=metadata_lang
                ),
                tmdb.get_show(
                    series_tmdb_id, api_key=api_key, language=metadata_lang
                ),
            )
            show_info = await build_show_info(
                show,
                db,
                current_user.id,
                tmdb_data=show_tmdb,
            )

            external_ids = await tmdb.get_episode_external_ids(
                series_tmdb_id,
                season_number,
                episode_number,
                api_key=api_key,
            )

        # TVDB is used as the authoritative episode air-date source.
        tvdb_air_date = None
        tvdb_series_id = show.tvdb_id if show and show.tvdb_id else None

        if not tvdb_series_id and show_tmdb:
            tvdb_series_id = show_tmdb.get("external_ids", {}).get("tvdb_id")

        tvdb_api_key = await get_user_tvdb_key(db, current_user.id)
        if tvdb_api_key and tvdb_series_id:
            try:
                tvdb_raw = await tvdb_client.get_series_episodes(
                    int(tvdb_series_id),
                    season_number,
                    tvdb_api_key,
                    language=tvdb_client.tvdb_language(metadata_lang),
                )
                tvdb_eps = [
                    tvdb_client.format_episode(e)
                    for e in tvdb_raw
                ]
                tvdb_ep = next(
                    (
                        e for e in tvdb_eps
                        if e.get("episode_number") == episode_number
                    ),
                    None,
                )
                if tvdb_ep:
                    tvdb_air_date = tvdb_ep.get("air_date")
            except Exception:
                pass


        imdb_id = external_ids.get("imdb_id")

        imdb_rating = await tmdb.get_imdb_rating(imdb_id)

        # Check local library for this episode
        local_ep = None
        library_info = None
        if show:
            local_result = await db.execute(
                select(Media)
                .where(Media.media_type == MediaType.episode)
                .where(Media.show_id == show.id)
                .where(Media.season_number == season_number)
                .where(Media.episode_number == episode_number)
            )
            local_ep = local_result.scalars().first()
            
            if local_ep:
                coll_q = (
                    select(CollectionFile)
                    .join(Collection, Collection.id == CollectionFile.collection_id)
                    .where(Collection.media_id == local_ep.id, Collection.user_id == current_user.id)
                    .order_by(CollectionFile.added_at.desc())
                )
                coll_res = await db.execute(coll_q)
                coll_file = coll_res.scalars().first()
                if coll_file:
                    library_info = {
                        "resolution": coll_file.resolution,
                        "video_codec": coll_file.video_codec,
                        "audio_codec": coll_file.audio_codec,
                        "audio_channels": coll_file.audio_channels,
                        "audio_languages": coll_file.audio_languages,
                        "subtitle_languages": coll_file.subtitle_languages,
                    }

        credits = ep_data.get("credits", {})
        cast = [
            {
                "tmdb_id": c.get("id"),
                "name": c.get("name"),
                "character": c.get("character"),
                "profile_path": tmdb.poster_url(c.get("profile_path")),
            }
            for c in credits.get("cast", [])
        ]
        guest_stars = [
            {
                "tmdb_id": c.get("id"),
                "name": c.get("name"),
                "character": c.get("character"),
                "profile_path": tmdb.poster_url(c.get("profile_path")),
            }
            for c in ep_data.get("guest_stars", [])
        ]

        crew = [
            {
                "tmdb_id": c.get("id"),
                "name": c.get("name"),
                "department": c.get("department"),
                "job": c.get("job"),
                "profile_path": tmdb.poster_url(c.get("profile_path")),
            }
            for c in credits.get("crew", [])
        ]

        external_ids = await tmdb.get_episode_external_ids(
            series_tmdb_id,
            season_number,
            episode_number,
            api_key=api_key,
        )
        imdb_id = external_ids.get("imdb_id")

        # Store episode translation for library browsing
        if metadata_lang and local_ep:
            try:
                await upsert_media_translation(
                    db, local_ep.id, metadata_lang,
                    ep_data.get("name"),
                    ep_data.get("overview"),
                    None,
                    ep_data.get("still_path"),
                )
                await db.commit()
            except Exception:
                pass

        # Get all episodes in this season for navigation
        season_tmdb = await tmdb.get_season(
            series_tmdb_id, season_number, api_key=api_key, language=metadata_lang
        )
        episodes_nav = [
            {
                "episode_number": ep.get("episode_number"),
                "title": ep.get("name"),
            }
            for ep in season_tmdb.get("episodes", [])
        ]
        badge = season_badges(season_tmdb, (show_info or {}).get("status"), last_season(show_tmdb)).get(episode_number)

        ep_tmdb_id = ep_data.get("id")
        ep_state: dict = {"tmdb_id": ep_tmdb_id, "type": "episode"}
        await enrich_with_state(db, current_user.id, [ep_state])

        watch_history = []

        if local_ep:
            watch_history_q = await db.execute(
                select(
                    WatchEvent.id,
                    WatchEvent.watched_at,
                    WatchEvent.watch_source,
                )
                .where(
                    WatchEvent.media_id == local_ep.id,
                    WatchEvent.user_id == current_user.id,
                    WatchEvent.completed.is_(True),
                )
                .order_by(WatchEvent.watched_at.desc())
            )

            watch_history = [
                {
                    "id": row.id,
                    "watched_at": row.watched_at.isoformat() if row.watched_at else None,
                    "watch_source": row.watch_source,
                }
                for row in watch_history_q.all()
            ]

        return {
            "id": local_ep.id if local_ep else None,
            "tmdb_id": ep_tmdb_id,
            "in_library": ep_state.get("in_library", local_ep is not None),
            "watched": ep_state.get("watched", False),
            "in_lists": ep_state.get("in_lists", []),
            "collection_pct": ep_state.get("collection_pct", 100 if local_ep else 0),
            "user_rating": ep_state.get("user_rating"),
            "play_count": ep_state.get("play_count", 0),
            "watch_history": watch_history,
            "episode_number": episode_number,
            "season_number": season_number,
            "title": ep_data.get("name"),
            "overview": ep_data.get("overview"),
            "still_path": tmdb.poster_url(ep_data.get("still_path"), size="w780"),
            "air_date": tvdb_air_date or ep_data.get("air_date"),
            "runtime": ep_data.get("runtime"),
            "tmdb_rating": ep_data.get("vote_average"),
            "imdb_id": imdb_id,
            "imdb_rating": imdb_rating,
            "cast": cast,
            "guest_stars": guest_stars,
            "crew": crew,
            "show": show_info,
            "episodes": episodes_nav,
            "library": library_info,
            "badge": badge,
        }
    except Exception as e:
        if isinstance(e, HTTPException):
            raise e
        raise HTTPException(status_code=404, detail=f"Episode not found: {e}")
