"""Who may do what. Profile decides, and is asked before every write.

    ask Profile  -->  begin  -->  enter()  -->  write  -->  commit

A ban, an erasure or a block can happen between Profile's answer and our write.
enter() closes that gap: the reactions to those events take the same locks, so each
write either is seen by the reaction or sees what it left behind.
"""

import asyncio
from uuid import UUID

import grpc
from frikkinwave.common.v1.types_pb2 import ProfileType
from frikkinwave.profile.v1.profile_service_pb2 import (
    BatchCheckBlocksRequest,
    BatchCheckPermissionsRequest,
    BatchCheckPermissionsResponse,
    BatchGetProfilesRequest,
    BatchListControllersRequest,
    PermissionCheck,
    ProfilePair,
    ProfileSummary,
)
from frikkinwave.profile.v1.profile_service_pb2_grpc import ProfileServiceStub
from frikkinwave_service.database import Connection, Database, fetch_all, fetch_one
from frikkinwave_service.http import Problem
from frikkinwave_service.rpc import REFUSE, call

from social_service.targets import author_of, is_visible


def forbidden() -> Problem:
    return Problem(403, "forbidden", "You cannot act as this profile")


def not_found() -> Problem:
    return Problem(404, "not_found", "There is nothing here")


def not_allowed() -> Problem:
    return Problem(409, "not_allowed", "You cannot do this")


class Access:
    def __init__(
        self, database: Database, profile: grpc.aio.Channel, *, deadline: float = 0.2
    ) -> None:
        self._database = database
        self._profile = ProfileServiceStub(profile)
        self._deadline = deadline

    async def act(self, user: UUID, acting: UUID) -> None:
        await self._check(user, acting)

    async def may_view(self, user: UUID, acting: UUID) -> bool:
        """For small extras on public pages, which can do without them: when Profile
        does not answer, the page is shown as if to a visitor.
        """

        async def nobody() -> BatchCheckPermissionsResponse:
            return BatchCheckPermissionsResponse()

        checks = [PermissionCheck(user_id=str(user), profile_id=str(acting))]
        answer = await call(
            self._profile.BatchCheckPermissions,
            BatchCheckPermissionsRequest(checks=checks, allow_stale=True),
            deadline=self._deadline,
            on_failure=nobody,
        )
        if not answer.results:
            return False
        if not answer.results[0].allowed:
            raise forbidden()
        return True

    async def controls(self, user: UUID, profile: UUID) -> bool:
        try:
            await self._check(user, profile)
        except Problem:
            return False
        return True

    async def follow(self, user: UUID, acting: UUID, kind: str, target_id: UUID) -> None:
        if kind == "profile":
            ((allowed, _), (_, found)), blocked = await asyncio.gather(
                self._types(user, acting, target_id), self._is_blocked(acting, target_id)
            )
            if not allowed:
                raise forbidden()
            if not found:
                raise not_found()
            if blocked:
                raise not_allowed()
        else:
            await self._check(user, acting)

    async def react(self, user: UUID, acting: UUID, kind: str, target_id: UUID) -> None:
        """May they like this, or comment on it?"""
        author = None
        async with self._database.transaction() as conn:
            if kind == "post":
                author = await author_of(conn, target_id)
            exists = author is not None or await is_visible(conn, kind, target_id)
        ((allowed, _),), blocked = await asyncio.gather(
            self._types(user, acting), self._is_blocked(acting, author or acting)
        )
        if not allowed:
            raise forbidden()
        if not exists:
            raise not_found()
        if blocked:
            raise not_allowed()

    async def profile(self, profile_id: UUID) -> ProfileSummary:
        """One that everyone can see."""
        answer = await call(
            self._profile.BatchGetProfiles,
            BatchGetProfilesRequest(profile_ids=[str(profile_id)]),
            deadline=self._deadline,
            on_failure=REFUSE,
        )
        if not answer.profiles:
            raise not_found()
        return answer.profiles[0]

    async def controllers(self, profile_id: UUID) -> list[UUID]:
        """Who runs it now. Nobody, if it is hidden or gone."""
        answer = await call(
            self._profile.BatchListControllers,
            BatchListControllersRequest(profile_ids=[str(profile_id)]),
            deadline=self._deadline,
            on_failure=REFUSE,
        )
        return [UUID(user) for user in answer.results[0].user_ids]

    async def _check(self, user: UUID, acting: UUID) -> None:
        ((allowed, _),) = await self._types(user, acting)
        if not allowed:
            raise forbidden()

    async def _types(self, user: UUID, *profiles: UUID) -> list[tuple[bool, bool]]:
        """For each profile: may this user act as it, and does it exist?"""
        checks = [PermissionCheck(user_id=str(user), profile_id=str(p)) for p in profiles]
        answer = await call(
            self._profile.BatchCheckPermissions,
            BatchCheckPermissionsRequest(checks=checks),
            deadline=self._deadline,
            on_failure=REFUSE,
        )
        unknown = ProfileType.PROFILE_TYPE_UNSPECIFIED
        return [(result.allowed, result.profile_type != unknown) for result in answer.results]

    async def _is_blocked(self, first: UUID, second: UUID) -> bool:
        if first == second:
            return False
        pair = ProfilePair(first_profile_id=str(first), second_profile_id=str(second))
        answer = await call(
            self._profile.BatchCheckBlocks,
            BatchCheckBlocksRequest(pairs=[pair]),
            deadline=self._deadline,
            on_failure=REFUSE,
        )
        return answer.results[0].blocked


async def enter(conn: Connection, acting: UUID, other: UUID | None = None) -> None:
    """First in every write. Shared locks, so people do not wait for each other."""
    await lock_shared(conn, acting, other or acting)
    rows = await fetch_all(
        conn,
        "SELECT profile_id FROM unavailable_profiles WHERE profile_id = ANY(%(ids)s)",
        ids=[acting, other or acting],
    )
    gone = {row["profile_id"] for row in rows}
    if acting in gone:
        raise forbidden()
    if gone:
        raise not_found()
    if other and await fetch_one(
        conn,
        """SELECT 1 FROM blocks WHERE (blocker_profile_id, blocked_profile_id)
                                      IN ((%(a)s, %(b)s), (%(b)s, %(a)s))""",
        a=acting,
        b=other,
    ):
        raise not_allowed()


async def lock_shared(conn: Connection, *profiles: UUID) -> None:
    for profile in sorted(set(profiles)):
        await conn.execute(
            "SELECT pg_advisory_xact_lock_shared(hashtextextended(%s, 0))", (str(profile),)
        )


async def lock_alone(conn: Connection, *profiles: UUID) -> None:
    """For reactions. Waits for every write of these profiles that has begun."""
    for profile in sorted(set(profiles)):
        await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (str(profile),))
