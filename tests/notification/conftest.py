"""Alerts on a real Postgres and Redis."""

import asyncio
import http.client
import json
import uuid
from collections.abc import AsyncIterator, Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from frikkinwave.common.v1.types_pb2 import ProfileStatus
from frikkinwave.events.v1.concert_pb2 import (
    ConcertCancelled,
    ConcertCreated,
    ConcertEvent,
    ConcertReminderDue,
    ConcertSnapshot,
    ConcertUpdated,
)
from frikkinwave.events.v1.profile_pb2 import (
    BandAdminChanged,
    ProfileCreated,
    ProfileEvent,
    ProfileSnapshot,
)
from frikkinwave_service.database import Database
from frikkinwave_service.http import HttpServer
from frikkinwave_service.live import Publisher
from frikkinwave_service.migrations import upgrade
from google.protobuf.message import Message
from notification_service import api
from notification_service.__main__ import MIGRATIONS
from notification_service.deciding import Decider
from notification_service.streams import Streams
from testcontainers.core.container import DockerContainer
from testcontainers.core.wait_strategies import LogMessageWaitStrategy

from tests import conftest
from tests.api import Contract
from tests.fake_profile import Answer
from tests.service.conftest import Door, anyio_backend, ask, free_port, kafka
from tests.service.test_tokens import CSRF, Auth, token, verifier

__all__ = ["anyio_backend", "kafka"]
CONTRACT = Contract("notification.yaml")
NOW = datetime.now(UTC)


def new_id() -> str:
    return str(uuid.uuid4())


@pytest.fixture(scope="module", autouse=True)
def _tables(db: conftest.Database) -> None:
    upgrade(db.dsn, MIGRATIONS)


@pytest.fixture(scope="session")
def redis() -> Iterator[tuple[str, int]]:
    container = DockerContainer(conftest.image("redis-live")).with_exposed_ports(6379)
    with container.waiting_for(LogMessageWaitStrategy("Ready to accept connections")):
        yield container.get_container_host_ip(), int(container.get_exposed_port(6379))


def stamped[M: Message](event: M, *, by: str = "", version: int = 1) -> M:
    """As the outbox would do it. by: the user who did it."""
    metadata: Any = event.metadata  # type: ignore[attr-defined]
    metadata.event_id = new_id()
    metadata.aggregate_version = version
    metadata.actor_user_id = by
    metadata.occurred_at.GetCurrentTime()
    return event


class Browser:
    """One open stream, read in a thread."""

    def __init__(self, port: int, user: str, seen: int | None, lasts: timedelta) -> None:
        self.lines: list[str] = []
        self.ended = False
        self.status = 0
        # Not the shared threads: a crowd would use them up.
        self._thread = ThreadPoolExecutor(1)
        self._line = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
        self._headers = {"Cookie": f"access_token={token(sub=user, exp=datetime.now(UTC) + lasts)}"}
        if seen is not None:
            self._headers["Last-Event-ID"] = str(seen)

    async def __aenter__(self) -> "Browser":
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(self._thread, self._connect)
        self._reading = loop.run_in_executor(self._thread, self._read)
        return self

    def _connect(self) -> None:
        self._line.request("GET", "/v1/live", headers=self._headers)
        self._answer = self._line.getresponse()
        self.status = self._answer.status

    def _read(self) -> None:
        try:
            while line := self._answer.readline():
                self.lines.append(line.decode().strip())
        except (OSError, ValueError, AttributeError):
            pass
        self.ended = True

    @property
    def hints(self) -> list[int]:
        return [json.loads(line[6:])["seq"] for line in self.lines if line.startswith("data: ")]

    async def __aexit__(self, *_: object) -> None:
        if (sock := self._line.sock) is not None:
            sock.close()
        raw = getattr(self._answer.fp, "raw", None)
        if raw is not None and getattr(raw, "_sock", None) is not None:
            raw._sock.shutdown(2) if raw._sock.fileno() >= 0 else None
        await self._reading
        self._thread.shutdown()


