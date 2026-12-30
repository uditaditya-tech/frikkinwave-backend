"""Feed items: one row for each thing that can appear, however many people see it."""

import json
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import UUID

from frikkinwave.jobs.v1.feed_fanout_pb2 import FeedFanoutJob, SplitAudience
from frikkinwave_service.database import Connection
from frikkinwave_service.outbox import announcer

from feed_service.others import Followed, Others, Place, target

JOBS = "feed.fanout-jobs"
announce = announcer("feed")


@dataclass(frozen=True, slots=True)
class Item:
    type: str
    subject_type: str
    subject_id: UUID
    occurred_at: datetime
    actor: UUID | None = None  # None for news
    # Whose followers see it.
    audiences: tuple[Followed, ...] = ()
    place: Place = (None, None)
    genre_ids: tuple[UUID, ...] = ()
    payload: dict[str, Any] = field(default_factory=dict)
    expires_at: datetime | None = None
    version: int = 0


class Items:
    def __init__(self, others: Others, follower_limit: int | None) -> None:
        self._others = others
        self._limit = follower_limit

    async def add(self, conn: Connection, event_id: str, item: Item) -> None:
        item_id = uuid.uuid4()
        city, country = item.place
        added = await conn.execute(
            """INSERT INTO feed_items
                   (id, source_event_id, type, actor_profile_id, subject_type, subject_id,
                    subject_version, city_key, country, genre_ids, payload, occurred_at, expires_at)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
               ON CONFLICT (source_event_id) DO NOTHING""",
            (
                item_id,
                UUID(event_id),
                item.type,
                item.actor,
                item.subject_type,
                item.subject_id,
                item.version,
                city,
                country,
                list(item.genre_ids),
                json.dumps(item.payload),
                item.occurred_at,
                item.expires_at,
            ),
        )
        if added.rowcount:
            await self.add_audiences(conn, item_id, item.occurred_at, item.audiences)

    async def add_audiences(
        self, conn: Connection, item_id: UUID, occurred_at: datetime, new: Sequence[Followed]
    ) -> None:
        """Decides now, and for good, how each audience gets the item (decision 0010)."""
        counts = await self._others.follower_counts(new)
        for audience, count in zip(new, counts, strict=True):
            is_copied = self._limit is None or (self._limit > 0 and count <= self._limit)
            await conn.execute(
                """INSERT INTO feed_item_audiences
                       (feed_item_id, target_type, target_id, delivery, occurred_at)
                   VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING""",
                (item_id, *audience, "fanout" if is_copied else "merge", occurred_at),
            )
            if is_copied:
                # In this transaction. Lost in a crash, nobody would notice it is missing.
                job = FeedFanoutJob(
                    feed_item_id=str(item_id), split_audience=SplitAudience(target=target(audience))
                )
                job.occurred_at.FromDatetime(occurred_at)
                await announce(conn, JOBS, job, aggregate_id=str(item_id), key=str(uuid.uuid4()))


async def remove(
    conn: Connection, subject_type: str, subject_id: UUID, actor: UUID | None = None
) -> None:
    """For good. Copies in feeds stay until they are trimmed, but are not shown."""
    await conn.execute(
        """UPDATE feed_items SET status = 'removed', payload = '{}'
           WHERE subject_type = %(type)s AND subject_id = %(id)s AND status = 'active'
             AND (%(actor)s::uuid IS NULL OR actor_profile_id = %(actor)s)""",
        {"type": subject_type, "id": subject_id, "actor": actor},
    )
