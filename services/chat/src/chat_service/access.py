"""Who may read and write what. Profile is asked every time, because band admins change
and a copied list would let a removed admin read on (decision 0011).
"""

import asyncio
from collections.abc import Collection
from uuid import UUID

import grpc
from frikkinwave.common.v1.types_pb2 import ProfileType
from frikkinwave.profile.v1.profile_service_pb2 import (
    BatchCheckBlocksRequest,
    BatchCheckPermissionsRequest,
    BatchGetProfilesRequest,
    BatchListControllersRequest,
    PermissionCheck,
    ProfilePair,
    ProfileSummary,
)
from frikkinwave.profile.v1.profile_service_pb2_grpc import ProfileServiceStub
from frikkinwave_service.http import Problem
from frikkinwave_service.rpc import REFUSE, call

type People = dict[UUID, list[UUID]]
"""Who runs each profile right now."""


def not_found() -> Problem:
    return Problem(404, "not_found", "There is nothing here")


def forbidden() -> Problem:
    return Problem(403, "forbidden", "You cannot act as this profile")


def not_allowed() -> Problem:
    return Problem(409, "not_allowed", "You cannot write to this profile")


class Access:
    def __init__(self, profile: grpc.aio.Channel, *, deadline: float = 0.2) -> None:
        self._profile = ProfileServiceStub(profile)
        self._deadline = deadline

    async def act(self, user: UUID, acting: UUID) -> None:
        checks = [PermissionCheck(user_id=str(user), profile_id=str(acting))]
        answer = await call(
            self._profile.BatchCheckPermissions,
            BatchCheckPermissionsRequest(checks=checks),
            deadline=self._deadline,
            on_failure=REFUSE,
        )
        if not answer.results[0].allowed:
            raise forbidden()

    async def write(self, user: UUID, acting: UUID, to: UUID) -> People:
        """May this user write to that profile? Returns who runs either side."""
        if acting == to:
            raise not_allowed()
        _, is_blocked, people = await asyncio.gather(
            self.act(user, acting), self._is_blocked(acting, to), self.people([acting, to])
        )
        if not people[to]:  # unknown, hidden or gone
            raise not_found()
        if is_blocked:
            raise not_allowed()
        return people

    async def _is_blocked(self, one: UUID, other: UUID) -> bool:
        pair = ProfilePair(first_profile_id=str(one), second_profile_id=str(other))
        answer = await call(
            self._profile.BatchCheckBlocks,
            BatchCheckBlocksRequest(pairs=[pair]),
            deadline=self._deadline,
            on_failure=REFUSE,
        )
        return answer.results[0].blocked

    async def people(self, profiles: Collection[UUID]) -> People:
        if not profiles:
            return {}
        answer = await call(
            self._profile.BatchListControllers,
            BatchListControllersRequest(profile_ids=[str(one) for one in profiles]),
            deadline=self._deadline,
            on_failure=REFUSE,
        )
        return {UUID(one.profile_id): [UUID(u) for u in one.user_ids] for one in answer.results}

    async def summaries(self, profiles: Collection[UUID]) -> dict[UUID, ProfileSummary]:
        """Hidden and deleted ones are missing."""
        if not profiles:
            return {}
        answer = await call(
            self._profile.BatchGetProfiles,
            BatchGetProfilesRequest(profile_ids=[str(one) for one in profiles]),
            deadline=self._deadline,
            on_failure=REFUSE,
        )
        return {UUID(one.id): one for one in answer.profiles}


def type_name(profile: ProfileSummary) -> str:
    return ProfileType.Name(profile.type).removeprefix("PROFILE_TYPE_").lower()
