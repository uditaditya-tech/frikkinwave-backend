"""Opens a feed.

    first page:  who is this?  -->  find  -->  rank  -->  keep the order in Redis
    every page:  take the next IDs  -->  load what they show  -->  answer

The cursor holds the moment of the first page and a position. So if Redis has lost the
order, it is worked out again as of that moment.
"""

import asyncio
import base64
import json
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from frikkinwave.common.v1.types_pb2 import ProfileStatus, ProfileType
from frikkinwave.profile.v1.profile_service_pb2 import ProfileSummary
from frikkinwave.social.v1.social_service_pb2 import Engagement, Post
from frikkinwave_service.cache import Cache
from frikkinwave_service.database import Database
from frikkinwave_service.http import invalid
from frikkinwave_service.links import public_url

from feed_service import finding
from feed_service.asking import Asking
from feed_service.others import place, target
from feed_service.ranking import Reader, rank

KEEP_ORDER = timedelta(minutes=10)
# When items disappeared since they were ranked, look further, but not for ever.
ROUNDS = 3
COUNTED = {"post", "concert", "news_story"}

type Ranked = list[tuple[UUID, str]]


class Pages:
    def __init__(
        self, database: Database, cache: Cache, asking: Asking, *, country_boost: timedelta
    ) -> None:
        self._database = database
        self._cache = cache
        self._asking = asking
        self._boost = country_boost

    async def page(self, reader: UUID, cursor: str | None, limit: int) -> dict[str, Any]:
        moment, position = read_cursor(cursor)
        ranked, is_complete = await self._order(reader, moment)
        items: list[dict[str, Any]] = []
        for _ in range(ROUNDS):
            some = ranked[position : position + limit - len(items)]
            shown, is_loaded = await self._show(reader, some)
            items += shown
            position += len(some)
            is_complete &= is_loaded
            if len(items) == limit or position >= len(ranked):
                break
        return {
            "items": items,
            "next_cursor": write_cursor(moment, position) if position < len(ranked) else None,
            "partial": not is_complete,
        }

    # --- The order ---

    async def _order(self, reader: UUID, moment: datetime) -> tuple[Ranked, bool]:
        key = f"feed:order:{reader}:{moment.isoformat()}"
        if kept := await self._cache.get(key):
            return [(UUID(found), reason) for found, reason in json.loads(kept)], True
        (follows, is_fresh), (profiles, is_known) = await asyncio.gather(
            self._asking.follows(reader), self._asking.profiles([reader])
        )
        who = Reader()
        if me := profiles.get(reader):
            genres = frozenset(UUID(genre) for genre in me.genre_ids)
            who = Reader(*place(me.location), genres)
        async with self._database.replica() as conn:
            blocked = await finding.blocked_by_or_blocking(conn, reader)
            ranked = rank(
                await finding.followed(conn, reader, follows, moment, blocked),
                await finding.nearby(conn, who, moment, blocked),
                await finding.news(conn, moment),
                who,
                self._boost,
            )
        is_complete = is_fresh and is_known
        if is_complete:  # otherwise the next page tries again
            order = json.dumps([(str(found), reason) for found, reason in ranked]).encode()
            await self._cache.put({key: order}, keep=KEEP_ORDER)
        return ranked, is_complete

    # --- What the items show ---

    async def _show(self, reader: UUID, some: Ranked) -> tuple[list[dict[str, Any]], bool]:
        if not some:
            return [], True
        async with self._database.replica() as conn:
            blocked = await finding.blocked_by_or_blocking(conn, reader)
            ids = [found for found, _ in some]
            rows = await finding.rows_for(conn, ids, datetime.now(UTC), blocked)
        people = {one for row in rows.values() for one in _people(row)}
        posts = [row["subject_id"] for row in rows.values() if row["type"] == "post"]
        counted = [row for row in rows.values() if row["subject_type"] in COUNTED]
        (profiles, a), (texts, b), (counts, c) = await asyncio.gather(
            self._asking.profiles(people),
            self._asking.posts(posts),
            self._asking.engagement(
                reader, [target((row["subject_type"], row["subject_id"])) for row in counted]
            ),
        )
        engagement = {
            row["id"]: _engagement(row, count)
            for row, count in zip(counted, counts, strict=True)
            if count
        }
        items = []
        for found, reason in some:
            row = rows.get(found)
            content = _content(row, profiles, texts) if row else None
            if row is None or content is None:
                continue  # gone since it was ranked, or hidden, or not loaded
            actor = profiles.get(row["actor_profile_id"])
            items.append(
                {
                    "id": str(found),
                    "type": row["type"],
                    "reason": reason,
                    "occurred_at": row["occurred_at"].isoformat(),
                    "actor": _summary(actor) if actor else None,
                    "engagement": engagement.get(found),
                    row["type"]: content,
                }
            )
        return items, a and b and c


