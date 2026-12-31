"""Search on a real Qdrant and Redis. Profile is replaced by a fake, the model by the
pretended one, which costs nothing.
"""

import asyncio
import uuid
from collections.abc import AsyncIterator, Iterator, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlencode

import pytest
from frikkinwave.common.v1.types_pb2 import CatalogItem, ProfileStatus, ProfileType, PublicLocation
from frikkinwave.events.v1.concert_pb2 import ConcertCreated, ConcertEvent, ConcertSnapshot
from frikkinwave.events.v1.profile_pb2 import (
    ProfileCreated,
    ProfileEvent,
    ProfileSnapshot,
    ProfileUpdated,
)
from frikkinwave.events.v1.social_pb2 import PostDeleted, PostPublished, SocialEvent
from frikkinwave.jobs.v1.search_reindex_pb2 import SearchReindexJob
from frikkinwave.profile.v1.profile_service_pb2_grpc import add_ProfileServiceServicer_to_server
from frikkinwave_service.cache import Cache
from frikkinwave_service.errors import Unavailable
from frikkinwave_service.http import HttpServer
from frikkinwave_service.models import Pretend, Schema
from frikkinwave_service.rpc import GrpcServer, channel
from google.protobuf.message import Message
from search_service import api
from search_service.asking import Asking
from search_service.index import Index
from search_service.indexing import Indexer
from search_service.meaning import Meaning
from search_service.pages import Pages
from search_service.understanding import GENRES, INSTRUMENTS, Understanding, guess
from testcontainers.core.container import DockerContainer
from testcontainers.core.wait_strategies import HttpWaitStrategy, LogMessageWaitStrategy

from tests.api import Contract
from tests.conftest import image
from tests.fake_profile import Answer, FakeProfile
from tests.service.conftest import Door, anyio_backend, ask, free_port, kafka
from tests.service.test_tokens import Auth, token, verifier

__all__ = ["anyio_backend", "kafka"]
CONTRACT = Contract("search.yaml")


@pytest.fixture(scope="session")
def qdrant() -> Iterator[tuple[str, int]]:
    container = DockerContainer(image("qdrant")).with_exposed_ports(6333)
    with container.waiting_for(HttpWaitStrategy(6333, "/readyz")):
        yield container.get_container_host_ip(), int(container.get_exposed_port(6333))


@pytest.fixture(scope="session")
def redis() -> Iterator[tuple[str, int]]:
    container = DockerContainer(image("redis-cache")).with_exposed_ports(6379)
    with container.waiting_for(LogMessageWaitStrategy("Ready to accept connections")):
        yield container.get_container_host_ip(), int(container.get_exposed_port(6379))


class Model(Pretend):
    """Counts what it is asked. Can be down, or wait until a test lets it go on."""

    def __init__(self) -> None:
        super().__init__(guess)
        self.embedded: list[str] = []
        self.read: list[str] = []
        self.is_down = False
        self.go = asyncio.Event()
        self.go.set()

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        self.embedded += texts
        await self.go.wait()
        if self.is_down:
            raise Unavailable
        return await super().embed(texts)

    async def answer(self, task: str, instructions: str, text: str, schema: Schema) -> Any:
        self.read.append(text)
        await self.go.wait()
        if self.is_down:
            raise Unavailable
        return await super().answer(task, instructions, text, schema)


def stamped[M: Message](event: M, *, version: int = 0, at: datetime | None = None) -> M:
    metadata: Any = event.metadata  # type: ignore[attr-defined]
    metadata.event_id = str(uuid.uuid4())
    metadata.aggregate_version = version
    metadata.occurred_at.FromDatetime(at or datetime.now(UTC))
    return event


class Person:
    def __init__(self, world: "World", user: str, profile: str) -> None:
        self.world = world
        self.user = user
        self.id = profile

    async def ask(self, path: str, **query: object) -> Answer:
        headers = {
            "Cookie": f"access_token={token(sub=self.user)}",
            "X-Acting-Profile-Id": self.id,
        }
        address = f"{path}?{urlencode(query, doseq=True)}"
        reply = await ask(self.world.port, address, headers=headers)
        CONTRACT.check("GET", path, reply.status, reply.text)
        return Answer(reply.status, reply.text)

    async def search(self, q: str, **query: object) -> dict[str, Any]:
        answer = await self.ask("/v1/search", q=q, **query)
        assert answer.status == 200, answer.body
        body: dict[str, Any] = answer.body
        return body

    async def find(self, q: str, **query: object) -> list[str]:
        return [item["id"] for item in (await self.search(q, **query))["items"]]


