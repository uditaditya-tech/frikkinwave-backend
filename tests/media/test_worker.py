"""The jobs, with crashes and outages, through a real Kafka."""

import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread

import pytest
from frikkinwave.common.v1.types_pb2 import MediaPurpose
from frikkinwave.events.v1.media_pb2 import MediaEvent
from frikkinwave.events.v1.metadata_pb2 import EventMetadata
from frikkinwave.jobs.v1.media_deletions_pb2 import MediaDeletionJob
from frikkinwave.jobs.v1.media_uploads_pb2 import MediaUploadJob
from frikkinwave_service.consumer import JobConsumer
from frikkinwave_service.errors import Unavailable
from frikkinwave_service.kafka import Publisher, Record
from media_worker.content import GoogleVision, StandIn
from media_worker.work import Worker

from tests.media.conftest import picture
from tests.media.memory import MemoryStorage
from tests.service.conftest import Kafka, until

pytestmark = pytest.mark.anyio
POST = MediaPurpose.MEDIA_PURPOSE_POST_IMAGE
PDF = MediaPurpose.MEDIA_PURPOSE_APPLICATION_PDF


def job(purpose: "MediaPurpose.ValueType" = POST) -> MediaUploadJob:
    file_id = str(uuid.uuid4())
    return MediaUploadJob(
        metadata=EventMetadata(event_id=str(uuid.uuid4())),
        file_id=file_id,
        purpose=purpose,
        owner_id=str(uuid.uuid4()),
        source_key=f"uploads/{file_id}",
        declared_content_type="image/jpeg",
    )


class Check(StandIn):
    def __init__(self) -> None:
        self.answer: bool | None = True
        self.asked = 0

    async def allows(self, jpeg: bytes) -> bool:
        assert jpeg.startswith(b"\xff\xd8")
        self.asked += 1
        if self.answer is None:
            raise Unavailable
        return self.answer


class Setup:
    def __init__(self) -> None:
        self.storage = MemoryStorage()
        self.check = Check()
        self.told: list[MediaEvent] = []
        self.worker = Worker(self.storage, self.check, self.tell)

    async def tell(self, key: str, event: MediaEvent) -> None:
        result = getattr(event, str(event.WhichOneof("payload")))
        assert key == result.file_id
        self.told.append(event)


@pytest.fixture
def setup() -> Setup:
    return Setup()


async def test_a_good_photo_is_published_and_the_original_deleted(setup: Setup) -> None:
    work = job()
    setup.storage.private[work.source_key] = picture()
    await setup.worker.upload(work)
    approved = setup.told[0].media_approved
    assert (approved.key, approved.owner_id) == (f"posts/{work.file_id}", work.owner_id)
    assert (list(approved.widths), approved.width, approved.height) == ([320, 640, 1000], 1000, 500)
    assert sorted(setup.storage.public) == sorted(
        f"{approved.key}/{w}.webp" for w in approved.widths
    )
    assert setup.storage.private == {}

    # The original is gone, so a repeat says "missing". Readers ignore it, because
    # it has the same ID as the first answer.
    await setup.worker.upload(work)
    first, second = setup.told
    assert first.metadata.event_id == second.metadata.event_id
    assert setup.storage.public


async def test_an_unfit_photo_is_never_public(setup: Setup) -> None:
    work = job()
    setup.check.answer = False
    setup.storage.private[work.source_key] = picture()
    await setup.worker.upload(work)
    assert setup.told[0].media_rejected.reason == 2
    assert setup.storage.public == setup.storage.private == {}


async def test_missing_and_broken_files_are_refused(setup: Setup) -> None:
    missing, broken = job(), job()
    setup.storage.private[broken.source_key] = b"nonsense"
    for work in (missing, broken):
        await setup.worker.upload(work)
    assert [event.media_rejected.reason for event in setup.told] == [1, 1]
    assert setup.check.asked == 0


async def test_a_pdf_stays_private(setup: Setup) -> None:
    good, bad = job(PDF), job(PDF)
    # As large as the contract promises, which is more than an image may have.
    body = b"%PDF-1.7 " + b"0" * (20 * 1024 * 1024 - 15) + b"\n%%EOF"
    assert len(body) == 20 * 1024 * 1024
    setup.storage.private[good.source_key] = body
    setup.storage.private[bad.source_key] = picture()
    for work in (good, bad):
        await setup.worker.upload(work)
    assert setup.told[0].media_approved.key == f"pdfs/{good.file_id}.pdf"
    assert setup.told[1].media_rejected.reason == 1
    assert list(setup.storage.private) == [f"pdfs/{good.file_id}.pdf"]
    assert setup.storage.public == {}
    await setup.worker.deletion(MediaDeletionJob(pdf_keys=list(setup.storage.private)))
    assert setup.storage.private == {}


@asynccontextmanager
async def consuming[M: (MediaUploadJob, MediaDeletionJob)](
    kafka: Kafka, topic: str, kind: type[M], handle: Callable[[M], Awaitable[None]]
) -> AsyncIterator[None]:
    stop = asyncio.Event()
    consumer = JobConsumer(
        f"w-{topic}", {topic: kind}, handle, bootstrap=kafka.bootstrap, attempts=2
    )
    task = asyncio.create_task(consumer.run(stop))
    try:
        yield
    finally:
        stop.set()
        await task


