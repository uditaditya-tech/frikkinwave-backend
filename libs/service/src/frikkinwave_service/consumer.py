"""Handles each event's effect once, although Kafka may deliver it twice."""

import asyncio
import uuid
from collections import defaultdict
from collections.abc import Awaitable, Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from time import perf_counter

import confluent_kafka
from confluent_kafka import KafkaException, TopicPartition
from google.protobuf.message import DecodeError, Message
from opentelemetry.trace import SpanKind
from prometheus_client import Counter, Histogram

from frikkinwave_service import tracing
from frikkinwave_service.cleanup import repeat_hourly
from frikkinwave_service.database import Connection, Database
from frikkinwave_service.errors import is_outage
from frikkinwave_service.kafka import CLIENT_LOG, Publisher, Record
from frikkinwave_service.logs import Log
from frikkinwave_service.waiting import Backoff, pause

log = Log(__name__)
HANDLED = Counter("events_total", "Events by result", ["consumer", "topic", "result"])
DURATION = Histogram("event_batch_seconds", "Time to handle one batch", ["consumer"])

# In the same transaction as the effect. A repeat returns nothing. A second
# consumer holding the same event waits here until the first one is finished.
REMEMBER = """INSERT INTO processed_events (consumer, event_id)
              SELECT %s, id FROM unnest(%s::uuid[]) AS id ORDER BY id
              ON CONFLICT DO NOTHING RETURNING event_id"""
# Must outlast Kafka's own history (7 days at most), or an old event read again
# would take effect twice.
CLEAN = """DELETE FROM processed_events WHERE (consumer, event_id) IN (
               SELECT consumer, event_id FROM processed_events
               WHERE processed_at < now() - interval '14 days' LIMIT 5000)"""

type Partition = tuple[str, int]
type AfterCommit = Callable[[], Awaitable[None]]
type Handler[M: Message] = Callable[[Connection, Sequence[M]], Awaitable[AfterCommit | None]]


@dataclass(frozen=True, slots=True)
class _Raw:
    topic: str
    partition: int
    offset: int
    key: bytes | None
    value: bytes


@dataclass(frozen=True, slots=True)
class _Event[M: Message]:
    id: uuid.UUID
    message: M
    raw: _Raw

    @property
    def trace(self) -> dict[str, str]:
        return {"traceparent": self.message.metadata.traceparent}  # type: ignore[attr-defined]


