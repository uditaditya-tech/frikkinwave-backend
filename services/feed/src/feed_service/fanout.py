"""feed-fanout: copies an item into the feed of every follower, in batches.

One job reads one page of followers, sends it on as batches, and then a job for the next
page. So a large audience never keeps a worker busy for long, and other items get their
turn in between. Any job may run twice: an entry can exist only once.
"""

import random
import uuid
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC
from uuid import UUID

from frikkinwave.jobs.v1.feed_fanout_pb2 import FeedFanoutJob, SplitAudience, WriteEntries
from frikkinwave_service import tracing
from frikkinwave_service.database import Database, fetch_one
from frikkinwave_service.kafka import Record

from feed_service.items import JOBS
from feed_service.others import Others, followed

BATCH = 1000
KEEP = 500
TRIM_ONE_IN = 50

type Publish = Callable[[Sequence[Record]], Awaitable[None]]


class FanOut:
    def __init__(
        self,
        database: Database,
        others: Others,
        publish: Publish,
        *,
        trim_one_in: int = TRIM_ONE_IN,
    ) -> None:
        self._database = database
        self._others = others
        self._publish = publish
        self._trim_one_in = trim_one_in

    async def work(self, job: FeedFanoutJob) -> None:
        match job.WhichOneof("work"):
            case "split_audience":
                await self._split(job)
            case "write_entries":
                await self._write(job)

    async def _split(self, job: FeedFanoutJob) -> None:
        wanted = job.split_audience
        kind, target_id = followed(wanted.target)
        async with self._database.transaction() as conn:
            row = await fetch_one(
                conn,
                """SELECT 1 FROM feed_items i JOIN feed_item_audiences a ON a.feed_item_id = i.id
                   WHERE i.id = %(id)s AND i.status = 'active'
                     AND a.target_type = %(type)s AND a.target_id = %(target)s""",
                id=UUID(job.feed_item_id),
                type=kind,
                target=target_id,
            )
        if row is None:
            return  # deleted in the meantime, or the band left the concert
        followers, following_page = await self._others.followers(wanted.target, wanted.page_token)
        jobs = [
            self._next(job, write=WriteEntries(owner_profile_ids=followers[start : start + BATCH]))
            for start in range(0, len(followers), BATCH)
        ]
        if following_page:
            page = SplitAudience(target=wanted.target, page_token=following_page)
            jobs.append(self._next(job, split=page))
        if jobs:
            await self._publish(jobs)

    @staticmethod
    def _next(
        job: FeedFanoutJob, *, write: WriteEntries | None = None, split: SplitAudience | None = None
    ) -> Record:
        """With a key of its own, so that one author is spread over all partitions."""
        new = FeedFanoutJob(
            feed_item_id=job.feed_item_id,
            occurred_at=job.occurred_at,
            write_entries=write,
            split_audience=split,
        )
        new.metadata.event_id = str(uuid.uuid4())
        new.metadata.occurred_at.GetCurrentTime()
        new.metadata.producer = "feed"
        new.metadata.aggregate_id = job.feed_item_id
        new.metadata.traceparent = tracing.outgoing().get("traceparent", "")
        return Record(JOBS, new.metadata.event_id.encode(), new.SerializeToString())

    async def _write(self, job: FeedFanoutJob) -> None:
        # In a fixed order, so that two workers with the same job cannot deadlock.
        owners = sorted(UUID(owner) for owner in job.write_entries.owner_profile_ids)
        async with self._database.transaction() as conn:
            await conn.execute(
                """INSERT INTO feed_entries (owner_profile_id, feed_item_id, occurred_at)
                   SELECT owner, %s, %s FROM unnest(%s::uuid[]) AS owner
                   ON CONFLICT DO NOTHING""",
                (UUID(job.feed_item_id), job.occurred_at.ToDatetime(tzinfo=UTC), owners),
            )
            # Trimming every feed each time would cost more than the copying itself.
            unlucky = [one for one in owners if random.random() * self._trim_one_in < 1]  # noqa: S311
            if unlucky:
                await conn.execute(
                    """DELETE FROM feed_entries e
                       USING unnest(%s::uuid[]) AS o (id),
                             LATERAL (SELECT occurred_at FROM feed_entries
                                      WHERE owner_profile_id = o.id
                                      ORDER BY occurred_at DESC OFFSET %s LIMIT 1) AS oldest
                       WHERE e.owner_profile_id = o.id AND e.occurred_at < oldest.occurred_at""",
                    (unlucky, KEEP - 1),
                )
