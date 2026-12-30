"""Filling feeds on a real Postgres. Kafka is left out, except in test_fanout.py."""

import asyncio
import uuid
from collections import deque
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from feed_service.__main__ import MIGRATIONS
from feed_service.fanout import FanOut
from feed_service.filling import Filler
from feed_service.others import Others
from frikkinwave.common.v1.types_pb2 import PublicLocation
from frikkinwave.events.v1.concert_pb2 import (
    ConcertCancelled,
    ConcertCreated,
    ConcertEvent,
    ConcertReminderDue,
    ConcertSnapshot,
    ConcertUpdated,
)
from frikkinwave.events.v1.social_pb2 import FollowAdded, FollowRemoved, PostPublished, SocialEvent
from frikkinwave.jobs.v1.feed_fanout_pb2 import FeedFanoutJob
from frikkinwave.profile.v1.profile_service_pb2_grpc import add_ProfileServiceServicer_to_server
from frikkinwave.social.v1.social_service_pb2_grpc import add_SocialServiceServicer_to_server
from frikkinwave_service.database import Database
from frikkinwave_service.kafka import Record
from frikkinwave_service.migrations import upgrade
from frikkinwave_service.rpc import GrpcServer, channel
from google.protobuf.message import Message

from tests import conftest
from tests.fake_profile import FakeProfile
from tests.fake_social import FakeSocial, target
from tests.service.conftest import anyio_backend, kafka

__all__ = ["anyio_backend", "kafka"]
NOW = datetime.now(UTC)


def new_id() -> str:
    return str(uuid.uuid4())


@pytest.fixture(scope="module", autouse=True)
def _tables(db: conftest.Database) -> None:
    upgrade(db.dsn, MIGRATIONS)


def stamped[M: Message](event: M, *, version: int = 1, at: datetime | None = None) -> M:
    """As the outbox would do it."""
    metadata: Any = event.metadata  # type: ignore[attr-defined]
    metadata.event_id = new_id()
    metadata.aggregate_version = version
    metadata.occurred_at.FromDatetime(at or datetime.now(UTC))
    return event


def post(author: str, *, at: datetime | None = None, post_id: str | None = None) -> SocialEvent:
    fact = PostPublished(post_id=post_id or new_id(), author_profile_id=author, caption="Private")
    fact.published_at.FromDatetime(at or datetime.now(UTC))
    return stamped(SocialEvent(post_published=fact))


class Concert:
    """One concert and the events about it."""

    def __init__(self, venue: str, *bands: str) -> None:
        self.id = new_id()
        self.venue = venue
        self.bands = list(bands)
        self.starts_at = NOW + timedelta(days=10)
        self._version = 0

    def _snapshot(self) -> ConcertSnapshot:
        found = ConcertSnapshot(
            id=self.id,
            venue_id=self.venue,
            title="Rude night",
            time_zone="Asia/Kolkata",
            performer_band_ids=self.bands,
        )
        found.starts_at.FromDatetime(self.starts_at)
        return found

    def _next(self, event: ConcertEvent) -> ConcertEvent:
        self._version += 1
        return stamped(event, version=self._version)

    def created(self, *, shared: bool = True) -> ConcertEvent:
        fact = ConcertCreated(concert=self._snapshot(), share_to_feed=shared)
        return self._next(ConcertEvent(concert_created=fact))

    def updated(self) -> ConcertEvent:
        return self._next(ConcertEvent(concert_updated=ConcertUpdated(concert=self._snapshot())))

    def moved(self, starts_at: datetime) -> ConcertEvent:
        fact = ConcertUpdated()
        fact.previous_starts_at.FromDatetime(self.starts_at)
        self.starts_at = starts_at
        fact.concert.CopyFrom(self._snapshot())
        return self._next(ConcertEvent(concert_updated=fact))

    def cancelled(self) -> ConcertEvent:
        fact = ConcertCancelled(concert=self._snapshot())
        return self._next(ConcertEvent(concert_cancelled=fact))

    def reminder(self) -> ConcertEvent:
        fact = ConcertReminderDue(concert=self._snapshot())
        return self._next(ConcertEvent(concert_reminder_due=fact))


