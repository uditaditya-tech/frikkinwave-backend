"""A real Kafka, and a door in front of Postgres that a test can shut."""

import asyncio
import contextlib
import http.client
import itertools
import json
import logging
import random
import socket
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import dataclass
from urllib.parse import urlsplit

import pytest
from confluent_kafka import Consumer, Message, TopicPartition
from confluent_kafka.admin import AdminClient, NewTopic  # type: ignore[attr-defined]
from frikkinwave_service import tracing
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from testcontainers.core.container import DockerContainer
from testcontainers.core.wait_strategies import LogMessageWaitStrategy

from tests.conftest import image


@pytest.fixture(scope="session")
def anyio_backend() -> str:
    return "asyncio"


# Below 32768, where Linux and macOS take the ports of outgoing connections from. One of
# those could take the port between the moment it is picked and the moment it is used.
_PORTS = itertools.cycle(random.sample(range(20_000, 32_000), 12_000))


def free_port() -> int:
    while True:
        port = next(_PORTS)
        with socket.socket() as probe:
            if probe.connect_ex(("127.0.0.1", port)) == 0:
                continue  # somebody listens there
        with socket.socket() as probe:
            try:
                probe.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port


class Kafka:
    def __init__(self, bootstrap: str) -> None:
        self.bootstrap = bootstrap
        self._admin = AdminClient({"bootstrap.servers": bootstrap})

    def topic(self, *, partitions: int = 1) -> str:
        return self.create(f"t{uuid.uuid4().hex}", partitions)

    def create(self, name: str, partitions: int = 1) -> str:
        for future in self._admin.create_topics([NewTopic(name, partitions, 1)]).values():
            future.result(timeout=30)
        return name

    def read(self, topic: str) -> list[Message]:
        """Everything stored in the topic so far, one partition after another."""
        reader = Consumer({"bootstrap.servers": self.bootstrap, "group.id": uuid.uuid4().hex})
        try:
            found: list[Message] = []

            for partition in reader.list_topics(topic, 10).topics[topic].partitions:
                place = TopicPartition(topic, partition, 0)
                _, end = reader.get_watermark_offsets(place, timeout=10)
                reader.assign([place])
                while end and (
                    not found
                    or found[-1].partition() != partition
                    or (found[-1].offset() or 0) < end - 1
                ):
                    message = reader.poll(10)
                    assert message is not None
                    assert message.error() is None
                    found.append(message)
            return found
        finally:
            reader.close()

    def unread(self, topic: str, group: str) -> int:
        """How many messages the group has not confirmed."""

        reader = Consumer({"bootstrap.servers": self.bootstrap, "group.id": group})
        try:
            places = [
                TopicPartition(topic, number)
                for number in reader.list_topics(topic, 10).topics[topic].partitions
            ]
            return sum(
                reader.get_watermark_offsets(place, timeout=10)[1] - max(place.offset, 0)
                for place in reader.committed(places, timeout=10)
            )
        finally:
            reader.close()


@pytest.fixture(scope="session")
def kafka() -> Iterator[Kafka]:
    port = free_port()
    container = (
        DockerContainer(image("kafka"))
        .with_bind_ports(19092, port)
        .with_envs(
            KAFKA_NODE_ID="1",
            KAFKA_PROCESS_ROLES="broker,controller",
            KAFKA_CONTROLLER_QUORUM_VOTERS="1@localhost:9093",
            KAFKA_CONTROLLER_LISTENER_NAMES="CONTROLLER",
            KAFKA_LISTENERS="HOST://:19092,CONTROLLER://:9093",
            KAFKA_ADVERTISED_LISTENERS=f"HOST://127.0.0.1:{port}",
            KAFKA_LISTENER_SECURITY_PROTOCOL_MAP="HOST:PLAINTEXT,CONTROLLER:PLAINTEXT",
            KAFKA_INTER_BROKER_LISTENER_NAME="HOST",
            KAFKA_AUTO_CREATE_TOPICS_ENABLE="false",
            KAFKA_OFFSETS_TOPIC_REPLICATION_FACTOR="1",
            KAFKA_OFFSETS_TOPIC_NUM_PARTITIONS="1",
            KAFKA_GROUP_INITIAL_REBALANCE_DELAY_MS="0",
            KAFKA_HEAP_OPTS="-Xms384m -Xmx384m",
        )
        .waiting_for(LogMessageWaitStrategy("Kafka Server started"))
    )
    with container:
        yield Kafka(f"127.0.0.1:{port}")


