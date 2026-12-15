"""A show's awards from TVDB, with nominees named from TMDB credits."""

import asyncio
from fastapi import Depends, Query, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
import re
import time


from db import get_db
from models.users import User
from routers.media import get_user_tmdb_key

from dependencies import get_current_user
from core import award_data
from core.awards import TV_FAMILIES, credited, family as award_family, join_names, match_group, name_tv_awards, topic, topic_jobs, tv_record_rows
from core import wikidata
from core import tmdb
from core import tvdb as tvdb_client


from routers.shows._router import router

from routers.shows.common import (
    get_user_tvdb_key,
)

# ── TVDB Show Endpoints ─────────────────────────────────────────────────────

_PLAYING_RE = re.compile(r'For playing:?\s*"([^"]+)"', re.I)


def _norm_character(name: str) -> str:
    return re.sub(r"[^a-z0-9 ]", "", name.lower()).strip()


# (character, actor, episodes) per show for naming award nominees. Long-running
# shows have thousands of credits, so build the list once a day, not per visit.
_ROLES_TTL = 24 * 3600
_roles_cache: dict[int, tuple[float, list[tuple[str, str, int]]]] = {}


async def _show_roles(tmdb_id: int, tmdb_key: str | None) -> list[tuple[str, str, int]] | None:
    hit = _roles_cache.get(tmdb_id)
    if hit and time.time() - hit[0] < _ROLES_TTL:
        return hit[1]
    try:
        data = await tmdb.get_show(tmdb_id, api_key=tmdb_key)
    except Exception:
        return None
    roles: list[tuple[str, str, int]] = []
    for person in (data.get("aggregate_credits") or {}).get("cast") or []:
        for role in person.get("roles") or []:
            character = _norm_character(role.get("character") or "")
            if character:
                roles.append((character, person.get("name"), role.get("episode_count") or 0))
    _roles_cache[tmdb_id] = (time.time(), roles)
    return roles


_EPISODES_TTL = 24 * 3600
_episodes_cache: dict[int, tuple[float, dict[str, dict]]] = {}
_EPISODE_RE = re.compile(r'For episodes?:?\s*(.+)', re.I)


def _norm_episode(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (name or "").lower()).strip()


async def _show_episodes(tmdb_id: int, tmdb_key: str | None) -> dict[str, dict]:
    """Every episode of a show (with its crew) by normalised title, cached for a day."""
    cached = _episodes_cache.get(tmdb_id)
    if cached and time.time() - cached[0] < _EPISODES_TTL:
        return cached[1]
    show = await tmdb.get_show(tmdb_id, api_key=tmdb_key)
    semaphore = asyncio.Semaphore(5)

    async def season(number: int) -> list[dict]:
        async with semaphore:
            try:
                return (await tmdb.get_season(tmdb_id, number, api_key=tmdb_key)).get("episodes") or []
            except Exception:
                return []

    seasons = await asyncio.gather(*(season(s["season_number"]) for s in show.get("seasons") or [] if s.get("season_number") is not None))
    episodes = {_norm_episode(e.get("name")): e for eps in seasons for e in eps if e.get("name")}
    _episodes_cache[tmdb_id] = (time.time(), episodes)
    return episodes


async def _name_award_nominees(awards: list[dict], tmdb_id: int, tmdb_key: str | None) -> list[dict]:
    """Name TVDB's nominees: actors from the character they played, then
    whoever Wikidata names (which also adds Golden Globe and Emmy nominations
    TVDB lacks), then directors, writers and other crew from the credits of
    the episode named in the details ("For episode "Swing"")."""
    named = await _name_actors(awards, tmdb_id, tmdb_key)
    on_record = tv_record_rows(await _emmy_records(tmdb_id, tmdb_key))
    # Wikidata's copies of nominations on record would only be added twice.
    wd_rows = [w for w in await wikidata.tv_award_people(tmdb_id) if match_group(w, on_record, set()) is None]
    named = name_tv_awards(named, on_record + wd_rows)
    return await _name_crew(named, tmdb_id, tmdb_key)


async def _emmy_records(tmdb_id: int, tmdb_key: str | None) -> list[dict]:
    """The show's Primetime Emmy nominations on record (core.award_data)."""
    if not await award_data.ensure_loaded():
        return []
    try:
        show = await tmdb.get_show(tmdb_id, api_key=tmdb_key)
    except Exception:
        return []
    year = lambda d: int(d[:4]) if d and d[:4].isdigit() else None
    ended = (show.get("status") or "").lower() in {"ended", "canceled"}
    return award_data.show_records(
        {show.get("name"), show.get("original_name")} - {None},
        year(show.get("first_air_date")),
        year(show.get("last_air_date")) if ended else None,
    )