class World:
    def __init__(
        self,
        index: Index,
        cache: Cache,
        profile: FakeProfile,
        model: Model,
        indexer: Indexer,
        understanding: Understanding,
        port: int,
        doors: tuple[Door, Door],
    ) -> None:
        self.index = index
        self.cache = cache
        self.profile = profile
        self.model = model
        self.indexer = indexer
        self.understanding = understanding
        self.meaning = Meaning(index, model, every=0.05)
        self.port = port
        self.qdrant, self.redis = doors

    async def hear(self, *messages: Message) -> None:
        for message in messages:
            await self.indexer.handle(message)

    async def learn(self) -> None:
        """Until every text has its meaning."""
        while await self.meaning.work():
            pass

    def person(self, kind: str = "musician") -> Person:
        user, profile = self.profile.add(kind)
        return Person(self, str(user), profile)

    def snapshot(
        self,
        who: Person,
        name: str = "Rude",
        *,
        bio: str = "",
        plays: Sequence[str] = (),
        genres: Sequence[str] = (),
        city: str = "Noida",
        country: str = "IN",
        status: str = "active",
    ) -> ProfileSnapshot:
        self.profile.places[who.id] = PublicLocation(city=city, country=country)

        def items(catalog: Any, names: Sequence[str]) -> list[CatalogItem]:
            return [CatalogItem(id=catalog[n.casefold()].id, name=n) for n in names]

        return ProfileSnapshot(
            id=who.id,
            type=self.profile.types.get(who.id, ProfileType.PROFILE_TYPE_MUSICIAN),
            status=ProfileStatus.Value(f"PROFILE_STATUS_{status.upper()}"),
            display_name=name,
            bio=bio,
            location=self.profile.places[who.id],
            instruments=items(INSTRUMENTS, plays),
            genres=items(GENRES, genres),
        )

    async def joins(self, kind: str = "musician", name: str = "Rude", **more: Any) -> Person:
        """A new profile, already in the index."""
        who = self.person(kind)
        await self.hear(created(self.snapshot(who, name, **more)))
        return who

    async def posts(self, author: Person, caption: str, *, at: datetime | None = None) -> str:
        post = str(uuid.uuid4())
        await self.hear(published(post, author, caption, at=at))
        return post

    async def payload(self, thing: str) -> dict[str, Any]:
        one = uuid.UUID(thing)
        return (await self.index.load([one])).get(one, {})


def created(one: ProfileSnapshot, *, version: int = 1, at: datetime | None = None) -> ProfileEvent:
    event = ProfileEvent(profile_created=ProfileCreated(profile=one))
    return stamped(event, version=version, at=at)


def updated(one: ProfileSnapshot, version: int) -> ProfileEvent:
    return stamped(ProfileEvent(profile_updated=ProfileUpdated(profile=one)), version=version)


def copy_of(one: ProfileSnapshot, version: int) -> SearchReindexJob:
    return stamped(SearchReindexJob(profile=one), version=version)


def a_post(post: str, author: Person, caption: str, at: datetime | None = None) -> PostPublished:
    fact = PostPublished(post_id=post, author_profile_id=author.id, caption=caption)
    fact.published_at.FromDatetime(at or datetime.now(UTC))
    return fact


def published(
    post: str, author: Person, caption: str, *, at: datetime | None = None
) -> SocialEvent:
    return stamped(SocialEvent(post_published=a_post(post, author, caption, at)), at=at)


def deleted(post: str, author: Person, *, at: datetime | None = None) -> SocialEvent:
    fact = PostDeleted(post_id=post, author_profile_id=author.id)
    return stamped(SocialEvent(post_deleted=fact), at=at)


def concert(
    venue: Person, title: str, *bands: Person, hours: float = 24, version: int = 1
) -> ConcertEvent:
    one = ConcertSnapshot(
        id=str(uuid.uuid4()),
        venue_id=venue.id,
        title=title,
        performer_band_ids=[band.id for band in bands],
    )
    one.starts_at.FromDatetime(datetime.now(UTC) + timedelta(hours=hours))
    return stamped(ConcertEvent(concert_created=ConcertCreated(concert=one)), version=version)


@asynccontextmanager
async def a_world(
    qdrant: tuple[str, int], redis: tuple[str, int], *, a_day: int = 500, patience: float = 5
) -> AsyncIterator[World]:
    stop, fake, model, port = asyncio.Event(), FakeProfile(), Model(), free_port()
    grpc = GrpcServer(lambda server: add_ProfileServiceServicer_to_server(fake, server), port=0)
    async with (
        Door(*qdrant).standing() as to_qdrant,
        Door(*redis).standing() as to_redis,
        Index(f"http://127.0.0.1:{to_qdrant.port}", f"search_{uuid.uuid4().hex}") as index,
        Cache(f"redis://127.0.0.1:{to_redis.port}/0", patience=2) as cache,
        asyncio.TaskGroup() as tasks,
    ):
        await index.prepare(shards=2, copies=1)
        # Nothing kept from another test.
        assert cache._redis is not None
        await cache._redis.flushdb()
        tasks.create_task(grpc.run(stop))
        await grpc.started.wait()
        async with channel(f"127.0.0.1:{grpc.port}") as profile:
            asking = Asking(profile, cache, deadline=2)
            understanding = Understanding(model, cache, patience=patience, searches_a_day=a_day)
            app = api.create(verifier(Auth()), asking, Pages(index, cache, asking, understanding))
            server = HttpServer(app, port=port, host="127.0.0.1")
            tasks.create_task(server.run(stop))
            await server.started.wait()
            yield World(
                index,
                cache,
                fake,
                model,
                Indexer(index, profile),
                understanding,
                port,
                (to_qdrant, to_redis),
            )
            model.go.set()
            stop.set()
            await asyncio.sleep(0.1)


@pytest.fixture
async def world(qdrant: tuple[str, int], redis: tuple[str, int]) -> AsyncIterator[World]:
    async with a_world(qdrant, redis) as world:
        yield world
