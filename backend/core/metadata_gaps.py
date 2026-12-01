"""Fill in TMDB details the stats read but that some paths never stored.

Several ways a film or show gets into Watchd store only part of its TMDB
record (a manual cinema watch, a collection add, a TMDB hiccup during a
sync), and nothing went back for the rest. The stats then quietly leave the
title out: a film with no cast, crew or studios; a show with no network.

Once a day this finds films with no credits and shows with no networks and
fetches them. A title TMDB still can't fill is tried again after a week.
An edition (tmdb_data["edition_of"]) borrows its film's credits instead.
"""
from __future__ import annotations

import asyncio
from datetime import date, timedelta

from sqlalchemy import or_, select

FIRST_RUN_DELAY = 25 * 60
EVERY = 24 * 60 * 60
RETRY_AFTER = timedelta(days=7)
CHECKED = "gaps_checked"
# Not runtime, IMDb rating or ids: those are the edition's own.
BORROWED = ("credits", "production_companies", "cast", "release_dates", "status", "tagline", "adult")


def due(tmdb_data: dict | None, key: str, today: date) -> bool:
    """Whether a record lacking `key` should be fetched again today."""
    data = tmdb_data or {}
    if key in data:
        return False
    try:
        checked = date.fromisoformat(data.get(CHECKED) or "")
    except ValueError:
        return True
    return today - checked >= RETRY_AFTER


async def fill_gaps(db, api_key: str, today: date | None = None) -> tuple[int, int]:
    """Fetch what's missing. Returns (films filled, shows filled)."""
    from core import tmdb
    from core.enrichment import enrich_media
    from models.media import Media, MediaType
    from models.show import Show

    today = today or date.today()
    films = (await db.execute(
        select(Media).where(
            Media.media_type == MediaType.movie, Media.tmdb_id.is_not(None),
            or_(Media.tmdb_data.is_(None), ~Media.tmdb_data.has_key("credits")),
        )
    )).scalars().all()
    filled_films = 0
    for media in films:
        if not due(media.tmdb_data, "credits", today):
            continue
        base_id = (media.tmdb_data or {}).get("edition_of")
        if base_id:
            # An edition (Extended, Director's Cut...) has its own title and
            # runtime but shares its film's people: borrow them from the film.
            base = (await db.execute(
                select(Media.tmdb_data).where(
                    Media.media_type == MediaType.movie, Media.tmdb_id == int(base_id),
                    Media.tmdb_data.has_key("credits"),
                ).limit(1)
            )).scalar_one_or_none()
            if base:
                media.tmdb_data = {
                    **(media.tmdb_data or {}),
                    **{k: base[k] for k in BORROWED if k in base},
                }
                filled_films += 1
            continue
        before = dict(media.tmdb_data or {})
        await enrich_media(media, api_key=api_key)
        after = media.tmdb_data or {}
        # enrich_media replaces tmdb_data; keep what other jobs stored (IMDb rating...).
        media.tmdb_data = {**before, **after, CHECKED: today.isoformat()}
        if "credits" in after:
            filled_films += 1

    shows = (await db.execute(
        select(Show).where(
            Show.tmdb_id.is_not(None),
            or_(Show.tmdb_data.is_(None), ~Show.tmdb_data.has_key("networks")),
        )
    )).scalars().all()
    filled_shows = 0
    sem = asyncio.Semaphore(5)

    async def fetch(show):
        async with sem:
            try:
                return await tmdb.get_show(show.tmdb_id, api_key=api_key)
            except Exception:  # noqa: BLE001
                return None

    shows = [s for s in shows if due(s.tmdb_data, "networks", today)]
    results = await asyncio.gather(*(fetch(s) for s in shows))
    for show, data in zip(shows, results):
        extra = {CHECKED: today.isoformat()}
        if data:
            extra["networks"] = data.get("networks", [])
            if not (show.tmdb_data or {}).get("genres"):
                extra["genres"] = [g["name"] for g in data.get("genres", [])]
            filled_shows += 1
        show.tmdb_data = {**(show.tmdb_data or {}), **extra}
    await db.commit()
    return filled_films, filled_shows


async def metadata_gaps_loop(session_factory) -> None:
    from models.users import User
    from routers.media import check_tmdb_key, get_user_tmdb_key

    await asyncio.sleep(FIRST_RUN_DELAY)
    while True:
        try:
            async with session_factory() as db:
                api_key = None
                for uid in (await db.execute(select(User.id).order_by(User.id))).scalars().all():
                    key = await get_user_tmdb_key(db, uid)
                    if check_tmdb_key(key):
                        api_key = key
                        break
                if api_key:
                    films, shows = await fill_gaps(db, api_key)
                    if films or shows:
                        print(f"metadata gaps: filled {films} films, {shows} shows")
        except Exception as e:  # noqa: BLE001
            print(f"metadata gaps: check failed: {e}")
        await asyncio.sleep(EVERY)
