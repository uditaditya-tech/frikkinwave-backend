"""Social on a real Postgres. A small stand-in answers in Profile's place, so that a
test can decide who is allowed, who is blocked, and when Profile is down.
"""

import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Sequence
from typing import Any
from uuid import UUID

import grpc
import pytest
from frikkinwave.common.v1.types_pb2 import MediaPurpose, ProfileStatus, ProfileType
from frikkinwave.events.v1.concert_pb2 import ConcertCreated, ConcertEvent, ConcertSnapshot
from frikkinwave.events.v1.likes_pb2 import LikeEvent
from frikkinwave.events.v1.media_pb2 import MediaApproved, MediaEvent, MediaRejected
from frikkinwave.events.v1.metadata_pb2 import EventMetadata
from frikkinwave.events.v1.moderation_pb2 import ModerationEvent
from frikkinwave.events.v1.profile_pb2 import ProfileBlocked, ProfileEvent, ProfileStatusChanged
from frikkinwave.events.v1.social_pb2 import SocialEvent
from frikkinwave.jobs.v1.media_deletions_pb2 import MediaDeletionJob
from frikkinwave.profile.v1.profile_service_pb2 import (
    BatchCheckBlocksRequest,
    BatchCheckBlocksResponse,
    BatchCheckPermissionsRequest,
    BatchCheckPermissionsResponse,
    BatchGetProfilesRequest,
    BatchGetProfilesResponse,
    BatchListControllersRequest,
    BatchListControllersResponse,
    BlockResult,
    PermissionResult,
    ProfileControllers,
    ProfileSummary,
)
from frikkinwave.profile.v1.profile_service_pb2_grpc import (
    ProfileServiceServicer,
    add_ProfileServiceServicer_to_server,
)
from frikkinwave.social.v1.social_service_pb2_grpc import add_SocialServiceServicer_to_server
from frikkinwave_service.database import Database
from frikkinwave_service.http import HttpServer
from frikkinwave_service.migrations import upgrade
from frikkinwave_service.rpc import GrpcServer, channel
from google.protobuf.message import Message
from social_service import api, counting
from social_service.__main__ import MIGRATIONS
from social_service.access import Access
from social_service.grpc_api import SocialService
from social_service.reactions import react

from tests import conftest
from tests.api import Contract
from tests.media.memory import MemoryStorage
from tests.service.conftest import anyio_backend, ask, free_port, kafka
from tests.service.test_tokens import CSRF, Auth, token, verifier

__all__ = ["anyio_backend", "kafka"]
CONTRACT = Contract("social.yaml")
MODERATION = Contract("moderation.yaml")
MODERATORS = (uuid.uuid4(), uuid.uuid4())
IMAGE = {"content_type": "image/jpeg", "size_bytes": 5000}


@pytest.fixture(scope="module", autouse=True)
def _tables(db: conftest.Database) -> None:
    upgrade(db.dsn, MIGRATIONS)


class FakeProfile(ProfileServiceServicer):
    async def BatchGetProfiles(  # noqa: N802
        self, request: BatchGetProfilesRequest, context: Any
    ) -> BatchGetProfilesResponse:
        if self.is_down:
            await context.abort(grpc.StatusCode.UNAVAILABLE, "")
        return BatchGetProfilesResponse(
            profiles=[
                ProfileSummary(
                    id=wanted, handle="rude", display_name="Rude", avatar_key="avatars/a"
                )
                for wanted in request.profile_ids
                if wanted in self.owners
            ]
        )

    async def BatchListControllers(  # noqa: N802
        self, request: BatchListControllersRequest, context: Any
    ) -> BatchListControllersResponse:
        if self.is_down:
            await context.abort(grpc.StatusCode.UNAVAILABLE, "")
        return BatchListControllersResponse(
            results=[
                ProfileControllers(
                    profile_id=wanted,
                    user_ids=[self.owners[wanted]] if wanted in self.owners else [],
                )
                for wanted in request.profile_ids
            ]
        )

    def __init__(self) -> None:
        self.owners: dict[str, str] = {}
        self.blocked: set[frozenset[str]] = set()
        self.is_down = False
        self.stale_allowed = False

    async def BatchCheckPermissions(  # noqa: N802
        self, request: BatchCheckPermissionsRequest, context: Any
    ) -> BatchCheckPermissionsResponse:
        if self.is_down:
            await context.abort(grpc.StatusCode.UNAVAILABLE, "")
        self.stale_allowed = request.allow_stale
        musician, unknown = ProfileType.PROFILE_TYPE_MUSICIAN, ProfileType.PROFILE_TYPE_UNSPECIFIED
        return BatchCheckPermissionsResponse(
            results=[
                PermissionResult(
                    allowed=self.owners.get(check.profile_id) == check.user_id,
                    profile_type=musician if check.profile_id in self.owners else unknown,
                )
                for check in request.checks
            ]
        )

    async def BatchCheckBlocks(  # noqa: N802
        self, request: BatchCheckBlocksRequest, context: Any
    ) -> BatchCheckBlocksResponse:
        if self.is_down:
            await context.abort(grpc.StatusCode.UNAVAILABLE, "")
        return BatchCheckBlocksResponse(
            results=[
                BlockResult(
                    blocked=frozenset({p.first_profile_id, p.second_profile_id}) in self.blocked
                )
                for p in request.pairs
            ]
        )


