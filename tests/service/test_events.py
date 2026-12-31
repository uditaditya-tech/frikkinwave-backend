"""Outbox, relay and consumer on a real Postgres and Kafka, with crashes."""

import asyncio
import uuid
from collections import defaultdict
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from typing import Any

import confluent_kafka
import pytest
import yaml
from confluent_kafka import KafkaError, KafkaException
from frikkinwave.events.v1.metadata_pb2 import EventMetadata
from frikkinwave.events.v1.moderation_pb2 import ModerationEvent, UserBanDecided
from frikkinwave_service.consumer import AfterCommit, EventConsumer, Handler
from frikkinwave_service.database import Connection, Database
from frikkinwave_service.kafka import Publisher, Record
from frikkinwave_service.outbox import announcer
from frikkinwave_service.relay import OutboxRelay

from tests import conftest
from tests.service.conftest import Kafka, door_to, until

pytestmark = pytest.mark.anyio
announce = announcer("social")


@pytest.fixture(scope="module", autouse=True)
def _tables(db: conftest.Database) -> None:
    db.load("_shared.sql")
    db.run("CREATE TABLE things (id text PRIMARY KEY, version bigint NOT NULL DEFAULT 0)")
    db.run("CREATE TABLE effects (n bigserial, topic text, person text, consumer text)")


def ban(person: object) -> ModerationEvent:
    return ModerationEvent(user_ban_decided=UserBanDecided(user_id=str(person)))


def ready_made(person: object) -> Record:
    event = ban(person)
    event.metadata.CopyFrom(EventMetadata(event_id=str(uuid.uuid4())))
    return Record("", str(person).encode(), event.SerializeToString())


async def put(kafka: Kafka, topic: str, records: Sequence[Record]) -> None:
    await Publisher(kafka.bootstrap).publish([Record(topic, r.key, r.value) for r in records])


@asynccontextmanager
async def running(*parts: EventConsumer[ModerationEvent] | OutboxRelay) -> AsyncIterator[None]:
    stop = asyncio.Event()
    async with asyncio.TaskGroup() as tasks:
        for part in parts:
            tasks.create_task(part.run(stop))
        try:
            yield
        finally:
            stop.set()


def people(db: conftest.Database, topic: str) -> list[str]:
    return [r[0] for r in db.rows("SELECT person FROM effects WHERE topic = %s ORDER BY n", topic)]


def saving(topic: str) -> Handler[ModerationEvent]:
    async def handle(conn: Connection, events: Sequence[ModerationEvent]) -> None:
        for event in events:
            await conn.execute(
                "INSERT INTO effects (topic, person) VALUES (%s, %s)",
                (topic, event.user_ban_decided.user_id),
            )

    return handle


def consumer(
    kafka: Kafka,
    topic: str,
    database: Database,
    handle: Handler[ModerationEvent] | None = None,
    *,
    batch: int = 1,
    keep_alive_every: float = 10,
) -> EventConsumer[ModerationEvent]:
    return EventConsumer(
        f"c-{topic}",
        {topic: ModerationEvent},
        handle or saving(topic),
        database=database,
        bootstrap=kafka.bootstrap,
        batch=batch,
        attempts=3,
        keep_alive_every=keep_alive_every,
    )


async def test_an_event_is_saved_only_with_its_change(db: conftest.Database) -> None:
    async with Database(db.dsn) as database:
        with pytest.raises(ZeroDivisionError):  # noqa: PT012 - the rollback is the test
            async with database.transaction() as conn:
                await announce(conn, "undone", ban("a"), aggregate_id="a")
                raise ZeroDivisionError
        async with database.transaction() as conn:
            await announce(conn, "kept", ban("a"), aggregate_id="a", aggregate_version=7)
        async with database._primary.connection() as conn:
            with pytest.raises(RuntimeError, match="inside"):
                await announce(conn, "kept", ban("a"), aggregate_id="a")
        async with database.transaction() as conn:
            with pytest.raises(ValueError, match="no payload"):
                await announce(conn, "kept", ModerationEvent(), aggregate_id="a")
            with pytest.raises(ValueError, match="too large"):
                await announce(conn, "kept", ban("x" * 1_000_000), aggregate_id="a")
    rows = db.rows("SELECT id, topic, key, type, payload FROM outbox_events")
    assert [row[1:4] for row in rows] == [("kept", "a", "user_ban_decided")]
    metadata = ModerationEvent.FromString(rows[0][4]).metadata
    assert (metadata.event_id, metadata.producer) == (str(rows[0][0]), "social")
    assert metadata.aggregate_version == 7
    db.run("TRUNCATE outbox_events")


