"""Radarr/Sonarr requests."""

import httpx
import logging

logger = logging.getLogger(__name__)
from fastapi import Depends, Query, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func

from db import get_db
from models.base import MediaType
from models.media_request import MediaRequest, RequestStatus
from core.radarr import _base
from dependencies import get_current_user
from models.users import User, UserSettings
from models.show import Show as ShowModel

from routers.media._router import router

from routers.media.common import (
    _effective_radarr,
    _effective_sonarr,
    _get_global_settings,
    _shared_settings,
    get_user_tmdb_key,
)

@router.get("/request-status")
async def get_request_status(
    tmdb_id: int = Query(...),
    media_type: MediaType = Query(...),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Check whether a movie/series is already monitored in Radarr/Sonarr."""
    settings_q = await db.execute(select(UserSettings).where(UserSettings.user_id == current_user.id))
    settings = settings_q.scalar_one_or_none()
    gs = _shared_settings(current_user, await _get_global_settings(db))

    monitored = False

    try:
        if media_type == MediaType.movie:
            radarr_cfg = _effective_radarr(settings, gs)
            if not radarr_cfg:
                raise HTTPException(status_code=503, detail="Radarr not configured")
            url = _base(radarr_cfg.radarr_url)
            async with httpx.AsyncClient(timeout=5.0) as client:
                res = await client.get(
                    f"{url}/api/v3/movie/lookup",
                    params={"apiKey": radarr_cfg.radarr_token, "term": f"tmdb:{tmdb_id}"},
                )
                if res.status_code == 200:
                    for entry in res.json():
                        if entry.get("id"):
                            monitored = True
                            break

        elif media_type == MediaType.series:
            sonarr_cfg = _effective_sonarr(settings, gs)
            if not sonarr_cfg:
                raise HTTPException(status_code=503, detail="Sonarr not configured")
            tvdb_id: int | None = None
            show_q = await db.execute(select(ShowModel).where(ShowModel.tmdb_id == tmdb_id))
            show_row = show_q.scalar_one_or_none()
            if show_row and show_row.tmdb_data:
                tvdb_id = (show_row.tmdb_data.get("external_ids") or {}).get("tvdb_id")
            if not tvdb_id:
                from core import tmdb as tmdb_core
                tmdb_key = await get_user_tmdb_key(db, current_user.id)
                ext_ids = await tmdb_core.get_external_ids(tmdb_id, "tv", api_key=tmdb_key)
                tvdb_id = ext_ids.get("tvdb_id")
            if tvdb_id:
                url = _base(sonarr_cfg.sonarr_url)
                async with httpx.AsyncClient(timeout=5.0) as client:
                    res = await client.get(
                        f"{url}/api/v3/series/lookup",
                        params={"apiKey": sonarr_cfg.sonarr_token, "term": f"tvdb:{tvdb_id}"},
                    )
                    if res.status_code == 200:
                        for entry in res.json():
                            if entry.get("id"):
                                monitored = True
                                break

    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=503, detail="Service unavailable")

    return {"monitored": monitored}


@router.post("/{type}/{tmdb_id}/request")
async def request_media(
    type: MediaType,
    tmdb_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Request a movie (Radarr) or series (Sonarr)."""
    settings_q = await db.execute(
        select(UserSettings).where(UserSettings.user_id == current_user.id)
    )
    settings = settings_q.scalar_one_or_none()
    gs = _shared_settings(current_user, await _get_global_settings(db))

    async def _upsert_request(media_type_str: str, title: str, poster_path: str | None) -> dict:
        """Create or update a pending media request, return 202 response."""
        existing_q = await db.execute(
            select(MediaRequest).where(
                MediaRequest.user_id == current_user.id,
                MediaRequest.tmdb_id == tmdb_id,
                MediaRequest.media_type == media_type_str,
            )
        )
        existing = existing_q.scalar_one_or_none()
        if existing:
            if existing.status == RequestStatus.approved:
                raise HTTPException(status_code=409, detail="Already approved and added")
            existing.status = RequestStatus.pending
            existing.updated_at = func.now()
        else:
            db.add(MediaRequest(
                user_id=current_user.id,
                tmdb_id=tmdb_id,
                media_type=media_type_str,
                title=title,
                poster_path=poster_path,
                status=RequestStatus.pending,
            ))
        await db.commit()
        return {"status": "pending_approval", "message": "Request submitted for admin approval"}

    if type == MediaType.movie:
        radarr_cfg = _effective_radarr(settings, gs)
        if not radarr_cfg:
            raise HTTPException(status_code=400, detail="Radarr not configured in settings")

        uses_global = gs and radarr_cfg is gs and not current_user.is_admin
        if uses_global and gs.radarr_require_approval:
            tmdb_key = await get_user_tmdb_key(db, current_user.id)
            title, poster = "", None
            try:
                from core import tmdb as tmdb_core
                movie_data = await tmdb_core.get_movie(tmdb_id, api_key=tmdb_key)
                title = movie_data.get("title") or ""
                poster = tmdb_core.poster_url(movie_data.get("poster_path")) if movie_data.get("poster_path") else None
            except Exception: pass
            return await _upsert_request("movie", title, poster)

        from core import radarr
        try:
            res = await radarr.add_movie(
                url=radarr_cfg.radarr_url,
                token=radarr_cfg.radarr_token,
                tmdb_id=tmdb_id,
                title="",
                root_folder=radarr_cfg.radarr_root_folder,
                quality_profile_id=radarr_cfg.radarr_quality_profile,
                tags=radarr_cfg.radarr_tags
            )
            return res
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Radarr error: {e}")

    elif type == MediaType.series:
        sonarr_cfg = _effective_sonarr(settings, gs)
        if not sonarr_cfg:
            raise HTTPException(status_code=400, detail="Sonarr not configured in settings")

        uses_global = gs and sonarr_cfg is gs and not current_user.is_admin
        if uses_global and gs.sonarr_require_approval:
            tmdb_key = await get_user_tmdb_key(db, current_user.id)
            title, poster = "", None
            try:
                from core import tmdb as tmdb_core
                show_data = await tmdb_core.get_show(tmdb_id, api_key=tmdb_key)
                title = show_data.get("name") or ""
                poster = tmdb_core.poster_url(show_data.get("poster_path")) if show_data.get("poster_path") else None
            except Exception: pass
            return await _upsert_request("series", title, poster)

        from core import sonarr, tmdb
        try:
            tmdb_key = await get_user_tmdb_key(db, current_user.id)
            ext_ids = await tmdb.get_external_ids(tmdb_id, "tv", api_key=tmdb_key)
            tvdb_id = ext_ids.get("tvdb_id")

            if not tvdb_id:
                raise HTTPException(status_code=400, detail="Could not find TVDB ID for this show")

            res = await sonarr.add_series(
                url=sonarr_cfg.sonarr_url,
                token=sonarr_cfg.sonarr_token,
                tvdb_id=tvdb_id,
                root_folder=sonarr_cfg.sonarr_root_folder,
                quality_profile_id=sonarr_cfg.sonarr_quality_profile,
                tags=sonarr_cfg.sonarr_tags,
                season_folder=sonarr_cfg.sonarr_season_folder if sonarr_cfg.sonarr_season_folder is not None else True,
            )
            return res
        except Exception as e:
            if isinstance(e, HTTPException): raise e
            raise HTTPException(status_code=500, detail=f"Sonarr error: {e}")

    else:
        raise HTTPException(status_code=400, detail="Can only request movies or series")