class Answer:
    def __init__(self, status: int, text: str) -> None:
        self.status = status
        self.body: Any = json.loads(text) if text else None


class Person:
    """Somebody signed in, with one profile."""

    def __init__(self, world: "World", user: UUID | None, profile: str) -> None:
        self.world = world
        self.user = user
        self.id = profile

    async def ask(
        self, method: str, path: str, body: object = None, *, acting: str | None = None
    ) -> Answer:
        headers = {"Content-Type": "application/json", "X-CSRF-Token": CSRF}
        if self.user:
            headers["Cookie"] = f"access_token={token(sub=str(self.user))}"
            headers["X-Acting-Profile-Id"] = acting or self.id
        content = None if body is None else json.dumps(body)
        reply = await ask(self.world.port, path, method=method, headers=headers, body=content)
        contract = MODERATION if path.startswith(("/v1/reports", "/v1/moder")) else CONTRACT
        contract.check(method, path, reply.status, reply.text)
        return Answer(reply.status, reply.text)

    async def get(self, path: str) -> Any:
        answer = await self.ask("GET", path)
        assert answer.status == 200, answer.body
        return answer.body

    async def start_post(self, images: int = 1, caption: str = "") -> tuple[str, list[str]]:
        body = {"caption": caption, "images": [IMAGE] * images}
        answer = await self.ask("POST", "/v1/posts", body)
        assert answer.status == 201, answer.body
        return answer.body["post"]["id"], [item["upload_id"] for item in answer.body["uploads"]]

    async def post(self, images: int = 1, caption: str = "") -> str:
        """A published one."""
        post, files = await self.start_post(images, caption)
        assert (await self.ask("POST", f"/v1/posts/{post}/complete")).status == 202
        await self.world.react(*(approved(post, file) for file in files))
        return post

    async def comment(self, target: str, body: str = "Nice", kind: str = "post") -> Answer:
        sent = {
            "client_comment_id": str(uuid.uuid4()),
            "target_type": kind,
            "target_id": target,
            "body": body,
        }
        return await self.ask("POST", "/v1/comments", sent)


def approved(post: str, file: str) -> MediaEvent:
    result = MediaApproved(
        file_id=file,
        purpose=MediaPurpose.MEDIA_PURPOSE_POST_IMAGE,
        owner_id=post,
        key=f"posts/{file}",
        widths=[320, 640],
        width=640,
        height=480,
    )
    return MediaEvent(media_approved=result)


def rejected(post: str, file: str, reason: int) -> MediaEvent:
    result = MediaRejected(
        file_id=file,
        purpose=MediaPurpose.MEDIA_PURPOSE_POST_IMAGE,
        owner_id=post,
        reason=reason,  # type: ignore[arg-type]
    )
    return MediaEvent(media_rejected=result)


def status_changed(profile: str, status: str, version: int) -> ProfileEvent:
    number = ProfileStatus.Value(f"PROFILE_STATUS_{status.upper()}")
    return ProfileEvent(
        metadata=EventMetadata(aggregate_version=version),
        profile_status_changed=ProfileStatusChanged(profile_id=profile, status=number),
    )