class World:
    def __init__(
        self,
        db: conftest.Database,
        database: Database,
        decider: Decider,
        streams: Streams,
        port: int,
        redis: Door,
    ) -> None:
        self.db = db
        self.database = database
        self.decider = decider
        self.streams = streams
        self.port = port
        self.redis = redis
        self.users: dict[str, str] = {}  # who runs each profile

    async def hear(self, *events: Message, hint: bool = True) -> None:
        for event in events:
            async with self.database.transaction() as conn:
                afterwards = await self.decider.handle(conn, [event])
            if hint:
                await afterwards()

    async def profile(self, name: str = "Rude", user: str | None = None) -> str:
        """A musician or venue. Its user is in users."""
        found, user = new_id(), user or new_id()
        self.users[found] = user
        await self.hear(created(found, name, user))
        return found

    async def band(self, *admins: str, name: str = "The Rudes") -> str:
        """admins are musicians."""
        band = new_id()
        await self.hear(created(band, name, ""))
        for admin in admins:
            await self.hear(admin_changed(band, admin, self.users[admin], is_admin=True))
        for admin in admins:  # as if they had read this
            self.db.run("DELETE FROM notifications WHERE user_id = %s", self.users[admin])
        return band

    async def ask(
        self, user: str, method: str = "GET", path: str = "", body: object = None
    ) -> Answer:
        address = f"/v1/notifications{path}"
        headers = {"Cookie": f"access_token={token(sub=user)}", "X-CSRF-Token": CSRF}
        if body is not None:
            headers["Content-Type"] = "application/json"
        text = json.dumps(body) if body is not None else None
        reply = await ask(self.port, address, method=method, headers=headers, body=text)
        CONTRACT.check(method, address, reply.status, reply.text)
        return Answer(reply.status, reply.text)

    async def alerts(self, profile: str) -> list[dict[str, Any]]:
        """What the person who runs this profile sees, newest first."""
        answer = await self.ask(self.users[profile])
        assert answer.status == 200, answer.body
        found: list[dict[str, Any]] = answer.body["items"]
        return found

    async def types(self, profile: str) -> list[str]:
        return [alert["type"] for alert in await self.alerts(profile)]

    def browser(
        self, profile: str, *, seen: int | None = None, lasts: timedelta = timedelta(minutes=15)
    ) -> Browser:
        return Browser(self.port, self.users[profile], seen, lasts)


def created(profile: str, name: str, user: str) -> ProfileEvent:
    snapshot = ProfileSnapshot(
        id=profile,
        display_name=name,
        owner_user_id=user,
        status=ProfileStatus.PROFILE_STATUS_ACTIVE,
    )
    return stamped(ProfileEvent(profile_created=ProfileCreated(profile=snapshot)), by=user)


def admin_changed(
    band: str, musician: str, user: str, *, is_admin: bool, by: str = ""
) -> ProfileEvent:
    fact = BandAdminChanged(
        band_id=band, musician_id=musician, musician_user_id=user, is_admin=is_admin
    )
    return stamped(ProfileEvent(band_admin_changed=fact), by=by)


class Concert:
    def __init__(self, venue: str, *bands: str, in_days: int = 10) -> None:
        self.id = new_id()
        self.venue = venue
        self.bands = list(bands)
        self.title = "Rude night"
        self.starts_at = NOW + timedelta(days=in_days)

    def _snapshot(self) -> ConcertSnapshot:
        found = ConcertSnapshot(
            id=self.id,
            venue_id=self.venue,
            title=self.title,
            time_zone="Asia/Kolkata",
            performer_band_ids=self.bands,
        )
        found.starts_at.FromDatetime(self.starts_at)
        return found

    def created(self, by: str = "") -> ConcertEvent:
        fact = ConcertCreated(concert=self._snapshot())
        return stamped(ConcertEvent(concert_created=fact), by=by)

    def updated(self, by: str = "", **more: Any) -> ConcertEvent:
        fact = ConcertUpdated(concert=self._snapshot(), **more)
        return stamped(ConcertEvent(concert_updated=fact), by=by)

    def cancelled(self, by: str = "") -> ConcertEvent:
        fact = ConcertCancelled(concert=self._snapshot())
        return stamped(ConcertEvent(concert_cancelled=fact), by=by)

    def reminder(self) -> ConcertEvent:
        return stamped(
            ConcertEvent(concert_reminder_due=ConcertReminderDue(concert=self._snapshot()))
        )


@pytest.fixture
async def world(db: conftest.Database, redis: tuple[str, int]) -> AsyncIterator[World]:
    port, stop = free_port(), asyncio.Event()
    async with (
        Door(*redis).standing() as door,
        Database(db.dsn, connections=20) as database,
        Publisher(f"redis://127.0.0.1:{door.port}/0") as publisher,
    ):
        streams = Streams(database, f"redis://127.0.0.1:{door.port}/0", look_every=60)
        app = api.create(verifier(Auth()), database, streams)
        server = HttpServer(app, port=port, host="127.0.0.1")
        running = [asyncio.create_task(part.run(stop)) for part in (streams, server)]
        await server.started.wait()
        yield World(db, database, Decider(publisher), streams, port, door)
        stop.set()
        await asyncio.gather(*running)
