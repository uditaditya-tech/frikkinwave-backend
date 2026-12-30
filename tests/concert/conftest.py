"""Concert on a real Postgres."""

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from concert_service import api
from concert_service.__main__ import MIGRATIONS
from concert_service.access import Access
from concert_service.reactions import react
from concert_service.reminders import remind
from frikkinwave.events.v1.concert_pb2 import ConcertEvent
from frikkinwave.profile.v1.profile_service_pb2_grpc import add_ProfileServiceServicer_to_server
from frikkinwave_service.database import Database
from frikkinwave_service.http import HttpServer
from frikkinwave_service.migrations import upgrade
from frikkinwave_service.rpc import GrpcServer, channel
from google.protobuf.message import Message

from tests import conftest
from tests.api import Contract
from tests.fake_profile import Answer, FakeProfile
from tests.service.conftest import anyio_backend, ask, free_port, kafka
from tests.service.test_tokens import CSRF, Auth, token, verifier

__all__ = ["anyio_backend", "kafka"]
CONTRACT = Contract("concert.yaml")


@pytest.fixture(scope="module", autouse=True)
def _tables(db: conftest.Database) -> None:
    upgrade(db.dsn, MIGRATIONS)


def in_hours(hours: float) -> str:
    return (datetime.now(UTC) + timedelta(hours=hours)).isoformat()


class Person:
    """Somebody signed in, with one venue or band."""

    def __init__(self, world: "World", user: UUID | None, profile: str) -> None:
        self.world = world
        self.user = user
        self.id = profile

    async def ask(self, method: str, path: str, body: object = None) -> Answer:
        headers = {"Content-Type": "application/json", "X-CSRF-Token": CSRF}
        if self.user:
            headers["Cookie"] = f"access_token={token(sub=str(self.user))}"
            headers["X-Acting-Profile-Id"] = self.id
        content = None if body is None else json.dumps(body)
        reply = await ask(self.world.port, path, method=method, headers=headers, body=content)
        CONTRACT.check(method, path, reply.status, reply.text)
        return Answer(reply.status, reply.text)

    async def get(self, path: str) -> Any:
        answer = await self.ask("GET", path)
        assert answer.status == 200, answer.body
        return answer.body

    async def announce(self, *bands: "Person", **more: object) -> Answer:
        body = {
            "client_request_id": str(uuid.uuid4()),
            "title": "Friday night",
            "starts_at": in_hours(72),
            "time_zone": "Asia/Kolkata",
            "performer_band_ids": [band.id for band in bands],
            "share_to_feed": True,
        }
        return await self.ask("POST", "/v1/concerts", body | more)

    async def concert(self, *bands: "Person", **more: object) -> dict[str, Any]:
        answer = await self.announce(*bands, **more)
        assert answer.status == 201, answer.body
        made: dict[str, Any] = answer.body
        return made

    async def change(self, concert: dict[str, Any], **fields: object) -> Answer:
        body = {"version": concert["version"]} | fields
        return await self.ask("PATCH", f"/v1/concerts/{concert['id']}", body)

    async def withdraw(self, concert: dict[str, Any]) -> int:
        return (await self.ask("POST", f"/v1/concerts/{concert['id']}/withdraw")).status

    async def cancel(self, concert: dict[str, Any]) -> Answer:
        return await self.ask("POST", f"/v1/concerts/{concert['id']}/cancel")


class World:
    def __init__(
        self, port: int, db: conftest.Database, database: Database, profile: FakeProfile
    ) -> None:
        self.port = port
        self.db = db
        self.database = database
        self.profile = profile

    @property
    def visitor(self) -> Person:
        return Person(self, None, "")

    def person(self, kind: str) -> Person:
        return Person(self, *self.profile.add(kind))

    def venue(self) -> Person:
        return self.person("venue")

    def band(self) -> Person:
        return self.person("band")

    async def react(self, *events: Message) -> None:
        for event in events:
            async with self.database.transaction() as conn:
                await react(conn, [event])

    async def remind(self) -> None:
        while True:
            async with self.database.transaction() as conn:
                if not await remind(conn):
                    return

    def events(self, concert: dict[str, Any]) -> list[ConcertEvent]:
        rows = self.db.rows(
            """SELECT payload FROM outbox_events WHERE topic = 'concert.events' AND key = %s
               ORDER BY position""",
            concert["id"],
        )
        found = [ConcertEvent.FromString(row[0]) for row in rows]
        versions = [event.metadata.aggregate_version for event in found]
        assert versions == sorted(set(versions)), "each change has its own version, in order"
        return found

    def facts(self, concert: dict[str, Any]) -> list[str]:
        return [str(event.WhichOneof("payload")) for event in self.events(concert)]

    def begin(self, concert: dict[str, Any]) -> None:
        """As if the concert started an hour ago."""
        self.db.run(
            "UPDATE concerts SET starts_at = now() - interval '1 hour' WHERE id = %s",
            concert["id"],
        )


@pytest.fixture
async def world(db: conftest.Database) -> AsyncIterator[World]:
    port, stop, profile = free_port(), asyncio.Event(), FakeProfile()
    fake = GrpcServer(lambda s: add_ProfileServiceServicer_to_server(profile, s), port=0)
    async with Database(db.dsn, connections=20) as database:
        tasks = [asyncio.create_task(fake.run(stop))]
        await fake.started.wait()
        async with channel(f"127.0.0.1:{fake.port}") as line:
            # Longer than in production, because all tests share one busy machine.
            app = api.create(database, verifier(Auth()), Access(line, deadline=3))
            rest = HttpServer(app, port=port, host="127.0.0.1")
            tasks.append(asyncio.create_task(rest.run(stop)))
            await rest.started.wait()
            yield World(port, db, database, profile)
            stop.set()
            await asyncio.gather(*tasks)