async def test_images_wait_while_the_content_check_or_storage_is_down(
    setup: Setup, kafka: Kafka
) -> None:
    topic, work = kafka.topic(), job()
    setup.storage.private[work.source_key] = picture()
    setup.check.answer = None
    record = Record(topic, b"k", work.SerializeToString())
    await Publisher(kafka.bootstrap).publish([record])
    async with consuming(kafka, topic, MediaUploadJob, setup.worker.upload):
        await until(lambda: setup.check.asked >= 4)  # more often than a bad job may fail
        assert setup.storage.public == {}
        assert setup.told == []
        setup.storage.is_down = True
        setup.check.answer = True
        await asyncio.sleep(0.5)
        assert setup.told == []
        setup.storage.is_down = False
        await until(lambda: len(setup.told) == 1)
    assert setup.told[0].HasField("media_approved")


async def test_a_crash_before_the_answer_repeats_the_job(setup: Setup, kafka: Kafka) -> None:
    topic, work = kafka.topic(), job()
    setup.storage.private[work.source_key] = picture()
    await Publisher(kafka.bootstrap).publish([Record(topic, b"k", work.SerializeToString())])
    reached = asyncio.Event()

    async def crash(key: str, event: MediaEvent) -> None:  # noqa: ARG001
        reached.set()
        await asyncio.sleep(3600)

    stop = asyncio.Event()
    doomed = Worker(setup.storage, setup.check, crash)
    consumer = JobConsumer(
        f"w-{topic}", {topic: MediaUploadJob}, doomed.upload, bootstrap=kafka.bootstrap
    )
    task = asyncio.create_task(consumer.run(stop))
    await reached.wait()
    task.cancel()
    await asyncio.wait([task])
    assert setup.told == []
    async with consuming(kafka, topic, MediaUploadJob, setup.worker.upload):
        await until(lambda: len(setup.told) == 1)
    assert setup.told[0].HasField("media_approved")
    assert len(setup.storage.public) == 3


async def test_deleting_removes_every_size_and_only_that_image(setup: Setup, kafka: Kafka) -> None:
    topic = kafka.topic()
    setup.storage.public = {f"posts/{n}/{w}.webp": b"" for n in ("a", "ab") for w in (320, 999)}
    order = MediaDeletionJob(
        metadata=EventMetadata(event_id=str(uuid.uuid4())), image_keys=["posts/a", "posts/gone"]
    )
    await Publisher(kafka.bootstrap).publish([Record(topic, b"k", order.SerializeToString())] * 2)
    async with consuming(kafka, topic, MediaDeletionJob, setup.worker.deletion):
        await until(lambda: kafka.unread(topic, f"w-{topic}") == 0)
    assert sorted(setup.storage.public) == ["posts/ab/320.webp", "posts/ab/999.webp"]


class Vision:
    """Answers in Google's words."""

    def __init__(self) -> None:
        self.status = 200
        self.body: object = {}
        self.requests: list[tuple[dict[str, str], dict[str, object]]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                sent = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.requests.append((dict(self.headers), sent))
                self.send_response(outer.status)
                self.end_headers()
                self.wfile.write(json.dumps(outer.body).encode())

            def log_message(self, *_: object) -> None:
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        Thread(target=self.server.serve_forever, daemon=True).start()
        address = f"http://127.0.0.1:{self.server.server_port}/v1/images:annotate"
        self.check = GoogleVision("a-key", address=address)

    def finds(self, **kinds: str) -> None:
        found = {"adult": "UNLIKELY", "violence": "UNLIKELY", "racy": "VERY_LIKELY"} | kinds
        self.body = {"responses": [{"safeSearchAnnotation": found}]}


@pytest.mark.parametrize(
    ("found", "allowed"),
    [
        ({}, True),  # stage clothes: racy alone is fine
        ({"adult": "POSSIBLE"}, True),
        ({"adult": "LIKELY"}, False),
        ({"violence": "LIKELY"}, True),
        ({"violence": "VERY_LIKELY"}, False),
        ({"adult": "UNKNOWN"}, False),
    ],
)
async def test_what_google_finds_decides(found: dict[str, str], allowed: bool) -> None:
    vision = Vision()
    vision.finds(**found)
    assert await vision.check.allows(b"jpeg") is allowed
    headers, sent = vision.requests[0]
    assert headers["X-Goog-Api-Key"] == "a-key"
    assert "SAFE_SEARCH_DETECTION" in str(sent)
    vision.server.shutdown()


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (500, {}),
        (429, {}),
        (403, {"error": {}}),
        (200, {"responses": [{"error": {"code": 14}}]}),
        (200, {}),
    ],
)
async def test_no_clear_answer_means_wait(status: int, body: object) -> None:
    vision = Vision()
    vision.status, vision.body = status, body
    with pytest.raises(Unavailable):
        await vision.check.allows(b"jpeg")
    vision.server.shutdown()
    with pytest.raises(Unavailable):
        await GoogleVision("k", address="http://127.0.0.1:1").allows(b"jpeg")
