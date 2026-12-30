"""Chat on a real Postgres and Redis, with real sockets. Profile is replaced by a fake."""

import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import websockets
from chat_service import api
from chat_service.__main__ import MIGRATIONS
from chat_service.access import Access
from chat_service.reactions import Reactions
from chat_service.sockets import Sockets
from frikkinwave.events.v1.chat_pb2 import ChatEvent, MessageSent
from frikkinwave.events.v1.profile_pb2 import ProfileEvent
from frikkinwave.profile.v1.profile_service_pb2_grpc import add_ProfileServiceServicer_to_server
from frikkinwave_service.database import Database
from frikkinwave_service.http import HttpServer
from frikkinwave_service.live import Publisher
from frikkinwave_service.migrations import upgrade
from frikkinwave_service.rpc import GrpcServer, channel
from jsonschema import Draft202012Validator
from testcontainers.core.container import DockerContainer
from testcontainers.core.wait_strategies import LogMessageWaitStrategy

from tests import conftest
from tests.api import REGISTRY, Contract
from tests.fake_profile import Answer, FakeProfile
from tests.service.conftest import Door, anyio_backend, ask, free_port, until
from tests.service.test_tokens import CSRF, Auth, token, verifier

__all__ = ["anyio_backend"]
CONTRACT = Contract("chat.yaml")
FRAME = Draft202012Validator(
    {"$ref": "http://contracts/chat.yaml#/components/schemas/ServerFrame"}, registry=REGISTRY
)
WEB = "http://localhost:3000"


@pytest.fixture(scope="module", autouse=True)
def _tables(db: conftest.Database) -> None:
    upgrade(db.dsn, MIGRATIONS)


@pytest.fixture(scope="session")
def redis() -> Iterator[tuple[str, int]]:
    container = DockerContainer(conftest.image("redis-live")).with_exposed_ports(6379)
    with container.waiting_for(LogMessageWaitStrategy("Ready to accept connections")):
        yield container.get_container_host_ip(), int(container.get_exposed_port(6379))


class Tab:
    """One open socket. Every frame is held to the contract."""

    def __init__(self, line: websockets.ClientConnection, profile: str) -> None:
        self.line = line
        self.profile = profile
        self.frames: list[dict[str, Any]] = []

    async def listen(self) -> None:
        async for text in self.line:
            frame = json.loads(text)
            FRAME.validate(frame)
            self.frames.append(frame)

    async def say(self, talk: str, body: str = "hello", **more: Any) -> str:
        """Returns the message's client ID, without waiting for the ack."""
        frame = {
            "type": "send",
            "acting_profile_id": self.profile,
            "conversation_id": talk,
            "client_message_id": str(uuid.uuid4()),
            "body": body,
        } | more
        await self.line.send(json.dumps(frame))
        return str(frame["client_message_id"])

    def of(self, kind: str) -> list[dict[str, Any]]:
        return [frame for frame in self.frames if frame["type"] == kind]

    async def wait(self, kind: str, count: int = 1) -> dict[str, Any]:
        """The newest frame of this kind, once there are count of them."""
        await until(lambda: len(self.of(kind)) >= count, within=5)
        return self.of(kind)[-1]

    async def closed(self, within: float = 5) -> int | None:
        async with asyncio.timeout(within):
            await self.line.wait_closed()
        return self.line.close_code


