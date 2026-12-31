"""One page of results.

    first page:  understand --> find the best 100 --> keep their order in Redis
    every page:  take the next ones --> leave out hidden and blocked --> answer

The cursor holds the moment of the first page and a position. If Redis has lost the
order, it is worked out again.
"""

import base64
import json
from collections.abc import Sequence
from dataclasses import astuple
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Any
from uuid import UUID

from frikkinwave.profile.v1.profile_service_pb2 import ProfileSummary
from frikkinwave_service.cache import Cache
from frikkinwave_service.http import Problem, invalid
from frikkinwave_service.links import public_url

from search_service.asking import Asking
from search_service.documents import Place
from search_service.index import PROFILES, Index
from search_service.searching import Asked, filters, find, similar
from search_service.understanding import Understanding, Understood

KEEP_ORDER = timedelta(minutes=10)
AVATAR = 256


class Pages:
    def __init__(
        self, index: Index, cache: Cache, asking: Asking, understanding: Understanding
    ) -> None:
        self._index = index
        self._cache = cache
        self._asking = asking
        self._understanding = understanding

    async def page(
        self, reader: UUID, query: str, asked: Asked, cursor: str | None, limit: int
    ) -> dict[str, Any]:
        moment, position = read_cursor(cursor)
        found = await self._order(reader, query, asked, moment)
        order = [UUID(one) for one in found.pop("order")]
        items: list[dict[str, Any]] = []
        while len(items) < limit and position < len(order):
            some = order[position : position + limit - len(items)]
            items += await self._show(reader, some)
            position += len(some)
        following = write_cursor(moment, position) if position < len(order) else None
        return {"items": items, "next_cursor": following, **found}

    async def similar(self, reader: UUID, post: UUID, limit: int) -> dict[str, Any]:
        payload = (await self._index.load([post])).get(post, {})
        if payload.get("kind") != "post" or not await self._show(reader, [post]):
            raise Problem(404, "not_found", "There is no such post")
        if payload["waiting"] or not payload["text"]:
            return {"items": []}  # nobody knows yet what it is about
        # A few more, because some may be hidden.
        order = await similar(self._index, post, datetime.now(UTC), limit * 2)
        return {"items": (await self._show(reader, order))[:limit]}

    async def _order(
        self, reader: UUID, query: str, asked: Asked, moment: datetime
    ) -> dict[str, Any]:
        same = json.dumps([str(reader), query, *astuple(asked), moment.isoformat()], default=str)
        key = f"search:order:{sha256(same.encode()).hexdigest()}"
        if kept := await self._cache.get(key):
            order: dict[str, Any] = json.loads(kept)
            return order
        understood, vector = await self._understanding.of(query)
        me = (await self._asking.profiles([reader])).get(reader)
        place = Place.of(me.location) if me else Place()
        wanted = filters(asked, understood or Understood(), moment)
        found = await find(self._index, query, wanted, vector, place, moment)
        is_complete = understood is not None and vector is not None
        answer = {
            "order": [str(one) for one in found],
            "understood": (understood or Understood()).shown(),
            "mode": "hybrid" if is_complete else "keyword",
        }
        await self._cache.put({key: json.dumps(answer).encode()}, keep=KEEP_ORDER)
        return answer

    async def _show(self, reader: UUID, some: Sequence[UUID]) -> list[dict[str, Any]]:
        payloads = await self._index.load(some)
        shown = [(one, payloads[one]) for one in some if payloads.get(one, {}).get("kind")]
        authors = {UUID(payload["author_id"]) for _, payload in shown if payload["author_id"]}
        profiles = await self._asking.visible(reader, authors)
        items = []
        for one, payload in shown:
            author = profiles.get(UUID(payload["author_id"])) if payload["author_id"] else None
            if payload["hidden"] or (payload["author_id"] and not author):
                continue
            items.append(_item(one, payload, author))
        return items


def _item(one: UUID, payload: dict[str, Any], author: ProfileSummary | None) -> dict[str, Any]:
    kind, card = payload["kind"], payload["card"]
    title, image, width = card["title"], card["image_key"], card.get("image_width")
    by: dict[str, str] | None = None
    if author and kind in PROFILES:
        # Fresher than the index.
        title, image, width = author.display_name, author.avatar_key or None, AVATAR
    elif author:
        by = {"profile_id": author.id, "display_name": author.display_name}
    return {
        "kind": kind,
        "id": str(one),
        "title": title,
        "snippet": card["snippet"],
        "image_url": public_url(image, width) if image else None,
        "author": by,
        "city": payload["city"],
        "country": payload["country"],
        "starts_at": card.get("starts_at"),
        "closes_at": card.get("closes_at"),
        "news_url": card.get("news_url"),
    }


def read_cursor(cursor: str | None) -> tuple[datetime, int]:
    now = datetime.now(UTC)
    if cursor is None:
        return now, 0
    try:
        time, _, position = base64.urlsafe_b64decode(cursor.encode()).decode().partition("|")
        moment, start = datetime.fromisoformat(time), int(position)
        if moment.tzinfo is None or moment > now or start < 0:
            raise ValueError
    except ValueError:  # includes base64 and text errors
        raise invalid("cursor", "is not a next_cursor") from None
    return moment, start


def write_cursor(moment: datetime, position: int) -> str:
    return base64.urlsafe_b64encode(f"{moment.isoformat()}|{position}".encode()).decode()
