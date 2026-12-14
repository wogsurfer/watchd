"""Matching and unmatching shows the sync couldn't identify."""

import asyncio
import logging
from fastapi import Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, update, func
from sqlalchemy.orm import selectinload
from sqlalchemy.orm.attributes import flag_modified

from db import get_db
from models.media import Media
from models.show import Show
from models.collection import Collection, CollectionFile
from models.users import User, UserSettings
from models.sync import SyncJob, SyncStatus
from models.base import MediaType
from core import tmdb

from dependencies import get_current_user
logger = logging.getLogger("uvicorn.error")

from routers.sync._router import router

from routers.sync.common import (
    _get_effective_tmdb_key,
)

# ── Unmatched show matching ───────────────────────────────────────────────────

class MatchUnmatchedBody(BaseModel):
    show_title: str
    tmdb_id: int | None = None
    tvdb_id: int | None = None


@router.post("/match-unmatched-show")
async def match_unmatched_show(
    body: MatchUnmatchedBody,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Link unmatched local episodes (no tmdb_id/show_id) to a TMDB or TVDB show."""
    if not body.tmdb_id and not body.tvdb_id:
        raise HTTPException(status_code=400, detail="Either tmdb_id or tvdb_id is required")

    from sqlalchemy import func as sa_func

    ep_result = await db.execute(
        select(Media)
        .join(Collection, Collection.media_id == Media.id)
        .where(
            Collection.user_id == current_user.id,
            Media.tmdb_id.is_(None),
            Media.show_id.is_(None),
            Media.media_type == MediaType.episode,
            sa_func.lower(Media.tmdb_data["show_title"].astext) == body.show_title.lower(),
        )
        .distinct()
    )
    episodes = ep_result.scalars().all()
    if not episodes:
        # Episodes may already be linked (matched in a previous session before warning stamping
        # existed). Detect that case: find any matched episode for this show_title and stamp
        # warnings so the panel reflects the existing match.
        already_matched_result = await db.execute(
            select(Media)
            .join(Collection, Collection.media_id == Media.id)
            .where(
                Collection.user_id == current_user.id,
                Media.show_id.isnot(None),
                Media.media_type == MediaType.episode,
                sa_func.lower(Media.tmdb_data["show_title"].astext) == body.show_title.lower(),
            )
            .options(selectinload(Media.show))
            .limit(1)
        )
        already_matched_ep = already_matched_result.scalar_one_or_none()
        if already_matched_ep and already_matched_ep.show:
            target_show = already_matched_ep.show
            # Stamp warnings for shows that were matched before stamping was introduced
            title_lower = body.show_title.lower()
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
                    if w.get("matched"):
                        new_warnings.append(w)
                        continue
                    if (
                        (w.get("series_name") or "").lower() == title_lower
                        or (w.get("title") or "").lower() == title_lower
                    ):
                        new_warnings.append({
                            **w,
                            "matched": True,
                            "matched_tvdb_id": target_show.tvdb_id,
                            "matched_show_id": target_show.tmdb_id,
                            "matched_show_title": target_show.title,
                        })
                        changed = True
                    else:
                        new_warnings.append(w)
                if changed:
                    job.warnings = new_warnings
                    flag_modified(job, "warnings")
            await db.commit()
            return {
                "status": "ok",
                "matched": 0,
                "skipped": 0,
                "tvdb_id": target_show.tvdb_id,
                "show_id": target_show.tmdb_id,
            }

        # Locate stub episodes via source_id recorded in SyncJob warnings.
        # Scan all warnings (stamped or not) — once all episode warnings are stamped,
        # the unmatched-only filter would find nothing and we'd never reach the TVDB/TMDB path.
        title_lower = body.show_title.lower()
        stub_source_ids: list[str] = []
        stub_warn_res = await db.execute(
            select(SyncJob.warnings).where(
                SyncJob.user_id == current_user.id,
                SyncJob.status == SyncStatus.completed,
                SyncJob.warnings.isnot(None),
            ).order_by(SyncJob.created_at.desc())
        )
        for (warnings,) in stub_warn_res.all():
            if not warnings:
                continue
            for w in warnings:
                warn_title = (w.get("series_name") or "").lower()
                if warn_title == title_lower and w.get("source_id"):
                    stub_source_ids.append(str(w["source_id"]))
        if stub_source_ids:
            stub_ep_res = await db.execute(
                select(Media)
                .join(Collection, Collection.media_id == Media.id)
                .join(CollectionFile, CollectionFile.collection_id == Collection.id)
                .where(
                    Collection.user_id == current_user.id,
                    CollectionFile.source_id.in_(stub_source_ids),
                    Media.media_type == MediaType.episode,
                )
                .options(selectinload(Media.show))
                .distinct()
            )
            stub_episodes = stub_ep_res.scalars().all()
            # Use all stub episodes for matching, including any already linked to a stale show.
            episodes = stub_episodes

        if not episodes:
            raise HTTPException(status_code=404, detail="No unmatched episodes found for this show title")

    from collections import defaultdict
    seasons_map: dict[int, list] = defaultdict(list)
    for ep in episodes:
        if ep.season_number is not None:
            seasons_map[ep.season_number].append(ep)

    matched = 0
    skipped = 0
    sem = asyncio.Semaphore(10)

    if body.tvdb_id:
        # ── TVDB path ──────────────────────────────────────────────────────
        from core import tvdb as tvdb_client
        from routers.shows import get_user_tvdb_key

        tvdb_api_key = await get_user_tvdb_key(db, current_user.id)
        if not tvdb_api_key:
            raise HTTPException(status_code=400, detail="TVDB API key required")

        # Find or create Show row keyed by tvdb_id
        target_show_result = await db.execute(select(Show).where(Show.tvdb_id == body.tvdb_id))
        target_show = target_show_result.scalar_one_or_none()
        try:
            raw = await tvdb_client.get_series(body.tvdb_id, tvdb_api_key)
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"Could not fetch show from TVDB: {e}")
        show_fmt = tvdb_client.format_series(raw)
        if not target_show:
            target_show = Show(
                tvdb_id=body.tvdb_id,
                tmdb_id=None,
                title=show_fmt["title"] or body.show_title,
                original_title=show_fmt.get("original_title"),
                overview=show_fmt.get("overview"),
                poster_path=show_fmt.get("poster_path"),
                backdrop_path=show_fmt.get("backdrop_path"),
                status=show_fmt.get("status"),
                first_air_date=show_fmt.get("first_air_date"),
                last_air_date=show_fmt.get("last_air_date"),
                tmdb_data={"seasons": show_fmt.get("seasons", []), "genres": show_fmt.get("genres", []), "source": "tvdb"},
            )
            db.add(target_show)
            await db.flush()
        else:
            target_show.title = show_fmt["title"] or body.show_title or target_show.title
            target_show.original_title = show_fmt.get("original_title") or target_show.original_title
            target_show.overview = show_fmt.get("overview") or target_show.overview
            target_show.poster_path = show_fmt.get("poster_path") or target_show.poster_path
            target_show.backdrop_path = show_fmt.get("backdrop_path") or target_show.backdrop_path
            target_show.status = show_fmt.get("status") or target_show.status
            target_show.first_air_date = show_fmt.get("first_air_date") or target_show.first_air_date
            target_show.last_air_date = show_fmt.get("last_air_date") or target_show.last_air_date
            target_show.tmdb_data = {"seasons": show_fmt.get("seasons", []), "genres": show_fmt.get("genres", []), "source": "tvdb"}

        async def _enrich_season_tvdb(season_number: int, season_episodes: list) -> None:
            nonlocal matched, skipped
            async with sem:
                try:
                    raw_eps = await tvdb_client.get_series_episodes(body.tvdb_id, season_number, tvdb_api_key)
                except Exception:
                    for media in season_episodes:
                        media.show_id = target_show.id
                    skipped += len(season_episodes)
                    return
                ep_map = {e.get("number"): e for e in raw_eps}
                for media in season_episodes:
                    media.show_id = target_show.id
                    ep = ep_map.get(media.episode_number)
                    if ep:
                        tvdb_ep_id = ep.get("id")
                        # Store TVDB episode ID in tmdb_id column for ActionBar compatibility
                        if tvdb_ep_id:
                            media.tmdb_id = tvdb_ep_id
                        media.title = ep.get("name") or media.title
                        media.overview = ep.get("overview")
                        if ep.get("image"):
                            media.poster_path = tvdb_client._image_url(ep["image"])
                        media.release_date = ep.get("aired")
                        media.tmdb_data = {**(media.tmdb_data or {}), "runtime": ep.get("runtime"), "tvdb_episode_id": tvdb_ep_id, "source": "tvdb"}
                        matched += 1
                    else:
                        skipped += 1

        await asyncio.gather(*[_enrich_season_tvdb(sn, eps) for sn, eps in seasons_map.items()])

    else:
        # ── TMDB path (original behaviour) ────────────────────────────────
        settings_result = await db.execute(select(UserSettings).where(UserSettings.user_id == current_user.id))
        settings = settings_result.scalar_one_or_none()
        tmdb_api_key = await _get_effective_tmdb_key(db, settings)
        if not tmdb_api_key:
            raise HTTPException(status_code=400, detail="TMDB API key required")

        try:
            show_data = await tmdb.get_show(body.tmdb_id, api_key=tmdb_api_key)
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"Could not fetch show from TMDB: {e}")
        seasons_meta = [
            {
                "season_number": s["season_number"],
                "name": s.get("name"),
                "overview": s.get("overview"),
                "poster_path": tmdb.poster_url(s.get("poster_path")),
                "episode_count": s.get("episode_count"),
                "air_date": s.get("air_date"),
            }
            for s in show_data.get("seasons", [])
        ]

        # Prefer an existing show that shares the TVDB cross-reference from TMDB external_ids.
        # This consolidates TMDB matches with auto-matched TVDB shows so both versions of
        # the same Plex show (e.g. color + B&W) end up on the same show page.
        tmdb_tvdb_id = (show_data.get("external_ids") or {}).get("tvdb_id")
        target_show = None
        if tmdb_tvdb_id:
            tvdb_cross_result = await db.execute(select(Show).where(Show.tvdb_id == tmdb_tvdb_id))
            target_show = tvdb_cross_result.scalar_one_or_none()

        if target_show is not None:
            # Found a TVDB-matched show to consolidate with.
            # Clear tmdb_id from any stale TMDB-only show that previously claimed this TMDB ID,
            # then re-home its episodes to target_show so they aren't orphaned.
            if target_show.tmdb_id != body.tmdb_id:
                displaced_result = await db.execute(select(Show).where(Show.tmdb_id == body.tmdb_id))
                displaced_show = displaced_result.scalar_one_or_none()
                if displaced_show and displaced_show.id != target_show.id:
                    await db.execute(
                        update(Media).where(Media.show_id == displaced_show.id).values(show_id=target_show.id)
                    )
                    displaced_show.tmdb_id = None
            target_show.tmdb_id = body.tmdb_id
        else:
            tmdb_show_result = await db.execute(select(Show).where(Show.tmdb_id == body.tmdb_id))
            target_show = tmdb_show_result.scalar_one_or_none()

        if not target_show:
            target_show = Show(
                tmdb_id=body.tmdb_id,
                title=show_data.get("name") or show_data.get("original_name"),
                original_title=show_data.get("original_name"),
                overview=show_data.get("overview"),
                poster_path=tmdb.poster_url(show_data.get("poster_path")),
                backdrop_path=tmdb.poster_url(show_data.get("backdrop_path"), size="w1280"),
                tmdb_rating=show_data.get("vote_average"),
                status=show_data.get("status"),
                tagline=show_data.get("tagline"),
                first_air_date=show_data.get("first_air_date"),
                last_air_date=show_data.get("last_air_date"),
                tmdb_data={**show_data, "seasons": seasons_meta, "genres": [g["name"] if isinstance(g, dict) else g for g in show_data.get("genres", [])]},
            )
            db.add(target_show)
            await db.flush()
        else:
            # Refresh metadata in case it has stale data from a previous wrong match.
            target_show.title = show_data.get("name") or show_data.get("original_name") or target_show.title
            target_show.original_title = show_data.get("original_name") or target_show.original_title
            target_show.overview = show_data.get("overview") or target_show.overview
            target_show.poster_path = tmdb.poster_url(show_data.get("poster_path")) or target_show.poster_path
            target_show.backdrop_path = tmdb.poster_url(show_data.get("backdrop_path"), size="w1280") or target_show.backdrop_path
            target_show.tmdb_rating = show_data.get("vote_average") or target_show.tmdb_rating
            target_show.status = show_data.get("status") or target_show.status
            target_show.tagline = show_data.get("tagline") or target_show.tagline
            target_show.first_air_date = show_data.get("first_air_date") or target_show.first_air_date
            target_show.last_air_date = show_data.get("last_air_date") or target_show.last_air_date
            target_show.tmdb_data = {**show_data, "seasons": seasons_meta}

        async def _enrich_season(season_number: int, season_episodes: list) -> None:
            nonlocal matched, skipped
            async with sem:
                try:
                    season_data = await tmdb.get_season(body.tmdb_id, season_number, api_key=tmdb_api_key)
                except Exception:
                    skipped += len(season_episodes)
                    return
                ep_map = {ep["episode_number"]: ep for ep in season_data.get("episodes", [])}
                for media in season_episodes:
                    media.show_id = target_show.id
                    ep = ep_map.get(media.episode_number)
                    if ep:
                        media.tmdb_id = ep.get("id") or media.tmdb_id
                        media.title = ep.get("name") or media.title
                        media.overview = ep.get("overview")
                        media.poster_path = tmdb.poster_url(ep.get("still_path"), size="w500")
                        media.release_date = ep.get("air_date")
                        media.tmdb_rating = ep.get("vote_average")
                        media.tmdb_data = {"runtime": ep.get("runtime"), "cast": []}
                        matched += 1
                    else:
                        media.show_id = target_show.id
                        skipped += 1

        await asyncio.gather(*[_enrich_season(sn, eps) for sn, eps in seasons_map.items()])

    # Stamp the matched state into all relevant SyncJob warnings so the panel
    # reflects the match immediately without a re-sync.
    title_lower = body.show_title.lower()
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
                (w.get("series_name") or "").lower() == title_lower
                or (w.get("title") or "").lower() == title_lower
            ):
                new_warnings.append({
                    **w,
                    "matched": True,
                    "matched_tvdb_id": body.tvdb_id,
                    "matched_show_id": target_show.tmdb_id if target_show else None,
                    "matched_show_title": target_show.title if target_show else None,
                })
                changed = True
            else:
                new_warnings.append(w)
        if changed:
            job.warnings = new_warnings
            flag_modified(job, "warnings")
    await db.commit()

    return {
        "status": "ok",
        "matched": matched,
        "skipped": skipped,
        "tvdb_id": body.tvdb_id,
        "show_id": target_show.tmdb_id if target_show else None,
    }


@router.post("/heal-stub-show-titles")
async def heal_stub_show_titles(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Backfill tmdb_data['show_title'] for stub episodes that have it NULL,
    using series_name from SyncJob warnings matched via CollectionFile source_id."""
    warn_res = await db.execute(
        select(SyncJob.warnings).where(
            SyncJob.user_id == current_user.id,
            SyncJob.warnings.isnot(None),
        )
    )
    # Build source_id → series_name map from all warnings
    source_to_title: dict[str, str] = {}
    for (warnings,) in warn_res.all():
        for w in (warnings or []):
            sn = w.get("series_name")
            sid = w.get("source_id")
            if sn and sid:
                source_to_title[str(sid)] = sn

    if not source_to_title:
        return {"status": "ok", "healed": 0}

    # Find stub episodes with NULL tmdb_data via those source_ids
    ep_res = await db.execute(
        select(Media, CollectionFile.source_id)
        .join(Collection, Collection.media_id == Media.id)
        .join(CollectionFile, CollectionFile.collection_id == Collection.id)
        .where(
            Collection.user_id == current_user.id,
            Media.media_type == MediaType.episode,
            Media.tmdb_data.is_(None),
            CollectionFile.source_id.in_(list(source_to_title.keys())),
        )
        .distinct()
    )
    healed = 0
    for media, source_id in ep_res.all():
        title = source_to_title.get(source_id)
        if title:
            media.tmdb_data = {"show_title": title}
            healed += 1

    await db.commit()
    return {"status": "ok", "healed": healed}


class UnmatchShowBody(BaseModel):
    show_title: str


@router.post("/unmatch-show")
async def unmatch_show(
    body: UnmatchShowBody,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Unlink stub episodes from their manually-matched Show row so they can be re-matched."""
    from sqlalchemy import func as sa_func

    ep_result = await db.execute(
        select(Media)
        .join(Collection, Collection.media_id == Media.id)
        .where(
            Collection.user_id == current_user.id,
            Media.media_type == MediaType.episode,
            Media.show_id.isnot(None),
            sa_func.lower(Media.tmdb_data["show_title"].astext) == body.show_title.lower(),
        )
        .distinct()
    )
    episodes = ep_result.scalars().all()
    if not episodes:
        # Fallback: find via source_ids from SyncJob warnings (tmdb_data may be NULL)
        title_lower_u = body.show_title.lower()
        src_warn_res = await db.execute(
            select(SyncJob.warnings).where(
                SyncJob.user_id == current_user.id,
                SyncJob.warnings.isnot(None),
            )
        )
        fallback_source_ids: list[str] = []
        for (warnings,) in src_warn_res.all():
            for w in (warnings or []):
                if (w.get("series_name") or w.get("title") or "").lower() == title_lower_u and w.get("source_id"):
                    fallback_source_ids.append(str(w["source_id"]))
        if fallback_source_ids:
            fb_res = await db.execute(
                select(Media)
                .join(Collection, Collection.media_id == Media.id)
                .join(CollectionFile, CollectionFile.collection_id == Collection.id)
                .where(
                    Collection.user_id == current_user.id,
                    Media.media_type == MediaType.episode,
                    CollectionFile.source_id.in_(fallback_source_ids),
                )
                .distinct()
            )
            episodes = fb_res.scalars().all()
    if not episodes:
        raise HTTPException(status_code=404, detail="No matched stub episodes found for this show title")

    show_ids_to_check: set[int] = set()
    for ep in episodes:
        if ep.show_id:
            show_ids_to_check.add(ep.show_id)
        ep.show_id = None
        ep.tmdb_id = None
        ep.overview = None
        ep.poster_path = None
        ep.release_date = None
        ep.tmdb_rating = None

    await db.commit()

    # Remove Show rows that are now orphaned (no remaining linked media).
    # TMDB-only shows (no tvdb_id) are deleted so a future match creates a fresh row
    # instead of reusing a show row that may have stale/wrong metadata.
    # TVDB-tagged shows are kept — they carry a canonical TVDB ID used elsewhere.
    for show_id in show_ids_to_check:
        remaining = await db.execute(
            select(func.count()).select_from(Media).where(Media.show_id == show_id)
        )
        if remaining.scalar_one() == 0:
            show_q = await db.execute(
                select(Show).where(Show.id == show_id, Show.tvdb_id.is_(None))
            )
            orphaned = show_q.scalar_one_or_none()
            if orphaned:
                await db.delete(orphaned)

    # Clear matched stamps from SyncJob warnings
    title_lower = body.show_title.lower()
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
            if w.get("matched") and (
                (w.get("series_name") or "").lower() == title_lower
                or (w.get("title") or "").lower() == title_lower
            ):
                cleared = {k: v for k, v in w.items() if not k.startswith("matched")}
                new_warnings.append(cleared)
                changed = True
            else:
                new_warnings.append(w)
        if changed:
            await db.execute(
                update(SyncJob).where(SyncJob.id == job.id).values(warnings=new_warnings)
            )
    await db.commit()

    return {"status": "ok", "unmatched": len(episodes)}
