"""Which TMDB episode a file played in Emby is, when the two number a show
differently. Emby follows TVDB: Justice League's opening three-parter is its
S01E01 to E03 but a single 72-minute episode on TMDB, so from then on the same
number means a different episode. Episodes are matched by their TVDB and IMDb
ids instead, and files that are each a part of one longer episode count as
that share of it."""

from __future__ import annotations

import re

from core import tmdb
from core.episode_files import episode_span

_found: dict[tuple[str, str], dict | None] = {}
_PART = re.compile(r"^(.*\S)\s*\((\d+)\)$")


def _title(value: str | None) -> str:
    return re.sub(r"[^a-z0-9]+", "", (value or "").lower())


async def _by_id(source: str, value: str, api_key: str | None) -> dict | None:
    key = (source, value)
    if key not in _found:
        results = (await tmdb.find_by_external_id(value, source, api_key=api_key)).get("tv_episode_results") or []
        if len(_found) > 5000:
            _found.clear()
        _found[key] = results[0] if len(results) == 1 else None
    return _found[key]


def _ids(provider_ids: dict | None) -> list[tuple[str, str]]:
    ids = {str(k).lower(): str(v) for k, v in (provider_ids or {}).items() if v}
    return [(f"{name}_id", ids[name]) for name in ("tvdb", "imdb") if name in ids]


async def tmdb_episode(provider_ids: dict | None, name: str | None, api_key: str | None) -> dict | None:
    """The TMDB episode with these ids, if the ids agree or the title does."""
    hits = [h for source, value in _ids(provider_ids) if (h := await _by_id(source, value, api_key))]
    if not hits:
        return None
    if len({h["id"] for h in hits}) > 1:
        hits = [h for h in hits if _title(h.get("name")) == _title(name)]
        return hits[0] if hits else None
    return hits[0] if len(hits) > 1 or _title(hits[0].get("name")) == _title(name) else None


async def _season(series_id: str, season: int) -> list[dict]:
    from core.config import settings
    from services.emby.client import EmbyClient

    if not (settings.emby_server and settings.emby_api_key):
        return []
    found = await EmbyClient().get(f"/Shows/{series_id}/Episodes", Season=season, Fields="ProviderIds")
    return found.get("Items") or []


async def _split(data: dict, api_key: str | None) -> tuple[dict, int, int] | None:
    """When "Secret Origins (2)" is one of several files TMDB has as a single
    "Secret Origins": that episode, which part this is (from 0) and how many."""
    named = _PART.match(data.get("title") or "")
    if not named or not data.get("series_id"):
        return None
    stem, part = _title(named[1]), int(named[2])
    files = {}
    for item in await _season(data["series_id"], data["season_number"]):
        other = _PART.match(item.get("Name") or "")
        if other and _title(other[1]) == stem:
            files[int(other[2])] = item
    count = len(files)
    if count < 2 or sorted(files) != list(range(1, count + 1)) or part > count:
        return None
    for item in files.values():
        hits = [h for source, value in _ids(item.get("ProviderIds")) if (h := await _by_id(source, value, api_key))]
        if hits:
            whole = hits[0]
            break
    else:
        return None
    minutes = sum((i.get("RunTimeTicks") or 0) / 600_000_000 for i in files.values())
    if _title(whole.get("name")) != stem or (whole.get("runtime") or 0) < minutes * 0.75:
        return None
    return whole, part - 1, count


async def settle_episode(data: dict, api_key: str | None) -> bool:
    """Points a played Emby episode at the right TMDB one, changing [data].
    False when there's nothing to record: one part of a longer episode
    marked as played by hand, which isn't the whole episode."""
    if data.get("media_type") != "episode" or data.get("tmdb_id") or None in (
        data.get("season_number"), data.get("episode_number"),
    ):
        return True
    # A file holding several episodes is matched by its numbers, as before.
    if len(episode_span(data["episode_number"], data.get("episode_number_end"))) > 1:
        return True
    try:
        split = await _split(data, api_key)
        episode = split[0] if split else await tmdb_episode(data.get("provider_ids"), data.get("title"), api_key)
    except Exception as e:  # noqa: BLE001
        print(f"episode_match: couldn't match {data.get('series_name')} - {data.get('title')}: {type(e).__name__}")
        return True
    if not episode:
        return True
    data.update(
        tmdb_id=str(episode["id"]), series_tmdb_id=episode["show_id"], title=episode.get("name") or data["title"],
        season_number=episode["season_number"], episode_number=episode["episode_number"], episode_number_end=None,
    )
    if not split:
        return True
    _, index, count = split
    last = index == count - 1
    if data["notification_type"] in ("MarkPlayed", "item.markplayed"):
        return last
    done, seconds = data["progress_percent"], data["progress_seconds"]
    if done > 0:
        # Finished only once the last part is.
        whole = (index + min(done, 1.0)) / count
        data["progress_percent"] = round(whole if last and done >= 0.9 else min(whole, 0.89), 4)
        data["progress_seconds"] = round(seconds + index * seconds / done)
    return True