class Person:
    """Someone acting as one profile."""

    def __init__(self, world: "World", profile: str, user: str) -> None:
        self.world = world
        self.id = profile
        self.user = user

    async def ask(self, method: str, path: str, body: object = None, port: int = 0) -> Answer:
        headers = {
            "Cookie": f"access_token={token(sub=self.user)}",
            "X-CSRF-Token": CSRF,
            "X-Acting-Profile-Id": self.id,
        }
        if body is not None:
            headers["Content-Type"] = "application/json"
        reply = await ask(
            port or self.world.port,
            path,
            method=method,
            headers=headers,
            body=json.dumps(body) if body is not None else None,
        )
        CONTRACT.check(method, path, reply.status, reply.text)
        return Answer(reply.status, reply.text)

    async def write(self, to: "Person", body: str = "hello", client: str = "") -> Answer:
        return await self.ask(
            "POST",
            "/v1/messages",
            {
                "to_profile_id": to.id,
                "client_message_id": client or str(uuid.uuid4()),
                "body": body,
            },
        )

    async def box(self, name: str = "inbox") -> list[dict[str, Any]]:
        answer = await self.ask("GET", f"/v1/conversations?box={name}")
        assert answer.status == 200, answer.body
        found: list[dict[str, Any]] = answer.body["items"]
        return found

    async def messages(self, talk: str, query: str = "") -> list[dict[str, Any]]:
        answer = await self.ask("GET", f"/v1/conversations/{talk}/messages{query}")
        assert answer.status == 200, answer.body
        found: list[dict[str, Any]] = answer.body["items"]
        return found

    @asynccontextmanager
    async def tab(
        self, *, port: int = 0, lasts: timedelta = timedelta(minutes=15)
    ) -> AsyncIterator[Tab]:
        cookie = f"access_token={token(sub=self.user, exp=datetime.now(UTC) + lasts)}"
        async with websockets.connect(
            f"ws://127.0.0.1:{port or self.world.port}/v1/chat/socket",
            origin=websockets.Origin(WEB),
            additional_headers={"Cookie": cookie},
        ) as line:
            tab = Tab(line, self.id)
            listening = asyncio.create_task(tab.listen())
            try:
                yield tab
            finally:
                await line.close()
                listening.cancel()
                await asyncio.wait([listening])


class World:
    def __init__(
        self,
        db: conftest.Database,
        database: Database,
        profile: FakeProfile,
        live: Publisher,
        ports: list[int],
        pods: list[Sockets],
        redis: Door,
    ) -> None:
        self.db = db
        self.database = database
        self.profile = profile
        self.live = live
        self.port, self.other_port = ports
        self.pods = pods
        self.redis = redis

    def person(self, kind: str = "musician") -> Person:
        user, profile = self.profile.add(kind)
        return Person(self, profile, str(user))

    def admin_of(self, band: Person) -> Person:
        """One more admin."""
        user = str(uuid.uuid4())
        self.profile.admins.setdefault(band.id, []).append(user)
        return Person(self, band.id, user)

    async def friends(self) -> tuple[Person, Person, str]:
        """Two people who have written to each other, and their conversation."""
        one, two = self.person(), self.person()
        first = await one.write(two)
        assert first.status == 201, first.body
        assert (await two.write(one)).status == 201
        return one, two, first.body["conversation_id"]

    async def hear(self, *events: ProfileEvent) -> None:
        async with self.database.transaction() as conn:
            afterwards = await Reactions(self.live).react(conn, events)
        await afterwards()

    def events(self, talk: str) -> list[ChatEvent]:
        rows = self.db.rows(
            "SELECT payload FROM outbox_events WHERE key = %s ORDER BY position", talk
        )
        return [ChatEvent.FromString(row[0]) for row in rows]

    def sent(self, talk: str) -> list[MessageSent]:
        return [e.message_sent for e in self.events(talk) if e.HasField("message_sent")]


@pytest.fixture
async def world(db: conftest.Database, redis: tuple[str, int]) -> AsyncIterator[World]:
    """Two pods, because the two sides of a chat are usually on different ones."""
    stop, fake, ports = asyncio.Event(), FakeProfile(), [free_port(), free_port()]
    grpc = GrpcServer(lambda server: add_ProfileServiceServicer_to_server(fake, server), port=0)
    async with (
        Door(*redis).standing() as door,
        Database(db.dsn, connections=20) as database,
        Publisher(f"redis://127.0.0.1:{door.port}/0") as live,
        asyncio.TaskGroup() as tasks,
    ):
        tasks.create_task(grpc.run(stop))
        await grpc.started.wait()
        async with channel(f"127.0.0.1:{grpc.port}") as profile:
            pods = []
            for port in ports:
                sockets = Sockets(f"redis://127.0.0.1:{door.port}/0")
                app = api.create(
                    database,
                    verifier(Auth()),
                    Access(profile, deadline=2),
                    live,
                    sockets,
                    web_url=WEB,
                )
                server = HttpServer(app, port=port, host="127.0.0.1", sockets=True)
                tasks.create_task(sockets.run(stop))
                tasks.create_task(server.run(stop))
                await server.started.wait()
                await until(lambda one=sockets: one._subscriber._line is not None, within=10)  # type: ignore[misc]
                pods.append(sockets)
            yield World(db, database, fake, live, ports, pods, door)
            stop.set()
            await asyncio.sleep(0.2)