class _Consumer[M: Message]:
    """- The system is down: waits, for as long as it takes.
    - The event itself fails: after a few attempts it moves to
      <topic>.<name>.dlq, and later events continue without it.
    """

    def __init__(
        self,
        name: str,
        topics: Mapping[str, type[M]],
        *,
        bootstrap: str,
        group: str = "",  # its place in Kafka, if that is not its name
        batch: int = 1,
        attempts: int = 5,
        keep_alive_every: float = 10.0,
    ) -> None:
        self.started = asyncio.Event()
        self._name = name
        self._topics = topics
        self._batch = batch
        self._attempts = attempts
        self._keep_alive_every = keep_alive_every
        self._dead_letters = Publisher(bootstrap)
        self._settings = {
            "bootstrap.servers": bootstrap,
            "group.id": group or name,
            "enable.auto.commit": False,
            "auto.offset.reset": "earliest",
            # Adding a pod moves only the partitions it takes over.
            "partition.assignment.strategy": "cooperative-sticky",
        }
        # The Kafka client blocks, so it lives in one thread of its own.
        self._thread = ThreadPoolExecutor(1, thread_name_prefix=f"kafka-{name}")
        self._waiting: list[_Raw] = []
        self._done: dict[Partition, int] = {}
        self._saved: dict[Partition, int] = {}
        self._lost: set[Partition] = set()
        self._paused = False

    async def run(self, stop: asyncio.Event) -> None:
        await self._consume_until(stop)

    async def _effect(self, events: Sequence[_Event[M]]) -> int:
        """Returns how many of them were new."""
        raise NotImplementedError

    async def _in_thread[T](self, function: Callable[[], T]) -> T:
        return await asyncio.get_running_loop().run_in_executor(self._thread, function)

    async def _consume_until(self, stop: asyncio.Event) -> None:
        client = confluent_kafka.Consumer(self._settings, logger=CLIENT_LOG)
        client.subscribe(
            list(self._topics), on_assign=self._assigned, on_revoke=self._revoked,
            on_lost=self._taken,
        )  # fmt: skip
        self.started.set()
        try:
            while not stop.is_set():
                raw = await self._in_thread(lambda: self._read(client))
                if raw:
                    await self._work(client, raw, stop)
        finally:
            await self._in_thread(client.close)
            self._thread.shutdown()

    # --- In the Kafka thread ---

    def _read(self, client: confluent_kafka.Consumer) -> list[_Raw]:
        if self._paused:
            client.resume(client.assignment())
            self._paused = False
        for place in self._lost:
            self._done.pop(place, None)
            self._saved.pop(place, None)
        self._lost.clear()
        self._commit(client)  # if that failed before, nobody else would try again
        early, self._waiting = self._waiting, []
        return early or self._fetch(client, 500, 0.5)

    def _keep_alive(self, client: confluent_kafka.Consumer) -> None:
        """Kafka gives our partitions away if we stop asking for messages. During
        long work, keep asking, but with the partitions paused.
        """
        client.pause(client.assignment())
        self._paused = True
        self._commit(client)
        self._waiting += self._fetch(client, 100, 0)

    @staticmethod
    def _fetch(client: confluent_kafka.Consumer, count: int, wait: float) -> list[_Raw]:
        good = []
        for message in client.consume(count, wait):
            if error := message.error():
                if error.fatal():
                    raise KafkaException(error)
                log.warning("Kafka reported a problem", kafka_error=error.name())
            else:
                good.append(
                    _Raw(
                        message.topic() or "",
                        message.partition() or 0,
                        message.offset() or 0,
                        message.key(),
                        message.value() or b"",
                    )
                )
        return good

    def _assigned(self, client: confluent_kafka.Consumer, partitions: list[TopicPartition]) -> None:
        client.incremental_assign(partitions)
        if self._paused:
            client.pause(partitions)

    def _revoked(self, client: confluent_kafka.Consumer, partitions: list[TopicPartition]) -> None:
        """Another pod takes over, starting from the position saved here."""
        self._commit(client)
        self._taken(client, partitions)

    def _taken(self, _: confluent_kafka.Consumer, partitions: list[TopicPartition]) -> None:
        self._lost |= {(p.topic, p.partition) for p in partitions}

    def _commit(self, client: confluent_kafka.Consumer) -> None:
        new = {
            place: offset
            for place, offset in self._done.copy().items()
            if place not in self._lost and self._saved.get(place) != offset
        }
        if not new:
            return
        offsets = [TopicPartition(*place, offset) for place, offset in new.items()]
        try:
            client.commit(offsets=offsets, asynchronous=False)
        except KafkaException as error:
            # The events were handled. Reading them again is harmless.
            log.warning("Could not save the position", kafka_error=error.args[0].name())
        else:
            self._saved |= new

    # --- In the event loop ---

    async def _work(
        self,
        client: confluent_kafka.Consumer,
        raw: list[_Raw],
        stop: asyncio.Event,
    ) -> None:
        """One partition's events run in order. Different partitions run together."""
        by_partition: dict[Partition, list[_Raw]] = defaultdict(list)
        for message in raw:
            by_partition[message.topic, message.partition].append(message)

        async def keep_alive() -> None:
            while True:
                await asyncio.sleep(self._keep_alive_every)
                await self._in_thread(lambda: self._keep_alive(client))

        beating = asyncio.create_task(keep_alive())
        try:
            async with asyncio.TaskGroup() as tasks:
                for place, messages in by_partition.items():
                    tasks.create_task(self._partition(place, messages, stop))
        finally:
            beating.cancel()
            await asyncio.wait([beating])
            await self._in_thread(lambda: self._commit(client))

    async def _partition(self, place: Partition, messages: list[_Raw], stop: asyncio.Event) -> None:
        for start in range(0, len(messages), self._batch):
            if stop.is_set() or place in self._lost:
                return
            chunk = messages[start : start + self._batch]
            events = [event for raw in chunk if (event := await self._decode(raw, stop))]
            if events and not await self._until_settled(events, stop):
                return
            if stop.is_set() and len(events) < len(chunk):
                return  # a dead letter may not have been saved
            self._done[place] = chunk[-1].offset + 1

    async def _decode(self, raw: _Raw, stop: asyncio.Event) -> _Event[M] | None:
        message = self._topics[raw.topic]()
        try:
            message.ParseFromString(raw.value)
            event_id = uuid.UUID(message.metadata.event_id)  # type: ignore[attr-defined]
        except (DecodeError, ValueError) as error:
            await self._bury(raw, error, stop)
            return None
        if "payload" in message.DESCRIPTOR.oneofs_by_name and not message.WhichOneof("payload"):
            # A newer service announced a fact this version does not know.
            HANDLED.labels(self._name, raw.topic, "unknown").inc()
            return None
        return _Event(event_id, message, raw)

    async def _until_settled(self, events: Sequence[_Event[M]], stop: asyncio.Event) -> bool:
        """False only if told to stop first. Then the events will be read again."""
        backoff, attempt = Backoff(), 0
        while True:
            try:
                await self._apply(events)
                return True
            except Exception as error:
                if is_outage(error):
                    delay = backoff.next()
                    log.warning(
                        "Waiting to handle events", error, consumer=self._name, retry_in_s=delay
                    )
                elif len(events) > 1:
                    # One of them is bad. Alone, the others still succeed.
                    for event in events:
                        if not await self._until_settled([event], stop):
                            return False
                    return True
                else:
                    attempt += 1
                    if attempt >= self._attempts:
                        return await self._bury(events[0].raw, error, stop)
                    delay = backoff.next()
                    log.warning(
                        "An event failed",
                        error,
                        consumer=self._name,
                        event_id=str(events[0].id),
                        attempt=attempt,
                        retry_in_s=delay,
                    )
            if await pause(delay, stop):
                return False

    async def _apply(self, events: Sequence[_Event[M]]) -> None:
        one = len(events) == 1
        started = perf_counter()
        with tracing.span(
            f"handle {events[0].raw.topic}",
            kind=SpanKind.CONSUMER,
            parent=events[0].trace if one else None,
            links=[] if one else [event.trace for event in events],
            attributes={"messaging.consumer.group.name": self._name, "events": len(events)},
        ):
            new = await self._effect(events)
        DURATION.labels(self._name).observe(perf_counter() - started)
        topic = events[0].raw.topic
        HANDLED.labels(self._name, topic, "handled").inc(new)
        HANDLED.labels(self._name, topic, "repeat").inc(len(events) - new)

    async def _bury(self, raw: _Raw, error: Exception, stop: asyncio.Event) -> bool:
        topic = raw.topic
        letter = Record(
            f"{topic}.{self._name}.dlq",
            raw.key,
            raw.value,
            {
                "error": type(error).__qualname__.encode(),
                "partition": str(raw.partition).encode(),
                "offset": str(raw.offset).encode(),
            },
        )
        backoff = Backoff()
        while True:
            try:
                await self._dead_letters.publish([letter])
            except Exception as failure:
                if not is_outage(failure):
                    raise
                delay = backoff.next()
                log.error("Cannot save a dead letter yet", failure, topic=topic, retry_in_s=delay)
                if await pause(delay, stop):
                    return False
            else:
                break
        HANDLED.labels(self._name, topic, "dead").inc()
        log.error(
            "An event moved to the dead letters",
            error,
            consumer=self._name,
            topic=topic,
            partition=raw.partition,
            offset=raw.offset,
        )
        return True