async def test_what_follows_an_event_happens_once_it_is_saved(
    db: conftest.Database, kafka: Kafka
) -> None:
    """Such as a live hint: whoever gets it must find what it announces."""
    topic = kafka.create("afterwards")
    found: list[object] = []

    async def handle(conn: Connection, _: Sequence[ModerationEvent]) -> AfterCommit:
        await conn.execute("INSERT INTO effects (topic, person) VALUES (%s, 'a')", (topic,))

        async def look() -> None:
            found.append(people(db, topic))

        return look

    async with Database(db.dsn) as database, running(consumer(kafka, topic, database, handle)):
        await put(kafka, topic, [ready_made("a")])
        await until(lambda: found == [["a"]])


async def test_a_crash_after_publishing_repeats_the_event_but_not_its_effect(
    db: conftest.Database, kafka: Kafka
) -> None:
    topic = kafka.topic()

    class Crashing(Publisher):
        async def publish(self, records: Sequence[Record]) -> None:
            await super().publish(records)
            raise SystemError("killed before the rows were marked")

    async with Database(db.dsn) as database:
        async with database.transaction() as conn:
            for number in range(3):
                await announce(conn, topic, ban(number), aggregate_id="same")
        with pytest.raises(SystemError):
            await OutboxRelay(database, Crashing(kafka.bootstrap)).move_batch()
        assert db.value("SELECT count(*) FROM outbox_events WHERE published_at IS NULL") == 3

        async with running(
            OutboxRelay(database, Publisher(kafka.bootstrap)), consumer(kafka, topic, database)
        ):
            await until(lambda: len(kafka.read(topic)) == 6)
            await until(lambda: kafka.unread(topic, f"c-{topic}") == 0)
    assert people(db, topic) == ["0", "1", "2"]
    assert db.value("SELECT count(*) FROM outbox_events WHERE published_at IS NULL") == 0


async def test_two_relays_keep_each_things_events_in_order(
    db: conftest.Database, kafka: Kafka
) -> None:
    topic = kafka.topic(partitions=3)
    things = [uuid.uuid4().hex for _ in range(5)]
    for thing in things:
        db.run("INSERT INTO things VALUES (%s)", thing)

    async with Database(db.dsn) as database, Database(db.dsn) as other:

        async def write(offset: int) -> None:
            for number in range(60):
                thing = things[(number + offset) % 5]
                async with database.transaction() as conn:
                    row = await (
                        await conn.execute(
                            "UPDATE things SET version = version + 1 WHERE id = %s"
                            " RETURNING version",
                            (thing,),
                        )
                    ).fetchone()
                    assert row
                    await announce(conn, topic, ban(row[0]), aggregate_id=thing)

        async with running(
            OutboxRelay(database, Publisher(kafka.bootstrap), batch=7, every=0.001),
            OutboxRelay(other, Publisher(kafka.bootstrap), batch=7, every=0.001),
        ):
            await asyncio.gather(*(write(n) for n in range(4)))
            await until(
                lambda: (
                    not db.value("SELECT count(*) FROM outbox_events WHERE published_at IS NULL")
                )
            )
    seen: dict[bytes | None, list[int]] = defaultdict(list)
    for message in kafka.read(topic):
        event = ModerationEvent.FromString(message.value() or b"")
        seen[message.key()].append(int(event.user_ban_decided.user_id))
    assert len(seen) == 5
    assert all(versions == list(range(1, 49)) for versions in seen.values())


