"""Matching and unmatching films, and the matched-shows list."""

import logging
from fastapi import Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from sqlalchemy.orm.attributes import flag_modified

from db import get_db
from models.media import Media
from models.show import Show
from models.collection import Collection
from models.users import User, UserSettings
from models.sync import SyncJob, SyncStatus
from models.base import MediaType
from core import tmdb
from core.enrichment import enrich_media

from dependencies import get_current_user
logger = logging.getLogger("uvicorn.error")

from routers.sync._router import router

from routers.sync.common import (
    _get_effective_tmdb_key,
)

# ── Unmatched movie matching ──────────────────────────────────────────────────

class MatchUnmatchedMovieBody(BaseModel):
    movie_title: str
    tmdb_id: int


@router.post("/match-unmatched-movie")
async def match_unmatched_movie(
    body: MatchUnmatchedMovieBody,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Link unmatched local movies (no tmdb_id) to a TMDB movie."""
    from sqlalchemy import func as sa_func

    settings_result = await db.execute(select(UserSettings).where(UserSettings.user_id == current_user.id))
    settings = settings_result.scalar_one_or_none()
    tmdb_api_key = await _get_effective_tmdb_key(db, settings)
    if not tmdb_api_key:
        raise HTTPException(status_code=400, detail="TMDB API key required")

    movie_result = await db.execute(
        select(Media)
        .join(Collection, Collection.media_id == Media.id)
        .where(
            Collection.user_id == current_user.id,
            Media.tmdb_id.is_(None),
            Media.media_type == MediaType.movie,
            sa_func.lower(Media.title) == body.movie_title.lower(),
        )
        .distinct()
    )
    movies = movie_result.scalars().all()
    if not movies:
        raise HTTPException(status_code=404, detail="No unmatched movies found for this title")

    # Fetch TMDB metadata once to get the canonical title
    try:
        movie_data = await tmdb.get_movie(body.tmdb_id, api_key=tmdb_api_key)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Could not fetch movie from TMDB: {e}")

    matched_title = movie_data.get("title") or body.movie_title
    for media in movies:
        media.tmdb_id = body.tmdb_id
        await enrich_media(media, api_key=tmdb_api_key)

    # Stamp the matched state into all relevant SyncJob warnings
    title_lower = body.movie_title.lower()
    jobs_res = await db.execute(
        select(SyncJob).where(
            SyncJob.user_id == current_user.id,
            SyncJob.status == SyncStatus.completed,
            SyncJob.warnings.isnot(None),
        )
    )
    for job in jobs_res.scalars().all():
        if not job.warnings:
            continue
        new_warnings = []
        changed = False
        for w in job.warnings:
            if (
                w.get("media_type") == "movie"
                and not w.get("matched")
                and (w.get("title") or "").lower() == title_lower
            ):
                new_warnings.append({
                    **w,
                    "matched": True,
                    "matched_tmdb_id": body.tmdb_id,
                    "matched_movie_title": matched_title,
                })
                changed = True
            else:
                new_warnings.append(w)
        if changed:
            job.warnings = new_warnings
            flag_modified(job, "warnings")

    await db.commit()
    return {"status": "ok", "matched": len(movies), "tmdb_id": body.tmdb_id}


class UnmatchMovieBody(BaseModel):
    movie_title: str


@router.post("/unmatch-movie")
async def unmatch_movie(
    body: UnmatchMovieBody,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Clear TMDB link from locally-matched movies so they can be re-matched."""
    from sqlalchemy import func as sa_func

    movie_result = await db.execute(
        select(Media)
        .join(Collection, Collection.media_id == Media.id)
        .where(
            Collection.user_id == current_user.id,
            Media.media_type == MediaType.movie,
            Media.tmdb_id.isnot(None),
            sa_func.lower(Media.title) == body.movie_title.lower(),
        )
        .distinct()
    )
    movies = movie_result.scalars().all()
    if not movies:
        raise HTTPException(status_code=404, detail="No matched movies found for this title")

    for media in movies:
        media.tmdb_id = None
        media.overview = None
        media.poster_path = None
        media.backdrop_path = None
        media.release_date = None
        media.tmdb_rating = None
        media.tmdb_data = None

    # Clear matched stamps from SyncJob warnings
    title_lower = body.movie_title.lower()
    jobs_res = await db.execute(
        select(SyncJob).where(
            SyncJob.user_id == current_user.id,
            SyncJob.status == SyncStatus.completed,
            SyncJob.warnings.isnot(None),
        )
    )
    for job in jobs_res.scalars().all():
        if not job.warnings:
            continue
        new_warnings = []
        changed = False
        for w in job.warnings:
            if (
                w.get("matched")
                and w.get("media_type") == "movie"
                and (w.get("title") or "").lower() == title_lower
            ):
                cleared = {k: v for k, v in w.items() if not k.startswith("matched")}
                new_warnings.append(cleared)
                changed = True
            else:
                new_warnings.append(w)
        if changed:
            job.warnings = new_warnings
            flag_modified(job, "warnings")

    await db.commit()
    return {"status": "ok", "unmatched": len(movies)}


@router.get("/matched-shows")
async def list_matched_shows(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Return all matched shows (TMDB or TVDB) for the current user.

    Used by the settings panel to overlay matched state onto SyncJob warnings that
    were stamped before the auto-stamping logic existed, without requiring a resync.

    Two sources are combined:
    1. Media rows with show_id → matched Show, keyed by tmdb_data["show_title"].
    2. SyncJob warnings with matched:true (covers shows where show_title is absent from
       tmdb_data, e.g. episodes that weren't created as stubs or had tmdb_data overwritten).
    """

    # Fetch all shows in the system to build a db_id -> Show mapping
    # This allows us to map any database show.id to its tmdb_id dynamically,
    # correcting any legacy/already-stamped warning entries where matched_show_id was show.id.
    shows_res = await db.execute(select(Show.id, Show.tmdb_id, Show.tvdb_id, Show.title))
    show_id_map = {
        row.id: {
            "tmdb_id": row.tmdb_id,
            "tvdb_id": row.tvdb_id,
            "title": row.title,
        }
        for row in shows_res.all()
    }

    seen: dict[str, dict] = {}

    # Source 1: episodes linked to matched shows (TMDB or TVDB), keyed by show_title in tmdb_data
    result = await db.execute(
        select(
            Media.tmdb_data["show_title"].astext.label("show_title"),
            Show.tmdb_id.label("show_id"),
            Show.tvdb_id,
            Show.title.label("show_title_matched"),
        )
        .join(Collection, Collection.media_id == Media.id)
        .join(Show, Show.id == Media.show_id)
        .where(
            Collection.user_id == current_user.id,
            Media.media_type == MediaType.episode,
            Media.show_id.isnot(None),
            (Show.tvdb_id.isnot(None) | Show.tmdb_id.isnot(None)),
            Media.tmdb_data["show_title"].astext.isnot(None),
        )
        .distinct()
    )
    for row in result.all():
        key = (row.show_title or "").lower()
        if key and key not in seen:
            seen[key] = {
                "show_title": row.show_title,
                "show_id": row.show_id,
                "tvdb_id": row.tvdb_id,
                "show_title_matched": row.show_title_matched,
            }

    # Source 2: SyncJob warnings stamped with matched:true (fallback for missing show_title)
    jobs_res = await db.execute(
        select(SyncJob.warnings).where(
            SyncJob.user_id == current_user.id,
            SyncJob.status == SyncStatus.completed,
            SyncJob.warnings.isnot(None),
        ).order_by(SyncJob.created_at.desc()).limit(10)
    )
    for (warnings,) in jobs_res.all():
        if not warnings:
            continue
        for w in warnings:
            if not w.get("matched"):
                continue
            title = w.get("series_name") or w.get("title")
            if not title:
                continue
            key = title.lower()
            if key not in seen:
                legacy_show_id = w.get("matched_show_id")
                matched_tvdb_id = w.get("matched_tvdb_id")
                matched_show_id = legacy_show_id

                if legacy_show_id in show_id_map:
                    show_info = show_id_map[legacy_show_id]
                    # Only map if titles match (case-insensitive) or tmdb_id matches, preventing collisions
                    db_title = show_info["title"].lower()
                    matched_title = (w.get("matched_show_title") or "").lower()
                    if db_title == key or db_title == matched_title or show_info["tmdb_id"] == legacy_show_id:
                        matched_show_id = show_info["tmdb_id"]
                        if show_info["tvdb_id"]:
                            matched_tvdb_id = show_info["tvdb_id"]

                seen[key] = {
                    "show_title": title,
                    "show_id": matched_show_id,
                    "tvdb_id": matched_tvdb_id,
                    "show_title_matched": w.get("matched_show_title"),
                }

    return list(seen.values())
