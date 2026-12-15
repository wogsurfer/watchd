"""Refreshing a show's details from TMDB."""

import asyncio
from fastapi import Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from models.collection import Collection

from db import get_db
from models.media import Media
from models.base import MediaType
from models.show import Show as ShowModel
from models.users import User
from routers.media import get_user_tmdb_key, check_tmdb_key, refresh_technical_data

from dependencies import get_current_user
from core import tmdb


from routers.shows._router import router

from routers.shows.common import (
    keep_chosen_season_posters,
    outside_hidden,
)

@router.post("/{series_tmdb_id}/refresh")
async def refresh_show_metadata(
    series_tmdb_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    api_key = await get_user_tmdb_key(db, current_user.id)
    if not check_tmdb_key(api_key):
        raise HTTPException(status_code=400, detail="TMDB API key not configured")

    show_result = await db.execute(
        select(ShowModel).where(ShowModel.tmdb_id == series_tmdb_id)
    )
    show = show_result.scalar_one_or_none()
    if not show:
        raise HTTPException(status_code=404, detail="Show not found in local library")

    try:
        data = await tmdb.get_show(series_tmdb_id, api_key=api_key)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"TMDB fetch failed: {e}")

    # Update show-level fields
    show.title = data.get("name") or show.title
    show.original_title = data.get("original_name")
    show.overview = data.get("overview")
    show.poster_path = tmdb.poster_url(data.get("poster_path"))
    show.backdrop_path = tmdb.poster_url(data.get("backdrop_path"), size="w1280")
    show.tmdb_rating = data.get("vote_average")
    show.status = data.get("status")
    show.tagline = data.get("tagline")
    show.tvdb_id = data.get("external_ids", {}).get("tvdb_id") or show.tvdb_id
    show.first_air_date = data.get("first_air_date")
    show.last_air_date = data.get("last_air_date")
    hidden = (show.tmdb_data or {}).get("hidden_seasons") or []
    show.tmdb_data = {
        **(show.tmdb_data or {}),
        "genres": [g["name"] for g in data.get("genres", [])],
        "external_ids": data.get("external_ids", {}),
        "imdb_rating": await tmdb.get_imdb_rating(
            data.get("external_ids", {}).get("imdb_id")
        ),
        "original_language": data.get("original_language"),
        "networks": data.get("networks", []),
        "last_episode_to_air": outside_hidden(data.get("last_episode_to_air"), hidden),
        "next_episode_to_air": outside_hidden(data.get("next_episode_to_air"), hidden),
        "seasons": keep_chosen_season_posters(
            (show.tmdb_data or {}).get("seasons"),
            [
                {
                    "season_number": s["season_number"],
                    "poster_path": tmdb.poster_url(s.get("poster_path")),
                    "episode_count": s["episode_count"],
                    "name": s["name"],
                    "air_date": s.get("air_date"),
                    "overview": s.get("overview"),
                }
                for s in data.get("seasons", [])
                if outside_hidden(s, hidden)
            ],
        ),
    }

    # Re-enrich all local episodes linked to this show
    ep_result = await db.execute(
        select(Media)
        .where(Media.media_type == MediaType.episode)
        .where(Media.show_id == show.id)
    )
    episodes = ep_result.scalars().all()

    # Also find orphaned episodes (show_id = null) in this user's collection
    # whose (season_number, episode_number) match TMDB data for this show.
    # This happens when the show's TMDB lookup failed during the original sync,
    # leaving episodes with no show_id even though they belong to this show.
    user_media_ids_sq = select(Collection.media_id).where(Collection.user_id == current_user.id)
    orphan_result = await db.execute(
        select(Media)
        .where(
            Media.media_type == MediaType.episode,
            Media.show_id.is_(None),
            Media.id.in_(user_media_ids_sq),
        )
    )
    orphans = orphan_result.scalars().all()

    semaphore = asyncio.Semaphore(10)
    season_data: dict[int, dict[int, dict]] = {}

    # Collect seasons needed: linked episodes + all show seasons (for orphan matching)
    linked_seasons = {ep.season_number for ep in episodes if ep.season_number is not None}
    tmdb_seasons = {s["season_number"] for s in data.get("seasons", [])}
    orphan_seasons = {ep.season_number for ep in orphans if ep.season_number is not None}
    # Only fetch seasons that could contain orphans belonging to this show
    needed_seasons = linked_seasons | (tmdb_seasons & orphan_seasons)

    async def fetch_season(sn: int) -> None:
        async with semaphore:
            try:
                d = await tmdb.get_season(series_tmdb_id, sn, api_key=api_key)
                season_data[sn] = {ep["episode_number"]: ep for ep in d.get("episodes", [])}
            except Exception:
                season_data[sn] = {}

    if needed_seasons:
        await asyncio.gather(*[fetch_season(sn) for sn in needed_seasons])

    def apply_episode_data(media: Media, ep: dict) -> None:
        media.show_id = show.id
        media.tmdb_id = ep.get("id") or media.tmdb_id
        media.title = ep.get("name") or media.title
        media.overview = ep.get("overview")
        media.poster_path = tmdb.poster_url(ep.get("still_path"), size="w500")
        media.release_date = ep.get("air_date")
        media.tmdb_rating = ep.get("vote_average")
        media.tmdb_data = {"runtime": ep.get("runtime"), "cast": []}

    for media in episodes:
        if media.season_number is None:
            continue
        ep = season_data.get(media.season_number, {}).get(media.episode_number)
        if ep:
            apply_episode_data(media, ep)

    # Adopt orphans whose (season, episode) has exactly one candidate in this show's TMDB data
    for media in orphans:
        if media.season_number is None or media.episode_number is None:
            continue
        ep = season_data.get(media.season_number, {}).get(media.episode_number)
        if ep:
            apply_episode_data(media, ep)

    all_media_ids = [ep.id for ep in episodes] + [ep.id for ep in orphans]
    await refresh_technical_data(db, all_media_ids, current_user.id)

    await db.commit()
    return {"message": "Metadata refreshed successfully"}
