"""Answers in Profile's place, so that a test can decide who is allowed, who is blocked,
and when Profile is down.
"""

import json
import uuid
from typing import Any

import grpc
from frikkinwave.common.v1.types_pb2 import ProfileStatus, ProfileType, PublicLocation
from frikkinwave.events.v1.metadata_pb2 import EventMetadata
from frikkinwave.events.v1.profile_pb2 import ProfileBlocked, ProfileEvent, ProfileStatusChanged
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
from frikkinwave.profile.v1.profile_service_pb2_grpc import ProfileServiceServicer


class FakeProfile(ProfileServiceServicer):
    async def BatchGetProfiles(  # noqa: N802
        self, request: BatchGetProfilesRequest, context: Any
    ) -> BatchGetProfilesResponse:
        if self.is_down:
            await context.abort(grpc.StatusCode.UNAVAILABLE, "")
        return BatchGetProfilesResponse(
            profiles=[
                ProfileSummary(
                    id=wanted,
                    type=self.kind(wanted),
                    status=self.statuses.get(wanted, ProfileStatus.PROFILE_STATUS_ACTIVE),
                    handle="rude",
                    display_name="Rude",
                    avatar_key="avatars/a",
                    location=self.places.get(wanted),
                    genre_ids=self.genres.get(wanted),
                )
                for wanted in request.profile_ids
                if wanted in self.owners and wanted not in self.hidden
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
                    user_ids=[self.owners[wanted], *self.admins.get(wanted, [])]
                    if wanted in self.owners and wanted not in self.hidden
                    else [],
                )
                for wanted in request.profile_ids
            ]
        )

    def __init__(self) -> None:
        self.owners: dict[str, str] = {}
        self.admins: dict[str, list[str]] = {}  # besides the owner
        self.types: dict[str, ProfileType.ValueType] = {}  # musician, if not said
        self.statuses: dict[str, ProfileStatus.ValueType] = {}
        self.places: dict[str, PublicLocation] = {}
        self.genres: dict[str, list[str]] = {}
        self.hidden: set[str] = set()  # left out, as Profile does
        self.blocked: set[frozenset[str]] = set()
        self.is_down = False
        self.stale_allowed = False

    def add(self, kind: str) -> tuple[uuid.UUID, str]:
        """A new profile and the user who runs it."""
        user, profile = uuid.uuid4(), str(uuid.uuid4())
        self.owners[profile] = str(user)
        self.types[profile] = ProfileType.Value(f"PROFILE_TYPE_{kind.upper()}")
        return user, profile

    def kind(self, profile: str) -> ProfileType.ValueType:
        if profile not in self.owners:
            return ProfileType.PROFILE_TYPE_UNSPECIFIED
        return self.types.get(profile, ProfileType.PROFILE_TYPE_MUSICIAN)

    async def BatchCheckPermissions(  # noqa: N802
        self, request: BatchCheckPermissionsRequest, context: Any
    ) -> BatchCheckPermissionsResponse:
        if self.is_down:
            await context.abort(grpc.StatusCode.UNAVAILABLE, "")
        self.stale_allowed = request.allow_stale
        return BatchCheckPermissionsResponse(
            results=[
                PermissionResult(
                    allowed=self.owners.get(check.profile_id) == check.user_id
                    or check.user_id in self.admins.get(check.profile_id, []),
                    profile_type=self.kind(check.profile_id),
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


def status_changed(profile: str, status: str, version: int) -> ProfileEvent:
    number = ProfileStatus.Value(f"PROFILE_STATUS_{status.upper()}")
    return ProfileEvent(
        metadata=EventMetadata(aggregate_version=version),
        profile_status_changed=ProfileStatusChanged(profile_id=profile, status=number),
    )


def blocked(blocker: str, other: str) -> ProfileEvent:
    fact = ProfileBlocked(blocker_profile_id=blocker, blocked_profile_id=other)
    return ProfileEvent(profile_blocked=fact)