def read_cursor(cursor: str | None) -> tuple[datetime, int]:
    now = datetime.now(UTC)
    if cursor is None:
        return now, 0
    try:
        time, _, number = base64.urlsafe_b64decode(cursor.encode()).decode().partition("|")
        moment, position = datetime.fromisoformat(time), int(number)
        if moment.tzinfo is None or moment > now or position < 0:
            raise ValueError
    except ValueError:  # includes base64 and text errors
        raise invalid("cursor", "is not a next_cursor") from None
    return moment, position


def write_cursor(moment: datetime, position: int) -> str:
    return base64.urlsafe_b64encode(f"{moment.isoformat()}|{position}".encode()).decode()


def _people(row: dict[str, Any]) -> Sequence[UUID]:
    people = [UUID(band) for band in row["payload"].get("performer_band_ids", ())]
    if row["actor_profile_id"]:
        people.append(row["actor_profile_id"])
    if row["type"] == "member_joined":
        people.append(row["subject_id"])
    return people


def _content(
    row: dict[str, Any], profiles: dict[UUID, ProfileSummary], posts: dict[UUID, Post]
) -> dict[str, Any] | None:
    """The part named after the type. None if the item cannot be shown."""
    kind, payload = row["type"], row["payload"]
    if kind != "news" and row["actor_profile_id"] not in profiles:
        return None
    match kind:
        case "profile_created":
            return {}
        case "member_joined":
            musician = profiles.get(row["subject_id"])
            return {"musician": _summary(musician)} if musician else None
        case "post":
            post = posts.get(row["subject_id"])
            return _post(post) if post else None
        case "concert" | "concert_reminder":
            bands = [profiles.get(UUID(band)) for band in payload["performer_band_ids"]]
            return {
                "concert_id": str(row["subject_id"]),
                "title": payload["title"],
                "starts_at": payload["starts_at"],
                "time_zone": payload["time_zone"],
                "status": payload["status"],
                "performers": [_summary(band) for band in bands if band],
            }
        case "audition" | "jam":
            return {"opportunity_id": str(row["subject_id"]), **payload}
        case "news":
            return {"story_id": str(row["subject_id"]), **payload}
        case _:
            return dict(payload)


def _summary(profile: ProfileSummary) -> dict[str, Any]:
    return {
        "id": profile.id,
        "type": ProfileType.Name(profile.type).removeprefix("PROFILE_TYPE_").lower(),
        "status": ProfileStatus.Name(profile.status).removeprefix("PROFILE_STATUS_").lower(),
        "handle": profile.handle,
        "display_name": profile.display_name,
        "avatar_url": public_url(profile.avatar_key, 256) if profile.avatar_key else None,
        "city": profile.location.city,
        "country": profile.location.country,
    }


def _post(post: Post) -> dict[str, Any]:
    return {
        "id": post.id,
        "author_profile_id": post.author_profile_id,
        "caption": post.caption,
        "status": "published",  # Social leaves out all others
        "images": [
            {
                "id": image.id,
                "status": "approved",
                "reject_reason": None,
                "sizes": [
                    {"width": width, "url": public_url(image.key, width)} for width in image.widths
                ],
                "width": image.width,
                "height": image.height,
            }
            for image in post.images
        ],
        "created_at": post.created_at.ToDatetime(tzinfo=UTC).isoformat(),
        "published_at": post.published_at.ToDatetime(tzinfo=UTC).isoformat(),
    }


def _engagement(row: dict[str, Any], count: Engagement) -> dict[str, Any]:
    return {
        "target": f"{row['subject_type']}:{row['subject_id']}",
        "like_count": count.like_count,
        "comment_count": count.comment_count,
        "follower_count": count.follower_count,
        "liked": count.liked_by_viewer,
        "followed": count.followed_by_viewer,
    }
