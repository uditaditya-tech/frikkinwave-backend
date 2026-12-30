"""Moves saved events to Kafka, in order, without losing any."""

import asyncio

from prometheus_client import Counter, Gauge

from frikkinwave_service.cleanup import repeat_hourly
from frikkinwave_service.database import Database
from frikkinwave_service.errors import is_outage
from frikkinwave_service.kafka import Publisher, Record
from frikkinwave_service.logs import Log
from frikkinwave_service.waiting import Backoff, pause

log = Log(__name__)
PUBLISHED = Counter("outbox_published_total", "Events moved to Kafka", ["topic"])
OLDEST = Gauge("outbox_oldest_unpublished_seconds", "Age of the oldest event still waiting")

# Only one relay works at a time. During a deploy two run, and both sending would
# mix up the order. The lock ends with the transaction, even after a crash.
LOCK = "SELECT pg_try_advisory_xact_lock(hashtext('outbox-relay'))"
NEXT = """SELECT id, topic, key, payload,
                 extract(epoch FROM clock_timestamp() - created_at)::float8
          FROM outbox_events WHERE published_at IS NULL ORDER BY position LIMIT %s"""
DONE = "UPDATE outbox_events SET published_at = clock_timestamp() WHERE id = ANY(%s)"
CLEAN = """DELETE FROM outbox_events WHERE id IN (
               SELECT id FROM outbox_events
               WHERE published_at < now() - interval '7 days' LIMIT 5000)"""


class OutboxRelay:
    def __init__(
        self, database: Database, publisher: Publisher, *, batch: int = 500, every: float = 0.1
    ) -> None:
        self.started = asyncio.Event()
        self._database = database
        self._publisher = publisher
        self._batch = batch
        self._every = every

    async def run(self, stop: asyncio.Event) -> None:
        self.started.set()
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(repeat_hourly(self._database, CLEAN, stop))
            tasks.create_task(self._move_until(stop))

    async def _move_until(self, stop: asyncio.Event) -> None:
        backoff = Backoff()
        while not stop.is_set():
            try:
                moved = await self.move_batch()
            except Exception as error:
                if not is_outage(error):
                    raise
                delay = backoff.next()
                log.warning("Cannot move events yet", error, retry_in_s=delay)
                await pause(delay, stop)
                continue
            backoff.reset()
            if moved < self._batch:
                await pause(self._every, stop)

    async def move_batch(self) -> int:
        """A crash after publishing leaves the rows unmarked, so they are sent
        again. That is why every consumer must ignore repeats.
        """
        async with self._database.transaction() as conn:
            locked = await (await conn.execute(LOCK)).fetchone()
            if not locked or not locked[0]:
                return 0
            rows = await (await conn.execute(NEXT, (self._batch,))).fetchall()
            OLDEST.set(rows[0][4] if rows else 0)
            if not rows:
                return 0
            await self._publisher.publish(
                [Record(topic, key.encode(), payload) for _, topic, key, payload, _ in rows]
            )
            await conn.execute(DONE, ([row[0] for row in rows],))
        for row in rows:
            PUBLISHED.labels(topic=row[1]).inc()
        return len(rows)