def blocked(blocker: str, other: str) -> ProfileEvent:
    fact = ProfileBlocked(blocker_profile_id=blocker, blocked_profile_id=other)
    return ProfileEvent(profile_blocked=fact)


class World:
    def __init__(
        self,
        port: int,
        grpc_port: int,
        db: conftest.Database,
        database: Database,
        profile: FakeProfile,
    ) -> None:
        self.port = port
        self.grpc_port = grpc_port
        self.db = db
        self.database = database
        self.profile = profile

    @property
    def visitor(self) -> Person:
        return Person(self, None, "")

    def person(self) -> Person:
        user, profile = uuid.uuid4(), str(uuid.uuid4())
        self.profile.owners[profile] = str(user)
        return Person(self, user, profile)

    def moderator(self, number: int = 0) -> Person:
        return Person(self, MODERATORS[number], str(uuid.uuid4()))

    async def concert(self) -> str:
        concert = str(uuid.uuid4())
        fact = ConcertCreated(concert=ConcertSnapshot(id=concert))
        await self.react(ConcertEvent(concert_created=fact))
        return concert

    async def react(self, *events: Message) -> None:
        for event in events:
            async with self.database.transaction() as conn:
                await react(conn, [event])

    def _sent(self, topic: str, key: str) -> list[bytes]:
        rows = self.db.rows(
            """SELECT payload FROM outbox_events WHERE topic = %s AND split_part(key, '#', 1) = %s
               ORDER BY position""",
            topic,
            key,
        )
        return [row[0] for row in rows]

    def decided(self, subject: object) -> list[str]:
        """What Auth and Profile are told about this person or profile."""
        sent = self._sent("moderation.events", str(subject))
        return [str(ModerationEvent.FromString(one).WhichOneof("payload")) for one in sent]

    def events(self, key: str) -> list[SocialEvent]:
        return [SocialEvent.FromString(sent) for sent in self._sent("social.events", key)]

    def facts(self, key: str) -> list[str]:
        return [str(event.WhichOneof("payload")) for event in self.events(key)]

    def deleted_images(self, post: str) -> list[str]:
        jobs = [MediaDeletionJob.FromString(sent) for sent in self._sent("media.deletions", post)]
        return [key for job in jobs for key in job.image_keys]

    async def count(self, target: str) -> None:
        """What counter-worker does with everything announced about this target."""
        likes = [LikeEvent.FromString(sent) for sent in self._sent("social.likes", target)]
        async with self.database.transaction() as conn:
            await counting.count(conn, [*likes, *self.events(target)])

    async def seen(self, viewer: Person, kind: str, target: str) -> dict[str, Any]:
        found = await viewer.get(f"/v1/engagement?target={kind}:{target}")
        (item,) = found["items"]
        assert item.pop("target") == f"{kind}:{target}"
        shown: dict[str, Any] = item
        return shown


@pytest.fixture
async def world(db: conftest.Database) -> AsyncIterator[World]:
    port, stop, profile = free_port(), asyncio.Event(), FakeProfile()
    fake = GrpcServer(lambda s: add_ProfileServiceServicer_to_server(profile, s), port=0)
    async with Database(db.dsn, connections=20) as database:
        service = SocialService(database)
        rpc = GrpcServer(lambda s: add_SocialServiceServicer_to_server(service, s), port=0)
        tasks = [asyncio.create_task(part.run(stop)) for part in (fake, rpc)]
        await fake.started.wait()
        async with channel(f"127.0.0.1:{fake.port}") as line:
            # Longer than in production, because all tests share one busy machine.
            access = Access(database, line, deadline=3)
            app = api.create(
                database, verifier(Auth()), access, MemoryStorage(), frozenset(MODERATORS)
            )
            rest = HttpServer(app, port=port, host="127.0.0.1")
            tasks.append(asyncio.create_task(rest.run(stop)))
            parts: Sequence[HttpServer | GrpcServer] = (rest, rpc)
            for part in parts:
                await part.started.wait()
            yield World(port, rpc.port, db, database, profile)
            stop.set()
            await asyncio.gather(*tasks)