async def test_relay_waits_while_kafka_is_down(db: conftest.Database, kafka: Kafka) -> None:
    topic = kafka.topic()
    async with Database(db.dsn) as database:
        async with database.transaction() as conn:
            await announce(conn, topic, ban("a"), aggregate_id="a")
        dead = OutboxRelay(database, Publisher("127.0.0.1:1", give_up_after=1))
        async with running(dead):
            await asyncio.sleep(3)
        assert db.value("SELECT count(*) FROM outbox_events WHERE published_at IS NULL") == 1
        assert await OutboxRelay(database, Publisher(kafka.bootstrap)).move_batch() == 1
    assert len(kafka.read(topic)) == 1


@pytest.mark.parametrize("batch", [1, 10])
async def test_a_database_outage_loses_and_buries_nothing(
    db: conftest.Database, kafka: Kafka, batch: int
) -> None:
    topic = kafka.topic(partitions=2)
    probe = f"c-{topic}"
    dead = kafka.create(f"{topic}.{probe}.dlq")
    async with door_to(db.dsn) as (door, dsn), Database(dsn, wait=0.5) as database:  # noqa: SIM117
        async with running(consumer(kafka, topic, database, batch=batch)):
            await put(kafka, topic, [ready_made(n) for n in range(30)])
            await until(lambda: len(people(db, topic)) >= 5)
            door.shut()
            await put(kafka, topic, [ready_made(n) for n in range(30, 60)])
            await asyncio.sleep(2)  # longer than all attempts for a bad event
            assert len(people(db, topic)) < 60
            door.open()
            await until(lambda: len(people(db, topic)) >= 60)
            await until(lambda: kafka.unread(topic, probe) == 0)
    assert sorted(map(int, people(db, topic))) == list(range(60))
    assert kafka.read(dead) == []


@pytest.mark.parametrize("batch", [1, 10])
async def test_a_bad_event_is_buried_and_the_others_continue(
    db: conftest.Database, kafka: Kafka, batch: int
) -> None:
    topic = kafka.topic()
    dead = kafka.create(f"{topic}.c-{topic}.dlq")
    save = saving(topic)

    async def handle(conn: Connection, events: Sequence[ModerationEvent]) -> None:
        await save(conn, events)
        if any(event.user_ban_decided.user_id == "bad" for event in events):
            raise LookupError("private words from a user")

    newer = ready_made("newer")
    unknown = EventMetadata(event_id=str(uuid.uuid4())).SerializeToString()
    unknown = b"\x0a" + bytes([len(unknown)]) + unknown + b"\x9a\x06\x00"  # field 99
    async with Database(db.dsn) as database:  # noqa: SIM117
        async with running(consumer(kafka, topic, database, handle, batch=batch)):
            await put(
                kafka,
                topic,
                [
                    ready_made("first"),
                    ready_made("bad"),
                    Record("", b"k", b"\xff not protobuf"),
                    Record("", b"k", unknown),
                    newer,
                    newer,
                ],
            )
            await until(lambda: kafka.unread(topic, f"c-{topic}") == 0)
    assert people(db, topic) == ["first", "newer"]
    letters = kafka.read(dead)
    assert [dict(m.headers() or [])["error"] for m in letters] in (
        [b"LookupError", b"DecodeError"],
        [b"DecodeError", b"LookupError"],
    )
    assert all(b"private" not in str(m.headers()).encode() for m in letters)


async def test_stopping_finishes_the_current_event_and_leaves_the_rest(
    db: conftest.Database, kafka: Kafka
) -> None:
    topic = kafka.topic()
    save, working, stop = saving(topic), asyncio.Event(), asyncio.Event()

    async def slow(conn: Connection, events: Sequence[ModerationEvent]) -> None:
        working.set()
        await asyncio.sleep(0.5)
        await save(conn, events)

    async with Database(db.dsn) as database:
        await put(kafka, topic, [ready_made(n) for n in range(5)])
        task = asyncio.create_task(consumer(kafka, topic, database, slow).run(stop))
        await working.wait()
        stop.set()
        await task
        assert people(db, topic) == ["0"]
        assert kafka.unread(topic, f"c-{topic}") == 4
        async with running(consumer(kafka, topic, database)):
            await until(lambda: len(people(db, topic)) == 5)
    assert people(db, topic) == ["0", "1", "2", "3", "4"]