class Door:
    """Stands between a service and a server. Shut it to simulate an outage."""

    def __init__(self, host: str, port: int) -> None:
        self._target = (host, port)
        self._open = True
        self._writers: set[asyncio.StreamWriter] = set()
        self._tasks: set[asyncio.Task[None]] = set()
        self.port = 0

    def shut(self) -> None:
        self._open = False
        for writer in self._writers:
            writer.transport.abort()

    def open(self) -> None:
        self._open = True

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if not self._open:
            writer.transport.abort()
            return
        far_reader, far_writer = await asyncio.open_connection(*self._target)
        self._writers |= {writer, far_writer}
        for source, sink in ((reader, far_writer), (far_reader, writer)):
            task = asyncio.create_task(self._copy(source, sink))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    @staticmethod
    async def _copy(source: asyncio.StreamReader, sink: asyncio.StreamWriter) -> None:
        with contextlib.suppress(ConnectionError):
            while data := await source.read(65536):
                sink.write(data)
                await sink.drain()
        sink.close()

    @asynccontextmanager
    async def standing(self) -> AsyncIterator["Door"]:
        server = await asyncio.start_server(self._accept, "127.0.0.1", 0)
        self.port = server.sockets[0].getsockname()[1]
        try:
            yield self
        finally:
            self.shut()
            server.close()


@asynccontextmanager
async def door_to(dsn: str) -> AsyncIterator[tuple[Door, str]]:
    parts = urlsplit(dsn)
    assert parts.hostname
    assert parts.port
    async with Door(parts.hostname, parts.port).standing() as door:
        yield door, dsn.replace(f"{parts.hostname}:{parts.port}", f"127.0.0.1:{door.port}")


async def until(true: Callable[[], bool | Awaitable[bool]], within: float = 30) -> None:
    async with asyncio.timeout(within):
        while True:
            found = true()
            if found if isinstance(found, bool) else await found:
                return
            await asyncio.sleep(0.05)


@pytest.fixture(autouse=True)
def _quiet() -> None:
    logging.getLogger("frikkinwave_service").setLevel(logging.CRITICAL)


@dataclass
class Reply:
    status: int
    headers: dict[str, str]
    text: str
    set_cookies: tuple[str, ...] = ()

    @property
    def code(self) -> object:
        return json.loads(self.text)["code"]


# Their own threads. The server shares the process, and with few processors, waiting
# clients would take every thread it needs to answer them.
CLIENTS = ThreadPoolExecutor(64)


async def ask(
    port: int,
    path: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: str | None = None,
) -> Reply:
    """A real request over the network."""

    def send() -> Reply:
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
        try:
            connection.request(method, path, body, headers or {})
            answer = connection.getresponse()
            named = {name.lower(): value for name, value in answer.getheaders()}
            cookies = tuple(v for k, v in answer.getheaders() if k.lower() == "set-cookie")
            return Reply(answer.status, named, answer.read().decode(), cookies)
        finally:
            connection.close()

    return await asyncio.get_running_loop().run_in_executor(CLIENTS, send)


@pytest.fixture(scope="session")
def _spans() -> InMemorySpanExporter:
    exporter = InMemorySpanExporter()
    provider = tracing.configure("tests", endpoint=None, sample_ratio=1)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    return exporter


@pytest.fixture
def spans(_spans: InMemorySpanExporter) -> InMemorySpanExporter:
    _spans.clear()
    return _spans
