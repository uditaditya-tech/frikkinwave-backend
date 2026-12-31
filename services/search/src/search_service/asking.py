"""What Search asks Profile while somebody waits. Without an answer there are no results:
they could show somebody who is hidden, or who blocked the reader.
"""

from collections.abc import Collection
from datetime import timedelta
from uuid import UUID

import grpc
from frikkinwave.profile.v1.profile_service_pb2 import (
    BatchCheckBlocksRequest,
    BatchCheckPermissionsRequest,
    BatchGetProfilesRequest,
    PermissionCheck,
    ProfilePair,
    ProfileSummary,
)
from frikkinwave.profile.v1.profile_service_pb2_grpc import ProfileServiceStub
from frikkinwave_service.cache import Cache
from frikkinwave_service.http import Problem
from frikkinwave_service.rpc import REFUSE, call

# Searching shows nothing private, so a slightly old answer will do (decision 0005).
PERMISSION = timedelta(seconds=60)
A_MINUTE = 30


class Asking:
    def __init__(self, profile: grpc.aio.Channel, cache: Cache, *, deadline: float = 0.2) -> None:
        self._profile = ProfileServiceStub(profile)
        self._cache = cache
        self._deadline = deadline

    async def check(self, user: UUID, acting: UUID) -> None:
        key = f"search:may:{user}:{acting}"
        if await self._cache.get(key):
            return
        answer = await call(
            self._profile.BatchCheckPermissions,
            BatchCheckPermissionsRequest(
                checks=[PermissionCheck(user_id=str(user), profile_id=str(acting))],
                allow_stale=True,
            ),
            deadline=self._deadline,
            on_failure=REFUSE,
        )
        if not answer.results[0].allowed:
            raise Problem(403, "forbidden", "You cannot act as this profile here")
        await self._cache.put({key: b"1"}, keep=PERMISSION)

    async def not_too_often(self, user: UUID) -> None:
        """Without Redis nobody counts. Then no model is asked either, so it costs nothing."""
        key = f"search:rate:{user}"
        total = await self._cache.count(key, 1, keep=timedelta(minutes=1))
        if total and total > A_MINUTE:
            raise Problem(
                429, "rate_limited", "Too many searches at once", headers={"Retry-After": "60"}
            )

    async def visible(self, reader: UUID, ids: Collection[UUID]) -> dict[UUID, ProfileSummary]:
        """Without hidden and deleted ones, and those who blocked the reader or are blocked."""
        if not ids:
            return {}
        wanted = sorted(ids)
        blocks = await call(
            self._profile.BatchCheckBlocks,
            BatchCheckBlocksRequest(
                pairs=[
                    ProfilePair(first_profile_id=str(reader), second_profile_id=str(one))
                    for one in wanted
                ]
            ),
            deadline=self._deadline,
            on_failure=REFUSE,
        )
        allowed = [
            one for one, found in zip(wanted, blocks.results, strict=True) if not found.blocked
        ]
        return await self.profiles(allowed)

    async def profiles(self, ids: Collection[UUID]) -> dict[UUID, ProfileSummary]:
        if not ids:
            return {}
        answer = await call(
            self._profile.BatchGetProfiles,
            BatchGetProfilesRequest(profile_ids=[str(one) for one in ids]),
            deadline=self._deadline,
            on_failure=REFUSE,
        )
        return {UUID(one.id): one for one in answer.profiles}