class EventConsumer[M: Message](_Consumer[M]):
    """handle(conn, events) makes its changes through conn and nothing else, so
    that they are saved or undone together with the record that they happened.

    It may return something to do once they are saved, such as a live hint. A crash
    can skip that, so nothing may depend on it.
    """

    def __init__(
        self,
        name: str,
        topics: Mapping[str, type[M]],
        handle: Handler[M],
        *,
        database: Database,
        bootstrap: str,
        batch: int = 1,
        attempts: int = 5,
        keep_alive_every: float = 10.0,
    ) -> None:
        super().__init__(
            name,
            topics,
            bootstrap=bootstrap,
            batch=batch,
            attempts=attempts,
            keep_alive_every=keep_alive_every,
        )
        self._handle = handle
        self._database = database

    async def run(self, stop: asyncio.Event) -> None:
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(repeat_hourly(self._database, CLEAN, stop))
            tasks.create_task(self._consume_until(stop))

    async def _effect(self, events: Sequence[_Event[M]]) -> int:
        afterwards: AfterCommit | None = None
        async with self._database.transaction() as conn:
            found = await conn.execute(REMEMBER, (self._name, [e.id for e in events]))
            new = {row[0] for row in await found.fetchall()}
            fresh = {event.id: event for event in events if event.id in new}
            if fresh:
                afterwards = await self._handle(conn, [event.message for event in fresh.values()])
        if afterwards:
            await afterwards()
        return len(fresh)


class JobConsumer[M: Message](_Consumer[M]):
    """For a program without a database, so nothing remembers what was done. After a
    crash a job runs again, and running it twice must give the same result.
    """

    def __init__(
        self,
        name: str,
        topics: Mapping[str, type[M]],
        handle: Callable[[M], Awaitable[None]],
        *,
        bootstrap: str,
        group: str = "",
        attempts: int = 5,
        keep_alive_every: float = 10.0,
    ) -> None:
        super().__init__(
            name,
            topics,
            bootstrap=bootstrap,
            group=group,
            attempts=attempts,
            keep_alive_every=keep_alive_every,
        )
        self._handle = handle

    async def _effect(self, events: Sequence[_Event[M]]) -> int:
        for event in events:
            await self._handle(event.message)
        return len(events)
