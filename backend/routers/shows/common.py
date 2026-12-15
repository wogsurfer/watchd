"""Shared helpers for the show endpoints: cast and crew, TVDB key and seasons,
hidden seasons and the show serialiser."""

import asyncio
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
import os


from models.show import Show as ShowModel
from models.users import UserSettings
from models.episode_order import EpisodeOrderMapping
from routers.media import _extract_show_content_rating

from core import cast_split
from core import tmdb
from core import tvdb as tvdb_client
from core.translations import (
    get_user_metadata_language,
)


def _format_show_crew(data: dict) -> list[dict]:
    """Flatten TMDB aggregate episode crew into person/job credits."""
    crew = []
    seen = set()
    for person in (data.get("aggregate_credits") or {}).get("crew", []):
        person_id = person.get("id")
        if not person_id or not person.get("name"):
            continue
        for credit in person.get("jobs", []):
            job = credit.get("job")
            if not job or (person_id, job) in seen:
                continue
            seen.add((person_id, job))
            crew.append({
                "tmdb_id": person_id,
                "name": person["name"],
                "job": job,
                "department": person.get("department"),
                "profile_path": tmdb.poster_url(person.get("profile_path"), size="w185"),
                # This job's own episodes, never their total across every job.
                "episode_count": credit.get("episode_count") or None,
            })

    # TMDB lists show creators separately from aggregate episode crew.
    for creator in data.get("created_by", []):
        person_id = creator.get("id")
        if not person_id or not creator.get("name") or (person_id, "Creator") in seen:
            continue
        seen.add((person_id, "Creator"))
        crew.append({
            "tmdb_id": person_id,
            "name": creator["name"],
            "job": "Creator",
            "department": "Creator",
            "profile_path": tmdb.poster_url(creator.get("profile_path"), size="w185"),
            "episode_count": None,
        })
    return crew


async def _show_cast(show, data: dict, api_key: str | None, db: AsyncSession) -> tuple[list[dict], list[dict]]:
    """Cast and guest stars by who was a regular in any season (core.cast_split),
    kept on a local show; TMDB's latest-season split if the seasons can't be read."""
    if show is not None and cast_split.is_fresh(show.tmdb_data, show.status):
        split = show.tmdb_data["cast_split"]
        return split["cast"], split["guest_stars"]
    split = await cast_split.build(data.get("id") or (show.tmdb_id if show else None), data, api_key)
    if not split:
        return _format_aggregate_show_cast(data)
    if show is not None:
        show.tmdb_data = {**(show.tmdb_data or {}), "cast_split": split}
        await db.commit()
    return split["cast"], split["guest_stars"]


def _format_aggregate_show_cast(data: dict) -> tuple[list[dict], list[dict]]:
    """Build cast and guest-star lists from one aggregate TMDB response."""
    credits = data.get("credits") or {}
    main_cast_ids = {
        person.get("id") for person in credits.get("cast", []) if person.get("id")
    }
    aggregate_cast = (data.get("aggregate_credits") or {}).get("cast", [])

    if not aggregate_cast:
        cast = [
            {
                "tmdb_id": person.get("id"),
                "name": person.get("name"),
                "character": person.get("character"),
                "profile_path": tmdb.poster_url(person.get("profile_path")),
                "episode_count": None,
            }
            for person in credits.get("cast", [])
            if person.get("id") and person.get("name")
        ]
        return cast, []

    cast, guest_stars = [], []
    for person in aggregate_cast:
        person_id = person.get("id")
        if not person_id or not person.get("name"):
            continue
        roles = person.get("roles") or []
        characters = list(dict.fromkeys(
            role["character"] for role in roles
            if role.get("character")
        ))
        entry = {
            "tmdb_id": person_id,
            "name": person["name"],
            "character": " / ".join(characters),
            "profile_path": tmdb.poster_url(person.get("profile_path")),
            "episode_count": person.get("total_episode_count") or sum(
                role.get("episode_count", 0) for role in roles
            ),
        }
        (cast if person_id in main_cast_ids else guest_stars).append(entry)

    if not main_cast_ids:
        all_cast = sorted(
            cast + guest_stars,
            key=lambda person: person["episode_count"],
            reverse=True,
        )
        cast, guest_stars = all_cast[:12], all_cast[12:]

    cast.sort(key=lambda person: person["episode_count"], reverse=True)
    guest_stars.sort(key=lambda person: person["episode_count"], reverse=True)
    return cast, guest_stars


