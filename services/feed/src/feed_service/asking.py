"""What a page asks Profile and Social, within about 200 ms each.

When one of them does not answer, the last answer is used, if Redis still has it. If not,
the page is shown without that part, and says so.
"""

import asyncio
from collections.abc import Collection, Sequence
from datetime import timedelta
from uuid import UUID

import grpc
from frikkinwave.common.v1.types_pb2 import Target
from frikkinwave.profile.v1.profile_service_pb2 import (
    BatchCheckPermissionsRequest,
    BatchGetProfilesRequest,
    PermissionCheck,
    ProfileSummary,
)
from frikkinwave.profile.v1.profile_service_pb2_grpc import ProfileServiceStub
from frikkinwave.social.v1.social_service_pb2 import (
    BatchGetEngagementRequest,
    BatchGetEngagementResponse,
    BatchGetPostsRequest,
    Engagement,
    ListFollowingRequest,
    ListFollowingResponse,
    Post,
)
from frikkinwave.social.v1.social_service_pb2_grpc import SocialServiceStub
from frikkinwave_service.cache import Cache
from frikkinwave_service.errors import Unavailable
from frikkinwave_service.http import Problem
from frikkinwave_service.rpc import REFUSE, call

from feed_service.others import MOST, PAGE, Followed, followed

# A removed admin may still see the band's feed for this long (decision 0005).
PERMISSION = timedelta(seconds=60)
# Only used when the other service is down. Short, because somebody may have been hidden.
SUMMARY = timedelta(hours=1)
FOLLOWS = timedelta(days=1)
MOST_PAGES = 4


class Asking:
    def __init__(
        self,
        profile: grpc.aio.Channel,
        social: grpc.aio.Channel,
        cache: Cache,
        *,
        deadline: float = 0.2,
    ) -> None:
        self._profile = ProfileServiceStub(profile)
        self._social = SocialServiceStub(social)
        self._cache = cache
        self._deadline = deadline

    async def check(self, user: UUID, acting: UUID) -> None:
        key = f"feed:may:{user}:{acting}"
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

    async def follows(self, reader: UUID) -> tuple[list[Followed] | None, bool]:
        """None if nobody knows. The second value: is it up to date?"""
        key = f"feed:follows:{reader}"
        found = ListFollowingResponse()
        token = ""
        try:
            for _ in range(MOST_PAGES):
                answer = await call(
                    self._social.ListFollowing,
                    ListFollowingRequest(
                        follower_profile_id=str(reader), page_size=PAGE, page_token=token
                    ),
                    deadline=self._deadline,
                    on_failure=REFUSE,
                )
                found.targets.extend(answer.targets)
                token = answer.next_page_token
                if not token:
                    break
        except Unavailable:
            kept = await self._cache.get(key)
            if kept is None:
                return None, False
            old = ListFollowingResponse.FromString(kept)
            return [followed(one) for one in old.targets], False
        await self._cache.put({key: found.SerializeToString()}, keep=FOLLOWS)
        return [followed(one) for one in found.targets], True

    async def profiles(self, ids: Collection[UUID]) -> tuple[dict[UUID, ProfileSummary], bool]:
        """Hidden and deleted ones are left out. The second value: is any missing only
        because Profile did not answer?
        """
        wanted = sorted(ids)

        async def some(part: list[UUID]) -> tuple[dict[UUID, ProfileSummary], bool]:
            keys = [f"feed:profile:{one}" for one in part]
            try:
                answer = await call(
                    self._profile.BatchGetProfiles,
                    BatchGetProfilesRequest(profile_ids=map(str, part)),
                    deadline=self._deadline,
                    on_failure=REFUSE,
                )
            except Unavailable:
                kept = await self._cache.get_many(keys)
                old = [ProfileSummary.FromString(value) for value in kept if value]
                return {UUID(one.id): one for one in old}, len(old) == len(part)
            await self._cache.put(
                {f"feed:profile:{one.id}": one.SerializeToString() for one in answer.profiles},
                keep=SUMMARY,
            )
            return {UUID(one.id): one for one in answer.profiles}, True

        parts = [wanted[start : start + MOST] for start in range(0, len(wanted), MOST)]
        answers = await asyncio.gather(*(some(part) for part in parts))
        found: dict[UUID, ProfileSummary] = {}
        for profiles, _ in answers:
            found |= profiles
        return found, all(is_complete for _, is_complete in answers)

    async def posts(self, ids: Sequence[UUID]) -> tuple[dict[UUID, Post], bool]:
        if not ids:
            return {}, True

        try:
            answer = await call(
                self._social.BatchGetPosts,
                BatchGetPostsRequest(post_ids=map(str, ids)),
                deadline=self._deadline,
                on_failure=REFUSE,
            )
        except Unavailable:
            kept = await self._cache.get_many([f"feed:post:{one}" for one in ids])
            old = [Post.FromString(value) for value in kept if value]
            return {UUID(one.id): one for one in old}, len(old) == len(ids)
        await self._cache.put(
            {f"feed:post:{one.id}": one.SerializeToString() for one in answer.posts}, keep=SUMMARY
        )
        return {UUID(one.id): one for one in answer.posts}, True

    async def engagement(
        self, reader: UUID, targets: Sequence[Target]
    ) -> tuple[list[Engagement | None], bool]:
        if not targets:
            return [], True

        async def nobody() -> BatchGetEngagementResponse:
            return BatchGetEngagementResponse()

        answer = await call(
            self._social.BatchGetEngagement,
            BatchGetEngagementRequest(viewer_profile_id=str(reader), targets=targets),
            deadline=self._deadline,
            on_failure=nobody,
        )
        if len(answer.results) == len(targets):
            return list(answer.results), True
        return [None] * len(targets), False
