import io
import json
import logging
from collections.abc import Sequence

import psycopg
import pytest
from frikkinwave.events.v1.moderation_pb2 import ModerationEvent
from frikkinwave_service import tracing
from frikkinwave_service.database import Connection, Database
from frikkinwave_service.kafka import Publisher
from frikkinwave_service.logs import JsonFormatter, Log
from frikkinwave_service.relay import OutboxRelay
from frikkinwave_service.rpc import REFUSE, call
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from tests import conftest
from tests.service.conftest import Kafka, until
from tests.service.test_events import announce, ban, consumer, running
from tests.service.test_rpc import REQUEST, Profile, serving

DM = "meet me at 5, my number is 98765"
TOKEN = "eyJhbGciOi.secret.token"  # noqa: S105 - made up


@pytest.fixture
def written() -> io.StringIO:
    text, root = io.StringIO(), logging.getLogger()
    handler = logging.StreamHandler(text)
    handler.setFormatter(JsonFormatter("test"))
    root.addHandler(handler)
    logging.getLogger("frikkinwave_service").setLevel(logging.INFO)
    return text


def test_private_text_never_reaches_the_logs(
    written: io.StringIO, db: conftest.Database, capsys: pytest.CaptureFixture[str]
) -> None:
    log = Log("frikkinwave_service.test")
    db.run("CREATE TABLE dms (body text UNIQUE)")
    db.run("INSERT INTO dms VALUES (%s)", DM)
    with pytest.raises(psycopg.Error, match="98765") as caught:  # Postgres quotes the row
        db.run("INSERT INTO dms VALUES (%s)", DM)
    log.error("Could not save", caught.value, event_id="e1", body=DM, token=TOKEN)
    try:
        try:
            raise ValueError(DM)
        except ValueError as inner:
            raise RuntimeError(TOKEN) from inner
    except RuntimeError as error:
        log.warning("Chained", error)
    other = logging.getLogger("some.package")
    other.warning("sending %s", DM)
    other.warning(f"sending {TOKEN}")
    try:
        raise ValueError(DM)
    except ValueError:
        other.exception("failed with %s", TOKEN)

    text = written.getvalue()
    lines = [json.loads(line) for line in text.splitlines()]
    assert len(lines) == 5
    assert DM not in text
    assert "98765" not in text
    assert "secret" not in text
    # What remains is still useful.
    assert lines[0]["event_id"] == "e1"
    assert lines[0]["left_out"] == ["body", "token"]
    assert lines[0]["error"]["constraint"] == "dms_body_key"
    assert lines[1]["error"]["cause"]["type"] == "builtins.ValueError"
    assert lines[2]["message"] == "sending %s"
    capsys.readouterr()


@pytest.mark.anyio
async def test_one_trace_crosses_grpc_postgres_and_kafka(
    db: conftest.Database, kafka: Kafka, spans: InMemorySpanExporter
) -> None:
    db.load("_shared.sql")
    topic = kafka.topic()
    seen: list[str] = []

    async def handle(_: Connection, events: Sequence[ModerationEvent]) -> None:
        seen.extend(event.user_ban_decided.user_id for event in events)

    async with Database(db.dsn) as database, serving(Profile()) as stub:
        with tracing.span("request"):
            await call(stub.BatchGetProfiles, REQUEST, deadline=1, on_failure=REFUSE)
            async with database.transaction() as conn:
                await announce(conn, topic, ban("p"), aggregate_id="p")
        relay = OutboxRelay(database, Publisher(kafka.bootstrap))
        async with running(relay, consumer(kafka, topic, database, handle)):
            await until(lambda: seen == ["p"])
    method = "/frikkinwave.profile.v1.ProfileService/BatchGetProfiles"
    finished = spans.get_finished_spans()
    assert sorted(span.name for span in finished) == sorted(
        [method, method, "request", f"handle {topic}"]
    )
    assert len({span.context.trace_id for span in finished if span.context}) == 1


def test_a_failed_span_keeps_the_error_type_only(spans: InMemorySpanExporter) -> None:
    with pytest.raises(ValueError, match="meet"), tracing.span("work"):
        raise ValueError(DM)
    (span,) = spans.get_finished_spans()
    assert span.attributes == {"error.type": "ValueError"}
    assert DM not in span.to_json()