async def get_user_tvdb_key(db: AsyncSession, user_id: int) -> str | None:
    from models.global_settings import GlobalSettings
    result = await db.execute(select(UserSettings).where(UserSettings.user_id == user_id))
    s = result.scalar_one_or_none()
    if s and s.tvdb_api_key:
        return s.tvdb_api_key
    gs_result = await db.execute(select(GlobalSettings).where(GlobalSettings.id == 1))
    gs = gs_result.scalar_one_or_none()

    if gs and gs.tvdb_api_key:
        return gs.tvdb_api_key

    return os.getenv("TVDB_API_KEY")


async def _enrich_tvdb_seasons(
    seasons: list[dict],
    mappings: list[EpisodeOrderMapping],
    *,
    tvdb_api_key: str,
    tvdb_language: str | None,
    series_tmdb_id: int | None,
    tmdb_api_key: str | None,
    metadata_language: str | None,
) -> tuple[list[dict], dict]:
    """Add translated TVDB metadata and TMDB ratings to TVDB seasons."""
    semaphore = asyncio.Semaphore(5)
    tvdb_metadata: dict[int, dict] = {}
    tmdb_show: dict = {}

    async def fetch_tvdb_season(season: dict) -> None:
        season_id = season.get("id")
        season_number = season.get("season_number")
        if season_id is None or season_number is None:
            return
        try:
            async with semaphore:
                raw = await tvdb_client.get_season(season_id, tvdb_api_key)
            tvdb_metadata[season_number] = tvdb_client.format_season(
                raw,
                language=tvdb_language,
            )
        except Exception:
            pass

    async def fetch_tmdb_show() -> None:
        nonlocal tmdb_show
        if series_tmdb_id is None or not tmdb_api_key:
            return
        try:
            tmdb_show = await tmdb.get_show(
                series_tmdb_id,
                tmdb_api_key,
                language=metadata_language,
            )
        except Exception:
            pass

    await asyncio.gather(
        *(fetch_tvdb_season(season) for season in seasons),
        fetch_tmdb_show(),
    )

    tmdb_seasons = {
        season.get("season_number"): season
        for season in (tmdb_show.get("seasons") or [])
        if season.get("season_number") is not None
    }
    mapping_counts: dict[int, dict[int, int]] = {}
    for mapping in mappings:
        if (
            mapping.tvdb_season_number is None
            or mapping.tmdb_season_number is None
        ):
            continue
        counts = mapping_counts.setdefault(mapping.tvdb_season_number, {})
        counts[mapping.tmdb_season_number] = (
            counts.get(mapping.tmdb_season_number, 0) + 1
        )

    enriched = []
    for season in seasons:
        season_number = season.get("season_number")
        tvdb_season = tvdb_metadata.get(season_number, {})
        candidates = mapping_counts.get(season_number, {})
        tmdb_season_number = (
            max(
                candidates,
                key=lambda candidate: (
                    candidates[candidate],
                    candidate == season_number,
                    -abs(candidate - season_number),
                ),
            )
            if candidates
            else season_number
        )
        tmdb_season = tmdb_seasons.get(tmdb_season_number, {})
        enriched.append({
            **season,
            "name": tvdb_season.get("name") or season.get("name"),
            "overview": (
                tvdb_season.get("overview")
                or tmdb_season.get("overview")
                or season.get("overview")
            ),
            "poster_path": (
                tvdb_season.get("poster_path")
                or season.get("poster_path")
            ),
            "air_date": (
                tvdb_season.get("air_date")
                or season.get("air_date")
                or tmdb_season.get("air_date")
            ),
            "tmdb_rating": tmdb_season.get("vote_average"),
        })
    return enriched, tmdb_show


