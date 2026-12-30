"""Who may do what. Profile decides, and is asked before every write.

    ask Profile  -->  begin  -->  enter()  -->  write  -->  commit

A ban or an erasure can happen between Profile's answer and our write. enter() closes
that gap: the reaction to it takes the same lock, so each write either is seen by the
reaction or sees what it left behind.

A block needs no such care. It never changes a line-up that is already announced, so
one that arrives a moment too late is the same as one that arrives a day later.
"""

import asyncio
from collections.abc import Collection
from uuid import UUID

import grpc
from frikkinwave.common.v1.types_pb2 import ProfileStatus, ProfileType
from frikkinwave.profile.v1.profile_service_pb2 import (
    BatchCheckBlocksRequest,
    BatchCheckPermissionsRequest,
    BatchGetProfilesRequest,
    PermissionCheck,
    ProfilePair,
)
from frikkinwave.profile.v1.profile_service_pb2_grpc import ProfileServiceStub
from frikkinwave_service.database import Connection, fetch_all
from frikkinwave_service.http import Problem
from frikkinwave_service.locks import lock_shared
from frikkinwave_service.rpc import REFUSE, call


def forbidden() -> Problem:
    return Problem(403, "forbidden", "You cannot act as this profile here")


def not_found() -> Problem:
    return Problem(404, "not_found", "There is nothing here")


def band_not_allowed() -> Problem:
    """Never says which band or why, because it can be a block."""
    return Problem(409, "band_not_allowed", "One of these bands cannot be added")


class Access:
    def __init__(self, profile: grpc.aio.Channel, *, deadline: float = 0.2) -> None:
        self._profile = ProfileServiceStub(profile)
        self._deadline = deadline

    async def act_as_venue(self, user: UUID, acting: UUID) -> None:
        await self._act(user, acting, ProfileType.PROFILE_TYPE_VENUE)

    async def act_as_band(self, user: UUID, acting: UUID) -> None:
        await self._act(user, acting, ProfileType.PROFILE_TYPE_BAND)

    async def _act(self, user: UUID, acting: UUID, kind: "ProfileType.ValueType") -> None:
        check = PermissionCheck(user_id=str(user), profile_id=str(acting))
        answer = await call(
            self._profile.BatchCheckPermissions,
            BatchCheckPermissionsRequest(checks=[check]),
            deadline=self._deadline,
            on_failure=REFUSE,
        )
        (result,) = answer.results
        if not result.allowed or result.profile_type != kind:
            raise forbidden()

    async def may_play(self, venue: UUID, bands: Collection[UUID]) -> None:
        """Are these all bands that still exist, with no block between them and the venue?"""
        if not bands:
            return
        found, blocks = await asyncio.gather(
            call(
                self._profile.BatchGetProfiles,
                BatchGetProfilesRequest(profile_ids=[str(band) for band in bands]),
                deadline=self._deadline,
                on_failure=REFUSE,
            ),
            call(
                self._profile.BatchCheckBlocks,
                BatchCheckBlocksRequest(
                    pairs=[
                        ProfilePair(first_profile_id=str(venue), second_profile_id=str(band))
                        for band in bands
                    ]
                ),
                deadline=self._deadline,
                on_failure=REFUSE,
            ),
        )
        good = {
            profile.id
            for profile in found.profiles
            if profile.type == ProfileType.PROFILE_TYPE_BAND
            and profile.status == ProfileStatus.PROFILE_STATUS_ACTIVE
        }
        if good != {str(band) for band in bands} or any(r.blocked for r in blocks.results):
            raise band_not_allowed()


async def enter(conn: Connection, acting: UUID, bands: Collection[UUID] = ()) -> None:
    """First in every write. bands are those about to be added."""
    await lock_shared(conn, acting, *bands)
    rows = await fetch_all(
        conn,
        "SELECT profile_id FROM unavailable_profiles WHERE profile_id = ANY(%(ids)s)",
        ids=[acting, *bands],
    )
    gone = {row["profile_id"] for row in rows}
    if acting in gone:
        raise forbidden()
    if gone:
        raise band_not_allowed()
