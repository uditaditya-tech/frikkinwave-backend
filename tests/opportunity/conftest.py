"""Opportunity on a real Postgres, with storage in memory."""

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from frikkinwave.common.v1.types_pb2 import MediaPurpose, ProfileType
from frikkinwave.events.v1.media_pb2 import MediaApproved, MediaEvent, MediaRejected
from frikkinwave.events.v1.opportunity_pb2 import OpportunityEvent
from frikkinwave.jobs.v1.media_deletions_pb2 import MediaDeletionJob
from frikkinwave.jobs.v1.media_uploads_pb2 import MediaUploadJob
from frikkinwave.profile.v1.profile_service_pb2_grpc import add_ProfileServiceServicer_to_server
from frikkinwave_service.database import Database
from frikkinwave_service.http import HttpServer
from frikkinwave_service.migrations import upgrade
from frikkinwave_service.rpc import GrpcServer, channel
from google.protobuf.message import Message
from opportunity_service import api
from opportunity_service.__main__ import MIGRATIONS
from opportunity_service.access import Access
from opportunity_service.reactions import react

from tests import conftest
from tests.api import Contract
from tests.fake_profile import Answer, FakeProfile
from tests.media.memory import MemoryStorage
from tests.service.conftest import anyio_backend, ask, free_port, kafka
from tests.service.test_tokens import CSRF, Auth, token, verifier

__all__ = ["anyio_backend", "kafka"]
CONTRACT = Contract("opportunity.yaml")
PDF = MediaPurpose.MEDIA_PURPOSE_APPLICATION_PDF


@pytest.fixture(scope="module", autouse=True)
def _tables(db: conftest.Database) -> None:
    upgrade(db.dsn, MIGRATIONS)


def in_days(days: float) -> str:
    return (datetime.now(UTC) + timedelta(days=days)).isoformat()


class Person:
    """Somebody signed in, acting as one profile."""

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

    async def announce(self, **more: object) -> Answer:
        is_band = self.world.profile.types.get(self.id) == ProfileType.PROFILE_TYPE_BAND
        body = {
            "client_request_id": str(uuid.uuid4()),
            "type": "audition" if is_band else "jam",
            "title": "Looking for a drummer",
            "closes_at": in_days(10),
            "share_to_feed": True,
        }
        return await self.ask("POST", "/v1/opportunities", body | more)

    async def post(self, **more: object) -> str:
        answer = await self.announce(**more)
        assert answer.status == 201, answer.body
        return str(answer.body["id"])

    async def apply(self, post: str, *attachments: object, message: str = "Hello") -> Answer:
        body = {"message": message, "attachments": list(attachments)}
        return await self.ask("POST", f"/v1/opportunities/{post}/applications", body)

    async def applied(self, post: str, *attachments: object) -> str:
        answer = await self.apply(post, *attachments)
        assert answer.status == 201, answer.body
        return str(answer.body["id"])

    async def decide(self, application: str, decision: str) -> Answer:
        return await self.ask("POST", f"/v1/applications/{application}/{decision}")

    async def status_of(self, application: str) -> str:
        return str((await self.get(f"/v1/applications/{application}"))["status"])

    async def start_pdf(self, name: str = "My songs.pdf") -> Answer:
        return await self.ask("POST", "/v1/pdf-uploads", {"file_name": name, "size_bytes": 900})

    async def pdf(self) -> dict[str, str]:
        """An approved one, ready to be attached."""
        upload = (await self.start_pdf()).body["upload_id"]
        assert (await self.ask("POST", f"/v1/pdf-uploads/{upload}/complete")).status == 202
        await self.world.react(approved(self.id, upload))
        return {"kind": "pdf", "upload_id": upload}

    async def invite(self, other: "Person", **more: object) -> Answer:
        body = {"invitee_profile_id": other.id, "message": "Jam on Sunday?"}
        return await self.ask("POST", "/v1/jam-invites", body | more)

    async def invited(self, other: "Person") -> str:
        answer = await self.invite(other)
        assert answer.status == 201, answer.body
        return str(answer.body["id"])

    async def answer(self, invite: str, choice: str) -> Answer:
        return await self.ask("POST", f"/v1/jam-invites/{invite}/{choice}")

    async def box(self, which: str) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = (await self.get(f"/v1/jam-invites?box={which}"))["items"]
        return items


def approved(owner: str, upload: str) -> MediaEvent:
    result = MediaApproved(file_id=upload, purpose=PDF, owner_id=owner, key=f"pdfs/{upload}.pdf")
    return MediaEvent(media_approved=result)


def rejected(owner: str, upload: str) -> MediaEvent:
    return MediaEvent(media_rejected=MediaRejected(file_id=upload, purpose=PDF, owner_id=owner))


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

    def musician(self) -> Person:
        return self.person("musician")

    def band(self) -> Person:
        return self.person("band")

    async def react(self, *events: Message) -> None:
        for event in events:
            async with self.database.transaction() as conn:
                await react(conn, [event])

    def _sent(self, topic: str, key: str) -> list[bytes]:
        rows = self.db.rows(
            "SELECT payload FROM outbox_events WHERE topic = %s AND key = %s ORDER BY position",
            topic,
            key,
        )
        return [row[0] for row in rows]

    def events(self, key: str) -> list[OpportunityEvent]:
        return [OpportunityEvent.FromString(one) for one in self._sent("opportunity.events", key)]

    def facts(self, key: str) -> list[str]:
        return [str(event.WhichOneof("payload")) for event in self.events(key)]

    def upload_jobs(self, upload: str) -> list[MediaUploadJob]:
        return [MediaUploadJob.FromString(one) for one in self._sent("media.uploads", upload)]

    def deleted_pdfs(self, owner: Person) -> list[str]:
        jobs = [MediaDeletionJob.FromString(o) for o in self._sent("media.deletions", owner.id)]
        return [key for job in jobs for key in job.pdf_keys]


@pytest.fixture
async def world(db: conftest.Database) -> AsyncIterator[World]:
    port, stop, profile = free_port(), asyncio.Event(), FakeProfile()
    fake = GrpcServer(lambda s: add_ProfileServiceServicer_to_server(profile, s), port=0)
    async with Database(db.dsn, connections=20) as database:
        tasks = [asyncio.create_task(fake.run(stop))]
        await fake.started.wait()
        async with channel(f"127.0.0.1:{fake.port}") as line:
            # Longer than in production, because all tests share one busy machine.
            access = Access(line, deadline=3)
            app = api.create(database, verifier(Auth()), access, MemoryStorage())
            rest = HttpServer(app, port=port, host="127.0.0.1")
            tasks.append(asyncio.create_task(rest.run(stop)))
            await rest.started.wait()
            yield World(port, db, database, profile)
            stop.set()
            await asyncio.gather(*tasks)
