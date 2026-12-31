"""counter-worker through a real Kafka: crashes, repeats, and several at once."""

import asyncio
import random
import uuid
from collections.abc import Sequence

import pytest
from frikkinwave.common.v1.types_pb2 import Target, TargetType
from frikkinwave.events.v1.likes_pb2 import LikeEvent
from frikkinwave.events.v1.metadata_pb2 import EventMetadata
from frikkinwave.events.v1.social_pb2 import FollowAdded, FollowRemoved, SocialEvent
from frikkinwave_service.consumer import EventConsumer
from frikkinwave_service.database import Connection, Database
from frikkinwave_service.kafka import Publisher, Record
from google.protobuf.message import Message
from social_service import counting

from tests import conftest
from tests.service.conftest import Kafka, until

pytestmark = pytest.mark.anyio


def like(target: str, delta: int = 1) -> LikeEvent:
    return LikeEvent(
        metadata=EventMetadata(event_id=str(uuid.uuid4())),
        target=Target(type=TargetType.TARGET_TYPE_POST, id=target),
        delta=delta,
    )


def total(db: conftest.Database, target: str) -> int:
    rows = db.rows("SELECT count FROM like_counts WHERE target_id = %s", target)
    return int(rows[0][0]) if rows else 0


async def test_adding_up(db: conftest.Database) -> None:
    post, person = str(uuid.uuid4()), str(uuid.uuid4())
    target = Target(type=TargetType.TARGET_TYPE_PROFILE, id=person)
    fan = str(uuid.uuid4())
    events: list[Message] = [
        like(post, -1),  # arrives before its like
        SocialEvent(follow_added=FollowAdded(follower_profile_id=fan, target=target)),
        SocialEvent(follow_added=FollowAdded(follower_profile_id=person, target=target)),
        SocialEvent(follow_removed=FollowRemoved(follower_profile_id=fan, target=target)),
    ]
    async with Database(db.dsn) as database, database.transaction() as conn:
        await counting.count(conn, events)
        await counting.count(conn, [like(post), like(post)])
        await counting.count(conn, [])
    assert total(db, post) == 1
    assert db.value("SELECT count FROM follower_counts WHERE target_id = %s", person) == 1


@pytest.mark.parametrize("batch", [1, 100])
async def test_the_total_is_right_after_crashes_and_repeats(
    db: conftest.Database, kafka: Kafka, batch: int
) -> None:
    topic = kafka.topic(partitions=4)
    posts = [str(uuid.uuid4()) for _ in range(3)]
    events = [like(random.choice(posts), random.choice([1, 1, -1])) for _ in range(400)]
    wanted = {post: sum(e.delta for e in events if e.target.id == post) for post in posts}
    sent = events + random.sample(events, 100)  # Kafka delivers some twice
    records = [
        Record(topic, str(random.random()).encode(), event.SerializeToString()) for event in sent
    ]
    await Publisher(kafka.bootstrap).publish(records)

    async def slowly(conn: Connection, batch: Sequence[Message]) -> None:
        await counting.count(conn, batch)
        await asyncio.sleep(0.01)  # so that crashes hit an unfinished transaction

    async with Database(db.dsn) as database:

        def worker() -> EventConsumer[LikeEvent]:
            return EventConsumer(
                f"count-{topic}",
                {topic: LikeEvent},
                slowly,
                database=database,
                bootstrap=kafka.bootstrap,
                batch=batch,
            )

        stop = asyncio.Event()
        doomed = asyncio.create_task(worker().run(asyncio.Event()))
        await until(lambda: any(total(db, post) for post in posts))
        doomed.cancel()
        await asyncio.wait([doomed])
        workers = [asyncio.create_task(worker().run(stop)) for _ in range(2)]
        await until(lambda: kafka.unread(topic, f"count-{topic}") == 0, within=120)
        stop.set()
        await asyncio.gather(*workers)
    assert {post: total(db, post) for post in posts} == wanted


async def test_two_workers_with_the_same_posts_do_not_deadlock(db: conftest.Database) -> None:
    posts = [str(uuid.uuid4()) for _ in range(40)]

    async def work(database: Database) -> None:
        for _ in range(15):
            mixed = random.sample(posts, len(posts))
            async with database.transaction() as conn:
                await counting.count(conn, [like(post) for post in mixed])

    async with Database(db.dsn) as database:
        await asyncio.gather(*(work(database) for _ in range(6)))
    assert {total(db, post) for post in posts} == {90}
