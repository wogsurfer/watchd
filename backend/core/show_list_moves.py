"""Shows move themselves between the Following and Watchlist TV lists.

The house rule: a show still airing or waiting on a new season belongs on
Following; an ended or cancelled one on Watchlist TV. Once a day each show on
either list has its TMDB status checked (and stored on the show), and any on
the wrong list is moved, with a quiet phone note saying what moved.
Users without both lists are left alone. A show with no status is never moved.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass

from sqlalchemy import delete, select, update

from core import tmdb

FOLLOWING = "Following"
WATCHLIST_TV = "Watchlist TV"
# TMDB statuses: still coming vs finished.
AIRING = {"Returning Series", "In Production", "Planned", "Pilot"}
FINISHED = {"Ended", "Canceled"}

FIRST_RUN_DELAY = 15 * 60
EVERY = 24 * 60 * 60


@dataclass
class Move:
    user_id: int
    media_id: int
    title: str
    status: str
    from_list: int
    to_list: int
    to_name: str


def target_list(status: str | None, current: str) -> str | None:
    """The list a show with this status belongs on, if not the one it's on."""
    if status in AIRING and current == WATCHLIST_TV:
        return FOLLOWING
    if status in FINISHED and current == FOLLOWING:
        return WATCHLIST_TV
    return None


async def plan_moves(db) -> list[Move]:
    """Every move the rule calls for now. Stores each show's fresh status."""
    from models.media import Media
    from models.lists import List, ListItem
    from models.show import Show
    from routers.media import check_tmdb_key, get_user_tmdb_key

    lists = (await db.execute(select(List).where(List.name.in_([FOLLOWING, WATCHLIST_TV])))).scalars().all()
    by_user: dict[int, dict[str, int]] = {}
    for lst in lists:
        by_user.setdefault(lst.user_id, {})[lst.name] = lst.id

    moves: list[Move] = []
    for user_id, ids in by_user.items():
        if len(ids) < 2:
            continue
        api_key = await get_user_tmdb_key(db, user_id)
        if not check_tmdb_key(api_key):
            continue
        rows = (await db.execute(
            select(ListItem.list_id, Media.id, Media.tmdb_id, Media.title)
            .join(Media, Media.id == ListItem.media_id)
            .where(ListItem.list_id.in_(ids.values()), Media.tmdb_id.is_not(None))
        )).all()
        names = {v: k for k, v in ids.items()}
        sem = asyncio.Semaphore(6)

        async def status_of(tmdb_id: int) -> str | None:
            async with sem:
                try:
                    return (await tmdb.get_show_light(tmdb_id, api_key=api_key)).get("status")
                except Exception:  # noqa: BLE001
                    return None

        statuses = await asyncio.gather(*(status_of(r.tmdb_id) for r in rows))
        for r, status in zip(rows, statuses):
            if not status:
                continue
            await db.execute(update(Show).where(Show.tmdb_id == r.tmdb_id).values(status=status))
            to = target_list(status, names[r.list_id])
            if to:
                moves.append(Move(user_id, r.id, r.title, status, r.list_id, ids[to], to))
    await db.commit()
    return moves


async def apply_moves(db, moves: list[Move]) -> None:
    from models.lists import ListItem

    for m in moves:
        already = (await db.execute(
            select(ListItem.id).where(ListItem.list_id == m.to_list, ListItem.media_id == m.media_id)
        )).scalar_one_or_none()
        if already:
            await db.execute(delete(ListItem).where(ListItem.list_id == m.from_list, ListItem.media_id == m.media_id))
        else:
            await db.execute(
                update(ListItem).where(ListItem.list_id == m.from_list, ListItem.media_id == m.media_id)
                .values(list_id=m.to_list)
            )
    await db.commit()


def summary(moves: list[Move]) -> str:
    return "\n".join(f"{m.title} ({m.status.lower()}) → {m.to_name}" for m in moves)


async def show_list_moves_loop(session_factory) -> None:
    from core import alerts

    await asyncio.sleep(FIRST_RUN_DELAY)
    while True:
        try:
            async with session_factory() as db:
                moves = await plan_moves(db)
                if moves:
                    await apply_moves(db, moves)
                    print(f"show lists: moved {len(moves)}:\n{summary(moves)}")
                    await alerts.send("Shows moved between lists", summary(moves), tags=["tv"], priority=2)
        except Exception as e:  # noqa: BLE001
            print(f"show lists: check failed: {e}")
        await asyncio.sleep(EVERY)
