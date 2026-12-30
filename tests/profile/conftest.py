"""Profile on a real Postgres. Tokens are signed here, in Auth's place."""

import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Sequence
from typing import Any
from uuid import UUID

import pytest
from frikkinwave.events.v1.profile_pb2 import ProfileEvent
from frikkinwave.profile.v1.profile_service_pb2_grpc import add_ProfileServiceServicer_to_server
from frikkinwave_service.database import Database
from frikkinwave_service.http import HttpServer
from frikkinwave_service.migrations import upgrade
from frikkinwave_service.rpc import GrpcServer
from google.protobuf.message import Message
from profile_service import api
from profile_service.__main__ import MIGRATIONS
from profile_service.grpc_api import ProfileService
from profile_service.reactions import react

from tests import conftest
from tests.api import Contract
from tests.media.memory import MemoryStorage
from tests.service.conftest import anyio_backend, ask, free_port, kafka
from tests.service.test_tokens import CSRF, Auth, token, verifier

__all__ = ["anyio_backend", "kafka"]
CONTRACT = Contract("profile.yaml")
HOME = {"address": "12 Secret Lane", "lat": 28.57123, "lng": 77.32456}


@pytest.fixture(scope="module", autouse=True)
def _tables(db: conftest.Database) -> None:
    upgrade(db.dsn, MIGRATIONS)


class Answer:
    def __init__(self, status: int, text: str) -> None:
        self.status = status
        self.body: Any = json.loads(text) if text else None

    @property
    def code(self) -> str:
        return str(self.body["code"])


class Person:
    """Somebody signed in, or a visitor when user is None."""

    def __init__(self, world: "World", user: UUID | None) -> None:
        self.world = world
        self._user = user
        self.musician = ""

    @property
    def user(self) -> UUID:
        assert self._user is not None
        return self._user

    async def ask(
        self,
        method: str,
        path: str,
        body: object = None,
        *,
        acting: str | None = None,
        cookies: str = "",
    ) -> Answer:
        headers = {"Content-Type": "application/json", "X-CSRF-Token": CSRF, "Cookie": cookies}
        if self._user:
            headers["Cookie"] += f"; access_token={token(sub=str(self._user))}"
        if acting:
            headers["X-Acting-Profile-Id"] = acting
        content = None if body is None else json.dumps(body)
        reply = await ask(self.world.port, path, method=method, headers=headers, body=content)
        CONTRACT.check(method, path, reply.status, reply.text)
        return Answer(reply.status, reply.text)

    async def get(self, path: str, **more: Any) -> Any:
        answer = await self.ask("GET", path, **more)
        assert answer.status == 200, answer.body
        return answer.body

    async def create(self, kind: str, **more: object) -> dict[str, Any]:
        body = {
            "type": kind,
            "handle": uuid.uuid4().hex[:20],
            "display_name": f"A {kind}",
            "city": "Noida",
            "country": "IN",
            "share_to_feed": True,
        }
        if kind == "jampad":
            body["jampad"] = HOME | {"area": "Sector 62"}
        if kind == "venue":
            body["venue"] = HOME
        answer = await self.ask("POST", "/v1/profiles", body | more)
        assert answer.status == 201, answer.body
        made: dict[str, Any] = answer.body
        return made

    async def request(self, acting: str, kind: str, target: str, **more: object) -> Answer:
        body = {"kind": kind, "target_profile_id": target} | more
        return await self.ask("POST", "/v1/membership-requests", body, acting=acting)

    async def answer(
        self, acting: str, request_id: str, how: str = "accept", *, share: bool = True
    ) -> Answer:
        body = {"share_to_feed": share} if how == "accept" else None
        path = f"/v1/membership-requests/{request_id}/{how}"
        return await self.ask("POST", path, body, acting=acting)


class World:
    def __init__(self, port: int, grpc_port: int, db: conftest.Database, database: Database):
        self.port = port
        self.grpc_port = grpc_port
        self.db = db
        self.database = database

    @property
    def visitor(self) -> Person:
        return Person(self, None)

    def person(self) -> Person:
        return Person(self, uuid.uuid4())

    async def musician(self, **more: object) -> Person:
        person = self.person()
        person.musician = (await person.create("musician", **more))["id"]
        return person

    async def band(self, *members: Person, admins: int = 1) -> str:
        """The first member creates it. The first few are admins."""
        band: str = (await members[0].create("band"))["id"]
        for number, member in enumerate(members[1:], start=1):
            made = await members[0].request(band, "invite", member.musician)
            assert (await member.answer(member.musician, made.body["id"])).status == 200
            if number < admins:
                path = f"/v1/bands/{band}/members/{member.musician}"
                assert (await members[0].ask("PATCH", path, {"is_admin": True})).status == 200
        return band

    async def members(self, band: str, state: str = "active") -> list[tuple[str, bool]]:
        found = await self.visitor.get(f"/v1/bands/{band}/members?state={state}&limit=100")
        return [(item["musician"]["id"], item["is_admin"]) for item in found["items"]]

    async def react(self, *events: Message) -> None:
        async with self.database.transaction() as conn:
            await react(conn, events)

    def events(self, profile_id: object) -> list[ProfileEvent]:
        rows = self.db.rows(
            "SELECT payload FROM outbox_events WHERE topic = 'profile.events' AND key = %s"
            " ORDER BY position",
            str(profile_id),
        )
        events = [ProfileEvent.FromString(row[0]) for row in rows]
        versions = [event.metadata.aggregate_version for event in events]
        # Consumers rely on this to ignore anything older than what they have.
        assert versions == list(range(1, len(events) + 1))
        return events

    def facts(self, profile_id: object) -> list[str]:
        return [str(event.WhichOneof("payload")) for event in self.events(profile_id)]


@pytest.fixture
async def world(db: conftest.Database) -> AsyncIterator[World]:
    port, stop = free_port(), asyncio.Event()
    async with Database(db.dsn, connections=20) as database:
        service = ProfileService(database)
        rpc = GrpcServer(lambda s: add_ProfileServiceServicer_to_server(service, s), port=0)
        rest = HttpServer(
            api.create(database, verifier(Auth()), MemoryStorage()), port=port, host="127.0.0.1"
        )
        parts: Sequence[HttpServer | GrpcServer] = (rest, rpc)
        tasks = [asyncio.create_task(part.run(stop)) for part in parts]
        for part in parts:
            await part.started.wait()
        yield World(port, rpc.port, db, database)
        stop.set()
        await asyncio.gather(*tasks)
