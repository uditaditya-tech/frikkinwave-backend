"""Who may do what. Profile decides, and is asked before every write.

    ask Profile  -->  begin  -->  enter()  -->  write  -->  commit

A block, a ban or an erasure can happen between Profile's answer and our write. enter()
closes that gap: the reactions to those events take the same locks, so each write either
is seen by the reaction or sees what it left behind (decision 0023).
"""

import asyncio
from collections.abc import Callable
from uuid import UUID

import grpc
from frikkinwave.common.v1.types_pb2 import ProfileType
from frikkinwave.profile.v1.profile_service_pb2 import (
    BatchCheckBlocksRequest,
    BatchCheckPermissionsRequest,
    BatchGetProfilesRequest,
    PermissionCheck,
    PermissionResult,
    ProfilePair,
)
from frikkinwave.profile.v1.profile_service_pb2_grpc import ProfileServiceStub
from frikkinwave_service.database import Connection, fetch_all, fetch_one
from frikkinwave_service.http import Problem, invalid
from frikkinwave_service.locks import lock_shared
from frikkinwave_service.rpc import REFUSE, call

BAND = ProfileType.PROFILE_TYPE_BAND
MUSICIAN = ProfileType.PROFILE_TYPE_MUSICIAN
AUTHORS = {"audition": BAND, "jam": MUSICIAN}


def forbidden() -> Problem:
    return Problem(403, "forbidden", "You cannot act as this profile here")


def not_found() -> Problem:
    return Problem(404, "not_found", "There is nothing here")


def not_allowed() -> Problem:
    """Includes blocks, and does not say so."""
    return Problem(409, "not_allowed", "You cannot do this")


class Access:
    def __init__(self, profile: grpc.aio.Channel, *, deadline: float = 0.2) -> None:
        self._profile = ProfileServiceStub(profile)
        self._deadline = deadline

    async def act(
        self,
        user: UUID,
        acting: UUID,
        kind: "ProfileType.ValueType | None" = None,
        *,
        refusal: Callable[[], Problem] = forbidden,
    ) -> None:
        """refusal is not_found for things that are private to the people involved."""
        (result,) = await self._ask(user, acting)
        if not result.allowed or kind not in {None, result.profile_type}:
            raise refusal()

    async def apply(self, user: UUID, acting: UUID, author: UUID) -> None:
        (me, them), blocked = await asyncio.gather(
            self._ask(user, acting, author), self._is_blocked(acting, author)
        )
        if not me.allowed or me.profile_type != MUSICIAN:
            raise forbidden()
        if them.allowed:
            raise Problem(409, "own_opportunity", "You cannot apply to your own post")
        if blocked:
            raise not_allowed()

    async def invite(self, user: UUID, acting: UUID, invitee: UUID) -> None:
        (me, them), blocked = await asyncio.gather(
            self._ask(user, acting, invitee), self._is_blocked(acting, invitee)
        )
        if not me.allowed or me.profile_type != MUSICIAN:
            raise forbidden()
        if them.profile_type != MUSICIAN:
            raise not_found()
        if blocked:
            raise not_allowed()

    async def jampad(self, profile_id: UUID | None) -> None:
        """Only a suggestion, but it has to be a jam pad that everyone can see."""
        if profile_id is None:
            return
        answer = await call(
            self._profile.BatchGetProfiles,
            BatchGetProfilesRequest(profile_ids=[str(profile_id)]),
            deadline=self._deadline,
            on_failure=REFUSE,
        )
        if [found.type for found in answer.profiles] != [ProfileType.PROFILE_TYPE_JAMPAD]:
            raise invalid("jampad_id", "is not a jam pad")

    async def _ask(self, user: UUID, *profiles: UUID) -> list[PermissionResult]:
        checks = [PermissionCheck(user_id=str(user), profile_id=str(p)) for p in profiles]
        answer = await call(
            self._profile.BatchCheckPermissions,
            BatchCheckPermissionsRequest(checks=checks),
            deadline=self._deadline,
            on_failure=REFUSE,
        )
        return list(answer.results)

    async def _is_blocked(self, first: UUID, second: UUID) -> bool:
        pair = ProfilePair(first_profile_id=str(first), second_profile_id=str(second))
        answer = await call(
            self._profile.BatchCheckBlocks,
            BatchCheckBlocksRequest(pairs=[pair]),
            deadline=self._deadline,
            on_failure=REFUSE,
        )
        return answer.results[0].blocked


async def enter(
    conn: Connection,
    acting: UUID,
    other: UUID | None = None,
    *,
    refusal: Callable[[], Problem] = forbidden,
) -> None:
    """First in every write. Shared locks, so people do not wait for each other."""
    both = [acting, other or acting]
    await lock_shared(conn, *both)
    rows = await fetch_all(
        conn,
        "SELECT profile_id FROM unavailable_profiles WHERE profile_id = ANY(%(ids)s)",
        ids=both,
    )
    gone = {row["profile_id"] for row in rows}
    if acting in gone:
        raise refusal()
    if gone:
        raise not_found()


async def refuse_blocked(conn: Connection, one: UUID, other: UUID) -> None:
    """After enter(). For starting something new between the two. What already exists
    needs no check: the reaction to a block has cancelled it.
    """
    if await fetch_one(
        conn,
        """SELECT 1 FROM blocks WHERE (blocker_profile_id, blocked_profile_id)
                                      IN ((%(a)s, %(b)s), (%(b)s, %(a)s))""",
        a=one,
        b=other,
    ):
        raise not_allowed()
