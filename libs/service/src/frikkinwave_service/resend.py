"""Sends everything a service has to search.reindex, so that Search can be rebuilt."""

import uuid
from collections.abc import Awaitable, Callable, Sequence
from uuid import UUID

from frikkinwave.jobs.v1.search_reindex_pb2 import SearchReindexJob

from frikkinwave_service.database import Connection, Database
from frikkinwave_service.kafka import Publisher, Record
from frikkinwave_service.logs import Log

log = Log(__name__)
TOPIC = "search.reindex"
PAGE = 500
START = UUID(int=0)

type Page = Callable[[Connection, UUID, int], Awaitable[Sequence[SearchReindexJob]]]


async def resend(database: Database, publisher: Publisher, producer: str, page: Page) -> int:
    """page(conn, after, limit) returns what comes after that ID, in the order of IDs.

    It fills in aggregate_id, aggregate_version, and in occurred_at when the thing was made.
    """
    sent, after = 0, START
    while True:
        async with database.transaction() as conn:
            jobs = await page(conn, after, PAGE)
        if not jobs:
            log.info("Everything was sent again", topic=TOPIC, count=sent)
            return sent
        for job in jobs:
            job.metadata.event_id = str(uuid.uuid4())
            job.metadata.producer = producer
        await publisher.publish(
            [
                Record(TOPIC, job.metadata.aggregate_id.encode(), job.SerializeToString())
                for job in jobs
            ]
        )
        sent += len(jobs)
        after = UUID(jobs[-1].metadata.aggregate_id)