async def _name_crew(named: list[dict], tmdb_id: int, tmdb_key: str | None) -> list[dict]:
    # Casting isn't per episode: one team usually casts the whole show, so it
    # comes from the show's crew (those credited on most episodes).
    if any(not a.get("person_name") and topic(a.get("category_name")) == "casting" for a in named):
        try:
            show = await tmdb.get_show(tmdb_id, api_key=tmdb_key)
            casting = [
                (c["name"], j.get("episode_count") or 0)
                for c in (show.get("aggregate_credits") or {}).get("crew") or []
                for j in c.get("jobs") or [] if j.get("job") == "Casting"
            ]
            most = max((n for _, n in casting), default=0)
            team = list(dict.fromkeys(name for name, n in casting if most and n >= most * 0.8))
            if 0 < len(team) <= 3:
                named = [
                    {**a, "person_name": join_names(team), "name_inferred": True}
                    if not a.get("person_name") and topic(a.get("category_name")) == "casting" else a
                    for a in named
                ]
        except Exception:
            pass
    wanted = [
        i for i, a in enumerate(named)
        if not a.get("person_name") and topic_jobs(a.get("category_name"))
        and _EPISODE_RE.search(a.get("details") or "")
    ]
    if not wanted:
        return named
    try:
        episodes = await _show_episodes(tmdb_id, tmdb_key)
    except Exception:
        return named
    for i in wanted:
        award = named[i]
        titles = re.findall(r'"([^"]+)"', _EPISODE_RE.search(award["details"]).group(1))
        crew = [c for t in titles for c in (episodes.get(_norm_episode(t)) or {}).get("crew") or []]
        people = credited(crew, award["category_name"])
        if people:
            named[i] = {**award, "person_name": join_names([p["name"] for p in people]), "name_inferred": True}
    return named


async def _name_actors(awards: list[dict], tmdb_id: int, tmdb_key: str | None) -> list[dict]:
    """TVDB nominees carry no person, only "For playing "X"" in the details,
    so match that character against the show's full TMDB cast (guest stars
    included) to name the actor."""
    wanted = [a for a in awards if not a.get("person_name") and _PLAYING_RE.search(a.get("details") or "")]
    if not wanted:
        return awards
    roles = await _show_roles(tmdb_id, tmdb_key)
    if roles is None:
        return awards

    def actor_for(character: str) -> str | None:
        target = _norm_character(character)
        if not target:
            return None
        # Exact match first, then one name containing the other: "Det. Olivia
        # Benson" for "Olivia Benson", or "Dana Lewis" for "Agent Dana Lewis".
        # A shorter credit must still be a full name: a lone "Bernadette" is
        # someone else, not "Bernadette Stabler".
        # When several actors played the part (a younger self in a flashback),
        # take the one with the most episodes in it.
        for matches in (
            [r for r in roles if r[0] == target],
            [r for r in roles if target in r[0] or (r[0] in target and " " in r[0])],
        ):
            if matches:
                return max(matches, key=lambda r: r[2])[1]
        # Nicknames: same surname and the first names share their first three
        # letters ("Bernie Stabler" for "Bernadette Stabler").
        words = target.split()
        if len(words) >= 2 and len(words[0]) >= 3:
            nick = [
                r for r in roles
                if len(r[0].split()) >= 2
                and r[0].split()[-1] == words[-1]
                and r[0].split()[0][:3] == words[0][:3]
            ]
            if nick:
                return max(nick, key=lambda r: r[2])[1]
        # A regular credited by first name only ("Hal" for "Hal Wilkerson").
        # Ten-plus episodes keeps out one-off parts like a younger self.
        if len(words) >= 2:
            first = [r for r in roles if r[0] == words[0] and r[2] >= 10]
            if first:
                return max(first, key=lambda r: r[2])[1]
        return None

    named = []
    for award in awards:
        match = _PLAYING_RE.search(award.get("details") or "") if not award.get("person_name") else None
        if match:
            actors = [actor_for(c) for c in match.group(1).split("/")]
            actors = list(dict.fromkeys(a for a in actors if a))
            if actors:
                award = {**award, "person_name": join_names(actors)}
        named.append(award)

    # Acting nominations with no details at all (e.g. a Golden Globe for Best
    # Actress): credit whoever holds most of the show's other named
    # nominations of that kind (lead actress, lead actor), if anyone clearly does.
    def acting_kind(category: str) -> str | None:
        c = category.lower()
        if "guest" in c:
            return None
        if "actress" in c:
            return "actress"
        if "actor" in c:
            return "actor"
        return None

    tally: dict[str, dict[str, int]] = {}
    for award in named:
        kind = acting_kind(award.get("category_name") or "")
        if kind and award.get("person_name"):
            people = tally.setdefault(kind, {})
            people[award["person_name"]] = people.get(award["person_name"], 0) + 1
    for i, award in enumerate(named):
        kind = acting_kind(award.get("category_name") or "")
        if award.get("person_name") or award.get("details") or not kind or not tally.get(kind):
            continue
        ranked = sorted(tally[kind].items(), key=lambda kv: -kv[1])
        if len(ranked) == 1 or ranked[0][1] > ranked[1][1]:
            named[i] = {**award, "person_name": ranked[0][0], "name_inferred": True}
    return named


@router.get("/tvdb/{tvdb_id}/awards")
async def get_tvdb_awards(
    tvdb_id: int,
    tmdb_id: int | None = Query(None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    api_key = await get_user_tvdb_key(db, current_user.id)

    if not api_key:
        raise HTTPException(
            status_code=400,
            detail="TVDB API key not configured",
        )

    try:
        awards = await tvdb_client.get_series_awards(
            tvdb_id,
            api_key,
        )
        # TV awards are only the Golden Globes and Emmys.
        awards = [a for a in awards if award_family(a.get("award_name")) in TV_FAMILIES]
        if tmdb_id:
            awards = await _name_award_nominees(
                awards, tmdb_id, await get_user_tmdb_key(db, current_user.id)
            )

        return {
            "tvdb_id": tvdb_id,
            "count": len(awards),
            "awards": awards,
        }

    except tvdb_client.AwardIndexBuilding:
        return {"tvdb_id": tvdb_id, "count": 0, "awards": [], "pending": True}
    except Exception as e:
        raise HTTPException(
            status_code=502,
            detail=f"TVDB awards fetch failed: {e}",
        )
