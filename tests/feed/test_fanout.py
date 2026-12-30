"""Copying to followers, by hand and through a real Kafka."""

import asyncio
import uuid
from datetime import timedelta

import pytest
from feed_service.fanout import KEEP, FanOut
from feed_service.filling import TOPICS, Filler
from feed_service.items import JOBS
from frikkinwave.jobs.v1.feed_fanout_pb2 import FeedFanoutJob, WriteEntries
from frikkinwave_service.consumer import EventConsumer, JobConsumer
from frikkinwave_service.kafka import Publisher, Record
from frikkinwave_service.relay import OutboxRelay

from tests.feed.conftest import NOW, World, new_id, post
from tests.service.conftest import Kafka, until

pytestmark = pytest.mark.anyio
COPIES = (
    "SELECT count(*), count(DISTINCT owner_profile_id) FROM feed_entries WHERE feed_item_id = %s"
)


def item_of(world: World, subject: str) -> uuid.UUID:
    found: uuid.UUID = world.db.value("SELECT id FROM feed_items WHERE subject_id = %s", subject)
    return found


async def test_every_follower_exactly_once(world: World) -> None:
    world.limit = None
    band = world.person()
    world.social.follow(band, *(new_id() for _ in range(12_345)))
    event = post(band)
    await world.hear(event, copy=False)
    # Pages of 5000, 5000 and 2345, each in batches of 1000.
    assert await world.copy(repeat=True) == 3 + 5 + 5 + 3
    item = item_of(world, event.post_published.post_id)
    assert world.db.rows(COPIES, item) == [(12_345, 12_345)]


async def test_a_deleted_post_is_not_copied(world: World) -> None:
    band = world.person()
    world.social.follow(band, new_id())
    event = post(band)
    await world.hear(event, copy=False)
    world.db.run(
        "UPDATE feed_items SET status = 'removed' WHERE subject_id = %s",
        event.post_published.post_id,
    )
    assert await world.copy() == 1


async def test_feeds_are_trimmed(world: World) -> None:
    owner, other = new_id(), new_id()
    fan_out = FanOut(world.database, world.others, world.publish, trim_one_in=1)
    for person in (owner, other):
        world.db.run(
            """INSERT INTO feed_entries
               SELECT %s, gen_random_uuid(), %s - n * interval '1 minute'
               FROM generate_series(1, 700) AS n""",
            person,
            NOW,
        )
    job = FeedFanoutJob(
        feed_item_id=new_id(), write_entries=WriteEntries(owner_profile_ids=[owner])
    )
    job.occurred_at.FromDatetime(NOW)
    await fan_out.work(job)
    left = """SELECT count(*), min(occurred_at), max(occurred_at) FROM feed_entries
              WHERE owner_profile_id = %s"""
    assert world.db.rows(left, owner) == [(KEEP, NOW - timedelta(minutes=KEEP - 1), NOW)]
    assert world.db.rows(left, other)[0][0] == 700


async def test_a_crash_halfway_loses_and_repeats_nothing(world: World, kafka: Kafka) -> None:
    """The whole path. Workers are cut off again and again, as if their pod had died."""
    for topic in (*TOPICS, JOBS):
        kafka.create(topic, partitions=4)
    band, other, fan = world.person(), world.person(), world.person()
    world.social.follow(band, *(new_id() for _ in range(20_000)))
    world.social.follow(other, fan)
    world.social.most_in_page = 1500
    publisher = Publisher(kafka.bootstrap)
    events = [post(band), post(other)]

    def parts() -> list[asyncio.Task[None]]:
        never = asyncio.Event()
        filler = Filler(world.others, None)
        fan_out = FanOut(world.database, world.others, publisher.publish)
        return [
            asyncio.create_task(part.run(never))
            for part in (
                OutboxRelay(world.database, publisher),
                EventConsumer(
                    "feed", TOPICS, filler.fill, database=world.database, bootstrap=kafka.bootstrap
                ),
                JobConsumer(
                    "feed-fanout", {JOBS: FeedFanoutJob}, fan_out.work, bootstrap=kafka.bootstrap
                ),
            )
        ]

    def copied(event: int) -> tuple[int, int]:
        rows = world.db.rows(
            """SELECT count(*), count(DISTINCT owner_profile_id) FROM feed_entries
               WHERE feed_item_id IN (SELECT id FROM feed_items WHERE subject_id = %s)""",
            events[event].post_published.post_id,
        )
        return int(rows[0][0]), int(rows[0][1])

    await publisher.publish(
        [Record("social.events", b"post", event.SerializeToString()) for event in events]
    )
    running = parts()
    for wanted in (1, 6000, 12_000):
        await until(lambda wanted=wanted: copied(0)[0] >= wanted)  # type: ignore[misc]
        for task in running:
            task.cancel()
        await asyncio.gather(*running, return_exceptions=True)
        running = parts()
    await until(lambda: copied(0)[0] >= 20_000 and copied(1)[0] >= 1, within=60)
    await until(lambda: kafka.unread(JOBS, "feed-fanout") == 0)
    for task in running:
        task.cancel()
    await asyncio.gather(*running, return_exceptions=True)
    assert (copied(0), copied(1)) == ((20_000, 20_000), (1, 1))