def keep_chosen_season_posters(old_seasons: list | None, new_seasons: list) -> list:
    """Carry a season poster picked by hand (marked poster_locked, e.g. where
    TMDB's only one is a foreign DVD cover) over a refresh from TMDB."""
    chosen = {
        s.get("season_number"): s["poster_path"]
        for s in old_seasons or []
        if isinstance(s, dict) and s.get("poster_locked") and s.get("poster_path")
    }
    for s in new_seasons:
        if s.get("season_number") in chosen:
            s["poster_path"] = chosen[s["season_number"]]
            s["poster_locked"] = True
    return new_seasons


def outside_hidden(item: dict | None, hidden: list) -> dict | None:
    """A season or episode from TMDB, or None when it sits in a season taken
    out of the show by hand (tmdb_data.hidden_seasons, e.g. a spin-off TMDB
    filed as a season, like Red vs. Blue's Family Shatters)."""
    if not item or item.get("season_number") in hidden:
        return None
    return item


def format_show(show: ShowModel) -> dict:
    return {
        "id": show.id,
        "tmdb_id": show.tmdb_id,
        "tvdb_id": show.tvdb_id,
        "type": "series",
        "title": show.title,
        "original_title": show.original_title,
        "overview": show.overview,
        "poster_path": show.poster_path,
        "backdrop_path": show.backdrop_path,
        "tmdb_rating": show.tmdb_rating,
        "imdb_rating": (show.tmdb_data or {}).get("imdb_rating"),
        "status": show.status,
        "tagline": show.tagline,
        "first_air_date": show.first_air_date,
        "last_air_date": show.last_air_date,
        "genres": [g["name"] if isinstance(g, dict) else g for g in (show.tmdb_data or {}).get("genres", [])],
        "seasons_meta": (show.tmdb_data or {}).get("seasons", []),
        "networks": [
            {
                **n,
                "logo_path": tmdb.poster_url(n.get("logo_path")),
            }
            for n in (show.tmdb_data or {}).get("networks", [])
        ],
        "original_language": (show.tmdb_data or {}).get("original_language"),
        "adult": (show.tmdb_data or {}).get("adult", False),
    }

async def build_show_info(
    show: ShowModel,
    db: AsyncSession,
    user_id: int,
    *,
    tmdb_data: dict | None = None,
) -> dict:
    """Build consistent show metadata using Watchd + TMDB + TVDB."""
    show_info = format_show(show)

    show_info["genres"] = [
        g
        for g in show_info.get("genres", [])
        if g.lower() not in {"family", "kids", "children"}
    ]

    # TVDB is the source of truth for show genres.
    tvdb_api_key = await get_user_tvdb_key(db, user_id)
    metadata_lang = await get_user_metadata_language(db, user_id)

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

            show_info["genres"] = [
                g
                for g in tvdb_formatted.get("genres", [])
                if g.lower() not in {"family", "kids", "children"}
            ]
        except Exception as e:
            print(f"TVDB genre fetch failed for {show.tvdb_id}: {e}")

    # Use live TMDB data for fields that should reflect the selected
    # metadata language.
    if tmdb_data:
        for field, tmdb_key in [
            ("title", "name"),
            ("overview", "overview"),
            ("tagline", "tagline"),
        ]:
            value = tmdb_data.get(tmdb_key)
            if value:
                show_info[field] = value

        if tmdb_data.get("networks"):
            show_info["networks"] = [
                {
                    "id": n["id"],
                    "name": n["name"],
                    "logo_path": tmdb.poster_url(n.get("logo_path"), size="w500")
                    if n.get("logo_path")
                    else None,
                    "origin_country": n.get("origin_country"),
                }
                for n in tmdb_data.get("networks", [])
            ]

        show_info["age_rating"] = _extract_show_content_rating(tmdb_data)

        if tmdb_data.get("external_ids"):
            show_info["imdb_id"] = tmdb_data["external_ids"].get("imdb_id")

        show_info["original_language"] = (
            show_info.get("original_language")
            or tmdb_data.get("original_language")
        )

        show_info["adult"] = tmdb_data.get(
            "adult",
            show_info.get("adult", False),
        )

    return show_info
