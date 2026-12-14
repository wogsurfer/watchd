"""The media details page (/media/{type}/{tmdb_id}) and its recommendations."""

import asyncio
import logging

logger = logging.getLogger(__name__)
from fastapi import Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func

from db import get_db
from models.media import Media
from models.collection import Collection, CollectionFile
from models.events import WatchEvent
from models.ratings import Rating
from models.base import MediaType
from core import source_work, tmdb
from core.translations import (
    get_user_metadata_language,
    upsert_media_translation,
)
from dependencies import get_current_user
from models.users import User
from models.show import Show as ShowModel

from routers.media._router import router

from routers.media.common import (
    _PLAYABLE_COLLECTION_SOURCES,
    _extract_movie_certification,
    _extract_movie_release_dates,
    check_tmdb_key,
    enrich_with_state,
    get_user_tmdb_key,
)
from routers.media.refresh import (
    get_where_to_watch,
)

@router.get("/{type}/{tmdb_id}")
async def get_media_details(
    type: MediaType,
    tmdb_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Unified endpoint for Movies and Episodes details."""
    tmdb_key = await get_user_tmdb_key(db, current_user.id)
    if not check_tmdb_key(tmdb_key):
        raise HTTPException(status_code=404, detail="TMDB API Key not configured")
    metadata_lang = await get_user_metadata_language(db, current_user.id)

    try:
        # 1. Fetch from TMDB
        if type == MediaType.movie:
            data = await tmdb.get_movie(tmdb_id, api_key=tmdb_key, language=metadata_lang)
            imdb_id = data.get("imdb_id")
            imdb_rating = await tmdb.get_imdb_rating(imdb_id) if imdb_id else None
        elif type == MediaType.episode:
            # Look up the episode in the local DB to find its show context
            ep_result = await db.execute(
                select(Media).where(Media.tmdb_id == tmdb_id, Media.media_type == MediaType.episode)
            )
            local_ep = ep_result.scalars().first()

            if local_ep is None or local_ep.show_id is None:
                raise HTTPException(
                    status_code=404,
                    detail="Episode not found — play it via Plex/Jellyfin first so it can be enriched with show context",
                )

            if local_ep.season_number is None or local_ep.episode_number is None:
                raise HTTPException(
                    status_code=404,
                    detail="Episode is missing season/episode numbers — try refreshing metadata from the show page",
                )

            show_result = await db.execute(select(ShowModel).where(ShowModel.id == local_ep.show_id))
            show = show_result.scalar_one_or_none()
            if show is None:
                raise HTTPException(status_code=404, detail="Show not found for this episode")

            ep_data = await tmdb.get_episode(
                show.tmdb_id, local_ep.season_number, local_ep.episode_number,
                api_key=tmdb_key, language=metadata_lang,
            )
            ep_state: dict = {"tmdb_id": tmdb_id, "type": "episode"}
            await enrich_with_state(db, current_user.id, [ep_state])
            # Store translation for library browsing
            if metadata_lang:
                await upsert_media_translation(
                    db, local_ep.id, metadata_lang,
                    ep_data.get("name") or local_ep.title,
                    ep_data.get("overview"),
                    None,
                    ep_data.get("still_path"),
                )
                await db.commit()
            # Check local info for library tags
            library_info = None
            playable = False
            if local_ep:
                coll_q = (
                    select(CollectionFile)
                    .join(Collection, Collection.id == CollectionFile.collection_id)
                    .where(Collection.media_id == local_ep.id, Collection.user_id == current_user.id)
                    .order_by(CollectionFile.added_at.desc())
                )
                coll_res = await db.execute(coll_q)
                coll_files = coll_res.scalars().all()
                playable = any(
                    coll_file.source in _PLAYABLE_COLLECTION_SOURCES
                    and coll_file.connection_id is not None
                    and coll_file.source_id is not None
                    for coll_file in coll_files
                )
                coll_file = coll_files[0] if coll_files else None
                if coll_file:
                    library_info = {
                        "resolution": coll_file.resolution,
                        "video_codec": coll_file.video_codec,
                        "audio_codec": coll_file.audio_codec,
                        "audio_channels": coll_file.audio_channels,
                        "audio_languages": coll_file.audio_languages,
                        "subtitle_languages": coll_file.subtitle_languages,
                    }

            return {
                "id": local_ep.id,
                "tmdb_id": tmdb_id,
                "type": "episode",
                "title": ep_data.get("name") or local_ep.title,
                "overview": ep_data.get("overview") or local_ep.overview,
                "poster_path": tmdb.poster_url(ep_data.get("still_path"), size="w780"),
                "backdrop_path": show.backdrop_path,
                "release_date": ep_data.get("air_date"),
                "tmdb_rating": ep_data.get("vote_average"),
                "runtime": ep_data.get("runtime"),
                "season_number": local_ep.season_number,
                "episode_number": local_ep.episode_number,
                "show_title": show.title,
                "show_tmdb_id": show.tmdb_id,
                "show_poster_path": show.poster_path,
                "show_backdrop_path": show.backdrop_path,
                "directors": [
                    {"tmdb_id": c.get("id"), "name": c.get("name")}
                    for c in (ep_data.get("credits") or {}).get("crew", [])
                    if c.get("job") == "Director"
                ],
                "crew": [
                    {
                        "tmdb_id": c.get("id"),
                        "name": c.get("name"),
                        "department": c.get("department"),
                        "job": c.get("job"),
                        "profile_path": tmdb.poster_url(c.get("profile_path"), size="w185"),
                    }
                    for c in (ep_data.get("credits") or {}).get("crew", [])
                ],
                "cast": [
                    {
                        "tmdb_id": c.get("id"),
                        "name": c.get("name"),
                        "character": c.get("character"),
                        "profile_path": tmdb.poster_url(c.get("profile_path"), size="w185"),
                    }
                    for c in (ep_data.get("credits") or {}).get("cast", [])
                ],
                "genres": (show.tmdb_data or {}).get("genres", []),
                "in_library": ep_state.get("in_library", False),
                "playable": playable,
                "watched": ep_state.get("watched", False),
                "in_lists": ep_state.get("in_lists", []),
                "user_rating": ep_state.get("user_rating"),
                "play_count": ep_state.get("play_count", 0),
                "library": library_info,
            }
        else:
            raise HTTPException(
                status_code=400, detail="Use /shows/{tmdb_id} for series"
            )

        # 2. Check local info — aggregate across ALL Media rows for this tmdb_id so
        # that a manually-matched movie whose CollectionFile lives on a different row
        # (e.g. Emby stub vs Trakt row) is still surfaced correctly.
        query = select(Media).where(Media.tmdb_id == tmdb_id, Media.media_type == type)
        result = await db.execute(query)
        all_media = result.scalars().all()
        media = all_media[0] if all_media else None
        all_media_ids = [m.id for m in all_media]

        user_rating = None
        if all_media_ids:
            rating_q = await db.execute(
                select(func.max(Rating.rating)).where(
                    Rating.user_id == current_user.id,
                    Rating.media_id.in_(all_media_ids),
                    Rating.season_number.is_(None),
                )
            )
            user_rating = rating_q.scalar_one_or_none()

        local_info = {"in_library": False, "playable": False, "library": None, "id": None}
        if all_media:
            local_info["in_library"] = True
            local_info["id"] = media.id
            if data.get("adult", False):
                needs_commit = False
                for m in all_media:
                    if not m.adult:
                        m.adult = True
                        needs_commit = True
                if needs_commit:
                    await db.commit()
            coll_q = (
                select(CollectionFile)
                .join(Collection, Collection.id == CollectionFile.collection_id)
                .where(Collection.media_id.in_(all_media_ids), Collection.user_id == current_user.id)
                .order_by(CollectionFile.added_at.desc())
            )
            coll_res = await db.execute(coll_q)
            coll_files = coll_res.scalars().all()
            local_info["playable"] = any(
                coll_file.source in _PLAYABLE_COLLECTION_SOURCES
                and coll_file.connection_id is not None
                and coll_file.source_id is not None
                for coll_file in coll_files
            )
            coll_file = coll_files[0] if coll_files else None
            if coll_file:
                local_info["library"] = {
                    "resolution": coll_file.resolution,
                    "video_codec": coll_file.video_codec,
                    "audio_codec": coll_file.audio_codec,
                    "audio_channels": coll_file.audio_channels,
                    "audio_languages": coll_file.audio_languages,
                    "subtitle_languages": coll_file.subtitle_languages,
                }

        # Store translation for library browsing
        if metadata_lang and local_info.get("id"):
            await upsert_media_translation(
                db, local_info["id"], metadata_lang,
                data.get("title") or data.get("name"),
                data.get("overview"),
                data.get("tagline"),
                data.get("poster_path"),
            )
            await db.commit()

        # 3. Format Merged Response
        production_companies = [
            {
                "id": c["id"],
                "name": c["name"],
                "logo_path": tmdb.poster_url(c.get("logo_path"), size="w500")
                if c.get("logo_path")
                else None,
                "origin_country": c.get("origin_country"),
            }
            for c in data.get("production_companies", [])
        ]

        production_companies = [
            {
                "id": c["id"],
                "name": c["name"],
                "logo_path": tmdb.poster_url(c.get("logo_path"), size="w500")
                if c.get("logo_path")
                else None,
                "origin_country": c.get("origin_country"),
            }
            for c in data.get("production_companies", [])
        ]

        production_countries = [
            {
                "iso_3166_1": c.get("iso_3166_1"),
                "name": c.get("name"),
            }
            for c in data.get("production_countries", [])
        ]

        state_item: dict = {"tmdb_id": tmdb_id, "type": type.value}
        raw_coll = data.get("belongs_to_collection") if type == MediaType.movie else None

        # DB operations must run sequentially — async session doesn't support concurrent use
        await enrich_with_state(db, current_user.id, [state_item])

        # Complete watch history for this media, including editions TMDB
        # doesn't list on their own (e.g. an extended cut) that point here.
        edition_q = await db.execute(
            select(Media.id, Media.tmdb_data["edition"].astext).where(
                Media.media_type == type,
                Media.tmdb_data["edition_of"].astext == str(tmdb_id),
            )
        )
        edition_by_media = {mid: edition for mid, edition in edition_q.all()}
        history_media_ids = [*all_media_ids, *edition_by_media]
        watch_history = []
        if history_media_ids:
            watch_history_q = await db.execute(
                select(
                    WatchEvent.id,
                    WatchEvent.media_id,
                    WatchEvent.watched_at,
                    WatchEvent.watch_source,
                )
                .where(
                    WatchEvent.user_id == current_user.id,
                    WatchEvent.media_id.in_(history_media_ids),
                    WatchEvent.completed.is_(True),
                )
                .order_by(WatchEvent.watched_at.desc())
            )

            watch_history = [
                {
                    "id": row.id,
                    "watched_at": row.watched_at.isoformat() if row.watched_at else None,
                    "watch_source": row.watch_source,
                    "edition": edition_by_media.get(row.media_id),
                }
                for row in watch_history_q.all()
            ]

        where_to_watch = await get_where_to_watch(
            db,
            current_user.id,
            tmdb_id,
            type,
            tmdb_key=tmdb_key,
        )
        # The film's own TMDB collection (Iron Man...), and for a franchise TMDB
        # splits up, Watchd's collection of all of it (the MCU) as well.
        from core import franchises
        coll_data, franchise_data = await asyncio.gather(
            tmdb.get_collection(raw_coll["id"], api_key=tmdb_key) if raw_coll else asyncio.sleep(0),
            franchises.collection_for(tmdb_id, tmdb_key) if type == MediaType.movie else asyncio.sleep(0),
        )

        def as_collection(data: dict | None) -> dict | None:
            if not data:
                return None
            return {
                "id": data.get("id"),
                "name": data.get("name"),
                "poster_path": tmdb.poster_url(data.get("poster_path")),
                "backdrop_path": tmdb.poster_url(data.get("backdrop_path"), size="original"),
                "parts": [
                    {
                        "tmdb_id": p.get("id"),
                        "title": p.get("title"),
                        "type": MediaType.movie,
                        "poster_path": tmdb.poster_url(p.get("poster_path")),
                        "release_date": p.get("release_date"),
                        "overview": p.get("overview"),
                        "adult": p.get("adult", False),
                    }
                    # Release order, as on the collection page (TMDB's own order isn't).
                    for p in sorted(data.get("parts", []), key=lambda p: p.get("release_date") or "9999")
                ],
            }

        collection = as_collection(coll_data)
        franchise = as_collection(franchise_data)
        for c in (collection, franchise):
            if c and c.get("parts"):
                await enrich_with_state(db, current_user.id, c["parts"])

        # Your disc editions of a film, current and previous.
        discs = []
        if type == "movie":
            from core.physical import film_discs
            discs = await film_discs(db, current_user.id, tmdb_id)

        return {
            **local_info,
            "discs": discs,
            "tmdb_id": tmdb_id,
            "type": type,
            "watched": state_item.get("watched", False),
            "watch_history": watch_history,
            "in_lists": state_item.get("in_lists", []),
            "in_watchlist": state_item.get("in_watchlist", False),
            "play_count": state_item.get("play_count", 0),
            "in_library": state_item.get("in_library", local_info["in_library"]),
            "collection_pct": state_item.get("collection_pct", 100 if local_info["in_library"] else 0),
            "is_monitored": state_item.get("is_monitored", False),
            "request_enabled": state_item.get("request_enabled", False),
            "request_status": state_item.get("request_status"),
            "title": data.get("title") or data.get("name"),
            "original_title": data.get("original_title") or data.get("original_name"),
            "overview": data.get("overview") or (media.overview if media else None),
            "poster_path": tmdb.poster_url(data.get("poster_path")),
            "backdrop_path": tmdb.poster_url(
                data.get("backdrop_path"), size="original"
            ),
            "release_date": data.get("release_date") or data.get("first_air_date"),
            "tmdb_rating": data.get("vote_average"),
            "tagline": data.get("tagline"),
            "runtime": data.get("runtime"),
            "status": data.get("status"),
            "genres": [g["name"] for g in data.get("genres", [])],
            "original_language": data.get("original_language"),
            "age_rating": _extract_movie_certification(data),
            "release_dates": _extract_movie_release_dates(data),
            "imdb_id": data.get("imdb_id"),
            "imdb_rating": imdb_rating,
            "user_rating": user_rating,
            "adult": data.get("adult", False),
            "mid_credits_scene": tmdb.credits_scenes(data)[0],
            "post_credits_scene": tmdb.credits_scenes(data)[1],
            "collection": collection,
            "franchise": franchise,
            "production_companies": production_companies,
            "production_countries": production_countries,
            # MDBList's (Box Office Mojo's) figures when stored, else TMDB's,
            # which has 0 for unknown, so only real figures (US dollars).
            "budget": ((media.tmdb_data or {}).get("mdb_budget") if media else None) or data.get("budget") or None,
            "revenue": ((media.tmdb_data or {}).get("mdb_revenue") if media else None) or data.get("revenue") or None,
            "crew": await source_work.with_source_credits(
                [
                    {
                        "tmdb_id": c["id"],
                        "name": c["name"],
                        "job": c.get("job", ""),
                        "profile_path": tmdb.poster_url(c.get("profile_path"), size="w185"),
                    }
                    for c in data.get("credits", {}).get("crew", [])
                    if c.get("id") and c.get("name") and c.get("job")
                ],
                "movie", tmdb_id, tmdb_key,
                [
                    {"tmdb_id": c["id"], "name": c["name"], "profile_path": tmdb.poster_url(c.get("profile_path"), size="w185")}
                    for c in data.get("credits", {}).get("cast", [])
                    if c.get("id") and c.get("name")
                ],
            ),
            "cast": [
                {
                    "tmdb_id": c["id"],
                    "name": c["name"],
                    "character": c["character"],
                    "profile_path": tmdb.poster_url(c["profile_path"]),
                }
                for c in data.get("credits", {}).get("cast", [])
            ],
            "where_to_watch": where_to_watch,
        }
    except Exception as e:
        if isinstance(e, HTTPException):
            raise e
        raise HTTPException(status_code=404, detail=f"TMDB Media not found: {e}")


@router.get("/{type}/{tmdb_id}/recommendations")
async def get_media_recommendations(
    type: MediaType,
    tmdb_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Fetch movie/series recommendations from TMDB and enrich with state."""
    tmdb_key = await get_user_tmdb_key(db, current_user.id)
    if not check_tmdb_key(tmdb_key):
        return {"results": []}

    try:
        if type == MediaType.movie:
            data = await tmdb.get_movie(tmdb_id, api_key=tmdb_key)
        else:
            data = await tmdb.get_show(tmdb_id, api_key=tmdb_key)
        
        recs_raw = data.get("recommendations", {}).get("results", [])[:12]
        recommendations = [
            {
                "id": None,
                "tmdb_id": r["id"],
                "type": type.value,
                "title": r.get("title") or r.get("name"),
                "original_title": r.get("original_title") or r.get("original_name"),
                "overview": r.get("overview"),
                "poster_path": tmdb.poster_url(r.get("poster_path")),
                "backdrop_path": tmdb.poster_url(r.get("backdrop_path"), size="w1280"),
                "release_date": r.get("release_date") or r.get("first_air_date"),
                "tmdb_rating": r.get("vote_average"),
                "adult": r.get("adult", False),
            }
            for r in recs_raw
        ]
        await enrich_with_state(db, current_user.id, recommendations)
        return {"results": recommendations}
    except Exception:
        return {"results": []}