class World:
    def __init__(
        self, db: conftest.Database, database: Database, others: Others, limit: int | None
    ) -> None:
        self.db = db
        self.database = database
        self.others = others
        self.profile = FakeProfile()
        self.social = FakeSocial()
        self.limit = limit
        self.jobs: deque[FeedFanoutJob] = deque()
        self._position = db.value("SELECT coalesce(max(position), 0) FROM outbox_events")

    def person(self, kind: str = "band", city: str = "Noida", country: str = "IN") -> str:
        _, profile = self.profile.add(kind)
        self.profile.places[profile] = PublicLocation(city=city, country=country)
        return profile

    async def hear(self, *events: Message, copy: bool = True) -> None:
        filler = Filler(self.others, self.limit)
        for event in events:
            async with self.database.transaction() as conn:
                await filler.fill(conn, [event])
        self._collect()
        if copy:
            await self.copy()

    def _collect(self) -> None:
        """What the outbox relay would do."""
        for position, payload in self.db.rows(
            """SELECT position, payload FROM outbox_events
               WHERE topic = 'feed.fanout-jobs' AND position > %s ORDER BY position""",
            self._position,
        ):
            self._position = position
            self.jobs.append(FeedFanoutJob.FromString(payload))

    async def publish(self, records: Sequence[Record]) -> None:
        self.jobs += [FeedFanoutJob.FromString(record.value or b"") for record in records]

    async def copy(self, *, repeat: bool = False) -> int:
        """Does the jobs until none are left. Returns how many there were."""
        fan_out = FanOut(self.database, self.others, self.publish)
        done = 0
        while self.jobs:
            job = self.jobs.popleft()
            await fan_out.work(job)
            if repeat and job.WhichOneof("work") == "write_entries":
                await fan_out.work(job)
            done += 1
        return done

    async def follow(self, follower: str, found: str, kind: str = "profile") -> None:
        self.social.follow(found, follower)
        fact = FollowAdded(follower_profile_id=follower, target=target(found, kind))
        await self.hear(stamped(SocialEvent(follow_added=fact)))

    async def unfollow(self, follower: str, found: str, kind: str = "profile") -> None:
        self.social.followers[found].discard(follower)
        fact = FollowRemoved(follower_profile_id=follower, target=target(found, kind))
        await self.hear(stamped(SocialEvent(follow_removed=fact)))

    def feed(self, owner: str) -> list[str]:
        """Which things were copied into this feed and can be shown, newest first."""
        rows = self.db.rows(
            """SELECT i.subject_id FROM feed_entries e JOIN feed_items i ON i.id = e.feed_item_id
               WHERE e.owner_profile_id = %s AND i.status = 'active'
               ORDER BY e.occurred_at DESC""",
            owner,
        )
        return [str(row[0]) for row in rows]

    def items(self, subject: str, status: str = "active") -> list[tuple[Any, ...]]:
        return self.db.rows(
            """SELECT type, payload, subject_version FROM feed_items
               WHERE subject_id = %s AND status = %s ORDER BY occurred_at""",
            subject,
            status,
        )

    def audiences(self, subject: str) -> dict[str, str]:
        rows = self.db.rows(
            """SELECT a.target_id, a.delivery FROM feed_item_audiences a
               JOIN feed_items i ON i.id = a.feed_item_id
               WHERE i.subject_id = %s AND i.status = 'active'""",
            subject,
        )
        return {str(found): delivery for found, delivery in rows}


@asynccontextmanager
async def answering(profile: FakeProfile, social: FakeSocial) -> AsyncIterator[str]:
    """Both services on one address."""
    stop = asyncio.Event()
    fake = GrpcServer(
        lambda server: add_ProfileServiceServicer_to_server(profile, server),
        lambda server: add_SocialServiceServicer_to_server(social, server),
        port=0,
    )
    running = asyncio.create_task(fake.run(stop))
    await fake.started.wait()
    try:
        yield f"127.0.0.1:{fake.port}"
    finally:
        stop.set()
        await running


@pytest.fixture
async def world(db: conftest.Database) -> AsyncIterator[World]:
    profile, social = FakeProfile(), FakeSocial()
    async with (
        answering(profile, social) as address,
        channel(address) as line,
        Database(db.dsn, connections=20) as database,
    ):
        found = World(db, database, Others(line, line), limit=10)
        found.profile, found.social = profile, social
        yield found