async def test_adding_a_second_consumer_keeps_effects_single(
    db: conftest.Database, kafka: Kafka
) -> None:
    topic = kafka.topic(partitions=4)
    save = saving(topic)
    handled = {"one": 0, "two": 0}

    def by(name: str) -> Handler[ModerationEvent]:
        async def handle(conn: Connection, events: Sequence[ModerationEvent]) -> None:
            await asyncio.sleep(0.01)
            await save(conn, events)
            handled[name] += len(events)

        return handle

    async with Database(db.dsn) as database:
        await put(kafka, topic, [ready_made(n) for n in range(400)])
        async with running(consumer(kafka, topic, database, by("one"), keep_alive_every=0.1)):
            await until(lambda: len(people(db, topic)) > 20)
            async with running(consumer(kafka, topic, database, by("two"), keep_alive_every=0.1)):
                sent = 400
                async with asyncio.timeout(30):
                    while handled["two"] < 20:
                        await put(kafka, topic, [ready_made(sent + n) for n in range(20)])
                        sent += 20
                        await asyncio.sleep(0.1)
                await until(lambda: len(people(db, topic)) >= sent)
    assert sorted(map(int, people(db, topic))) == list(range(sent))


async def test_long_work_does_not_cost_the_consumer_its_partitions(
    db: conftest.Database, kafka: Kafka
) -> None:
    topic = kafka.topic()
    save, calls = saving(topic), 0

    async def slow(conn: Connection, events: Sequence[ModerationEvent]) -> None:
        nonlocal calls
        calls += 1
        await asyncio.sleep(9)
        await save(conn, events)

    async with Database(db.dsn) as database:
        worker = consumer(kafka, topic, database, slow, keep_alive_every=1)
        # Kafka now takes partitions away after 6 silent seconds instead of 300.
        worker._settings |= {"session.timeout.ms": 6000, "max.poll.interval.ms": 6000}
        async with running(worker):
            await put(kafka, topic, [ready_made("a")])
            await until(lambda: len(people(db, topic)) == 1)
            await until(lambda: kafka.unread(topic, f"c-{topic}") == 0)
    assert calls == 1


def test_handled_events_are_remembered_longer_than_kafka_keeps_them() -> None:
    topics = yaml.safe_load((conftest.CONTRACTS / "kafka/topics.yaml").read_text())["topics"]
    assert max(topic["retention_hours"] for topic in topics.values()) < 14 * 24


async def test_a_position_that_could_not_be_saved_is_saved_later(
    db: conftest.Database, kafka: Kafka, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Even if no event follows. Otherwise it looks forever as if some were waiting."""
    refused: list[object] = []

    class Moody(confluent_kafka.Consumer):
        def commit(self, *args: Any, **more: Any) -> Any:
            if len(refused) < 2:
                refused.append(more)
                raise KafkaException(KafkaError(KafkaError.REBALANCE_IN_PROGRESS))
            return super().commit(*args, **more)

    monkeypatch.setattr(confluent_kafka, "Consumer", Moody)
    topic = kafka.topic()
    await put(kafka, topic, [ready_made(name) for name in "abc"])
    async with Database(db.dsn) as database, running(consumer(kafka, topic, database)):
        await until(lambda: kafka.unread(topic, f"c-{topic}") == 0, within=20)
    assert len(refused) == 2
    assert people(db, topic) == ["a", "b", "c"]


def test_a_lost_partition_is_never_saved_again() -> None:
    """Its new owner is further by now. An old position would send it back."""
    saved: list[list[Any]] = []

    class Client:
        def commit(self, *, offsets: list[Any], asynchronous: bool) -> None:
            assert not asynchronous
            saved.append([(place.partition, place.offset) for place in offsets])

        def consume(self, _count: int, _wait: float) -> list[Any]:
            return []

    one: Any = EventConsumer("c", {}, saving(""), database=Database(""), bootstrap="nowhere")
    client = Client()
    one._done = {("t", 0): 5, ("t", 1): 7}
    one._taken(client, [confluent_kafka.TopicPartition("t", 0)])
    for _ in range(3):
        one._read(client)
    assert saved == [[(1, 7)]]
