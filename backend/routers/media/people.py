"""Person (cast/crew) pages and TMDB collections."""

import asyncio
import logging

logger = logging.getLogger(__name__)
from fastapi import Depends, Query, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from db import get_db
from models.media import Media
from models.physical import PhysicalItem
from models.events import WatchEvent
from models.base import MediaType
from models.lists import List as UserList, ListItem
from core import tmdb
from dependencies import get_current_user
from models.users import User
from models.show import Show as ShowModel

from routers.media._router import router

from routers.media.common import (
    check_tmdb_key,
    enrich_with_state,
    get_user_tmdb_key,
)

_PERSON_PAGE_SIZE = 20

@router.get("/person/{person_id}")
async def get_person_details(
    person_id: int,
    page: int = Query(1, ge=1),
    category_filter: str = Query("all", alias="category"),
    owned_only: bool = Query(False, alias="owned"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    try:
        tmdb_key = await get_user_tmdb_key(db, current_user.id)
        if not check_tmdb_key(tmdb_key):
            raise HTTPException(status_code=404, detail="TMDB API Key not configured")
        data = await tmdb.get_person(person_id, api_key=tmdb_key)
        credits = data.get("combined_credits", {})
        categories = {"all": [], "acting": [], "directing": [], "writing": [], "producing": [], "other": [],}

        for category, entries in (("acting", credits.get("cast", [])), ("crew", credits.get("crew", []))):
            for c in entries:
                if c.get("media_type") not in ("movie", "tv") or not c.get("id"):
                    continue
                department = c.get("department") or ""
                group = ("acting" if category == "acting" else
                         "directing" if department == "Directing" else
                         "writing" if department == "Writing" else
                         "producing" if department == "Production" else "other")
                popularity = c.get("popularity") or 0
                item = {
                    "tmdb_id": c.get("id"),
                    "type": "movie" if c.get("media_type") == "movie" else "series",
                    "title": c.get("title") or c.get("name"),
                    "poster_path": tmdb.poster_url(c.get("poster_path")),
                    "release_date": c.get("release_date") or c.get("first_air_date"),
                    "character": c.get("character") if category == "acting" else c.get("job"),
                    "department": "Acting" if category == "acting" else department,
                    "job": None if category == "acting" else c.get("job"),
                    "popularity": popularity,
                    "adult": c.get("adult", False),
                    "imdb_rating": None,
                    "_score": popularity,
                }
                categories[group].append(item)

        # Deduplicate within each department, never across departments.
        for group, entries in categories.items():
            unique = {}
            for credit in entries:
                key = (credit["type"], credit["tmdb_id"])
                if key not in unique or credit["_score"] > unique[key]["_score"]:
                    unique[key] = credit
            categories[group] = sorted(unique.values(), key=lambda x: x.get("release_date") or "", reverse=True)

        # All: each title once, with every part they had in it ("Trudy Platt /
        # Producer"), so its count is their number of titles.
        merged: dict = {}
        for group in ("acting", "directing", "writing", "producing", "other"):
            for credit in categories[group]:
                key = (credit["type"], credit["tmdb_id"])
                if key not in merged:
                    merged[key] = {**credit}
                elif credit.get("character") and credit["character"] not in (merged[key].get("character") or "").split(" / "):
                    merged[key]["character"] = " / ".join(filter(None, [merged[key].get("character"), credit["character"]]))
        categories["all"] = sorted(merged.values(), key=lambda x: x.get("release_date") or "", reverse=True)

        # Fetch IMDb ratings for every unique credit.
        async def add_imdb_rating(credit):
            try:
                media_type = "movie" if credit["type"] == "movie" else "tv"

                external_ids = await tmdb.get_external_ids(
                    credit["tmdb_id"],
                    media_type,
                    api_key=tmdb_key,
                )
                imdb_id = external_ids.get("imdb_id")

                if imdb_id:
                    credit["imdb_rating"] = await tmdb.get_imdb_rating(imdb_id)

            except Exception:
                credit["imdb_rating"] = None

        all_credit_entries = [
            credit
            for entries in categories.values()
            for credit in entries
        ]

        await asyncio.gather(
            *(add_imdb_rating(credit) for credit in all_credit_entries)
        )

        credit_counts = {group: len(entries) for group, entries in categories.items()}
        total_all_credits = credit_counts["all"]

        # How many of their titles you've watched: a film you've seen, or a
        # show you've watched any episode of (a show's plays are its episodes').
        watched_media_q = await db.execute(
            select(Media.tmdb_id, Media.media_type)
            .join(WatchEvent, WatchEvent.media_id == Media.id)
            .where(
                WatchEvent.user_id == current_user.id,
                WatchEvent.completed == True,
                Media.tmdb_id.isnot(None),
                Media.media_type.in_([MediaType.movie, MediaType.series]),
            )
            .distinct()
        )

        watched_media = {
            (tmdb_id, media_type.value)
            for tmdb_id, media_type in watched_media_q.all()
        }
        watched_shows_q = await db.execute(
            select(ShowModel.tmdb_id)
            .join(Media, Media.show_id == ShowModel.id)
            .join(WatchEvent, WatchEvent.media_id == Media.id)
            .where(
                WatchEvent.user_id == current_user.id,
                WatchEvent.completed == True,
                ShowModel.tmdb_id.isnot(None),
            )
            .distinct()
        )
        watched_media |= {(tmdb_id, MediaType.series.value) for tmdb_id in watched_shows_q.scalars().all()}

        watched_credit_counts = {}

        for group, entries in categories.items():
            watched_credit_counts[group] = sum(
                1
                for credit in entries
                if (
                    credit["tmdb_id"],
                    MediaType.movie.value if credit["type"] == "movie" else MediaType.series.value,
                ) in watched_media
            )

        # How many you own on disc: films and series in your physical
        # collection (owned, not wishlist; a box set counts by the titles in it).
        owned_q = await db.execute(
            select(PhysicalItem.tmdb_id, PhysicalItem.is_tv)
            .where(
                PhysicalItem.user_id == current_user.id,
                PhysicalItem.status == "owned",
                PhysicalItem.is_set.is_(False),
                PhysicalItem.tmdb_id.isnot(None),
            )
            .distinct()
        )
        owned_media = {
            (tmdb_id, MediaType.series.value if is_tv else MediaType.movie.value)
            for tmdb_id, is_tv in owned_q.all()
        }

        def is_owned(credit) -> bool:
            kind = MediaType.movie.value if credit["type"] == "movie" else MediaType.series.value
            return (credit["tmdb_id"], kind) in owned_media

        owned_credit_counts = {
            group: sum(1 for credit in entries if is_owned(credit))
            for group, entries in categories.items()
        }

        selected_category = category_filter if category_filter in categories else "all"
        selected_credits = categories[selected_category]
        if owned_only:
            selected_credits = [credit for credit in selected_credits if is_owned(credit)]

        rated_credits = [
            credit
            for credit in selected_credits
            if credit.get("imdb_rating") is not None
        ]

        imdb_highest = max(
            rated_credits,
            key=lambda credit: credit["imdb_rating"],
            default=None,
        )

        imdb_lowest = min(
            rated_credits,
            key=lambda credit: credit["imdb_rating"],
            default=None,
        )
        total_credits = len(selected_credits)
        start = (page - 1) * _PERSON_PAGE_SIZE
        top_credits = selected_credits[start:start + _PERSON_PAGE_SIZE]
        for credit in top_credits:
            credit.pop("_score", None)
        await enrich_with_state(db, current_user.id, top_credits)

        # Which of the user's lists contain this person?
        # --- List membership ---
        user_list_ids_q = await db.execute(
            select(UserList.id, UserList.trakt_slug)
            .where(UserList.user_id == current_user.id)
        )

        user_list_ids = []
        watchlist_ids = set()

        for list_id, trakt_slug in user_list_ids_q.all():
            user_list_ids.append(list_id)
            if trakt_slug in {
                "__watchlist__",
                "__watchlist_movies__",
                "__watchlist_shows__",
            }:
                watchlist_ids.add(list_id)
        person_in_lists: list[int] = []
        if user_list_ids:
            li_q = await db.execute(
                select(ListItem.list_id)
                .join(Media, Media.id == ListItem.media_id)
                .where(
                    ListItem.list_id.in_(user_list_ids),
                    Media.tmdb_id == person_id,
                    Media.media_type == MediaType.person,
                )
            )
            person_in_lists = [r[0] for r in li_q.all()]

        return {
            "tmdb_id": data.get("id"),
            "name": data.get("name"),
            "biography": data.get("biography"),
            "profile_path": tmdb.poster_url(data.get("profile_path"), size="h632"),
            "birthday": data.get("birthday"),
            "place_of_birth": data.get("place_of_birth"),
            "known_for_department": data.get("known_for_department"),
            "credits": top_credits,
            "total_credits": total_credits,
            "all_credits": total_all_credits,
            "credit_counts": credit_counts,
            "watched_credit_counts": watched_credit_counts,
            "owned_credit_counts": owned_credit_counts,
            "owned_only": owned_only,
            "imdb_highest": {
                "rating": imdb_highest["imdb_rating"],
                "title": imdb_highest["title"],
            } if imdb_highest else None,
            "imdb_lowest": {
                "rating": imdb_lowest["imdb_rating"],
                "title": imdb_lowest["title"],
            } if imdb_lowest else None,
            "selected_category": selected_category,
            "page": page,
            "page_size": _PERSON_PAGE_SIZE,
            "in_lists": person_in_lists,
        }
    except Exception as e:
        if isinstance(e, HTTPException):
            raise e
        raise HTTPException(status_code=404, detail=f"Person not found: {e}")


@router.get("/collection/{collection_id}")
async def get_collection_details(
    collection_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    try:
        tmdb_key = await get_user_tmdb_key(db, current_user.id)
        if not check_tmdb_key(tmdb_key):
            raise HTTPException(status_code=404, detail="TMDB API Key not configured")

        from core import franchises
        data, genre_data = await asyncio.gather(
            franchises.mcu(tmdb_key) if collection_id == franchises.MCU_ID
            else tmdb.get_collection(collection_id, api_key=tmdb_key),
            tmdb.get_genre_list(api_key=tmdb_key),
        )
        if not data:
            raise HTTPException(status_code=404, detail="Collection not found")

        genre_map = {g["id"]: g["name"] for g in genre_data.get("genres", [])}
        parts_data = sorted(data.get("parts", []), key=lambda x: x.get("release_date") or "")

        # Fetch credits for all parts in parallel (cap at 15 to avoid long waits)
        credit_results = await asyncio.gather(
            *[tmdb.get_movie_credits(p["id"], api_key=tmdb_key) for p in parts_data[:15]],
            return_exceptions=True,
        )

        # Aggregate unique genres from all parts
        all_genre_ids: set[int] = set()
        for p in parts_data:
            all_genre_ids.update(p.get("genre_ids", []))
        genres = [genre_map[gid] for gid in all_genre_ids if gid in genre_map]

        # Aggregate cast: rank by number of appearances across films, then popularity
        person_data: dict[int, dict] = {}
        for credits in credit_results:
            if isinstance(credits, Exception):
                continue
            for person in credits.get("cast", [])[:20]:
                pid = person.get("id")
                if pid not in person_data:
                    person_data[pid] = {
                        "tmdb_id": pid,
                        "name": person.get("name"),
                        "profile_path": tmdb.poster_url(person.get("profile_path"), size="w185"),
                        "appearances": 0,
                        "popularity": person.get("popularity", 0),
                    }
                person_data[pid]["appearances"] += 1

        cast = sorted(
            person_data.values(),
            key=lambda x: (-x["appearances"], -x["popularity"]),
        )[:15]

        parts = [
            {
                "tmdb_id": p.get("id"),
                "type": "movie",
                "title": p.get("title"),
                "poster_path": tmdb.poster_url(p.get("poster_path")),
                "backdrop_path": tmdb.poster_url(p.get("backdrop_path"), size="w1280"),
                "release_date": p.get("release_date"),
                "tmdb_rating": p.get("vote_average"),
                "overview": p.get("overview"),
            }
            for p in parts_data
        ]
        await enrich_with_state(db, current_user.id, parts)

        return {
            "id": data.get("id"),
            "name": data.get("name"),
            "overview": data.get("overview"),
            "poster_path": tmdb.poster_url(data.get("poster_path")),
            "backdrop_path": tmdb.poster_url(data.get("backdrop_path"), size="w1280"),
            "genres": genres,
            "cast": cast,
            "parts": parts,
        }
    except Exception as e:
        if isinstance(e, HTTPException):
            raise e
        raise HTTPException(status_code=404, detail=f"Collection not found: {e}")
