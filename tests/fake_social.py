"""Answers in Social's place, so that a test can decide who follows whom."""

from collections import defaultdict
from collections.abc import Iterable
from typing import Any

import grpc
from frikkinwave.common.v1.types_pb2 import Target, TargetType
from frikkinwave.social.v1.social_service_pb2 import (
    BatchGetEngagementRequest,
    BatchGetEngagementResponse,
    BatchGetFollowerCountsRequest,
    BatchGetFollowerCountsResponse,
    BatchGetPostsRequest,
    BatchGetPostsResponse,
    Engagement,
    ListFollowersRequest,
    ListFollowersResponse,
    ListFollowingRequest,
    ListFollowingResponse,
    Post,
)
from frikkinwave.social.v1.social_service_pb2_grpc import SocialServiceServicer


def target(found: str, kind: str = "profile") -> Target:
    return Target(type=TargetType.Value(f"TARGET_TYPE_{kind.upper()}"), id=found)


class FakeSocial(SocialServiceServicer):
    def __init__(self) -> None:
        self.followers: dict[str, set[str]] = defaultdict(set)  # by the target's ID
        self.concerts: set[str] = set()  # targets that are not profiles
        self.posts: dict[str, Post] = {}
        self.most_in_page = 5000
        self.is_down = False

    def follow(self, found: str, *people: str) -> None:
        self.followers[found] |= set(people)

    async def BatchGetPosts(  # noqa: N802
        self, request: BatchGetPostsRequest, context: Any
    ) -> BatchGetPostsResponse:
        await self._check(context)
        return BatchGetPostsResponse(
            posts=[self.posts[one] for one in request.post_ids if one in self.posts]
        )

    async def ListFollowing(  # noqa: N802
        self, request: ListFollowingRequest, context: Any
    ) -> ListFollowingResponse:
        await self._check(context)
        size = min(request.page_size, self.most_in_page)
        me = request.follower_profile_id
        rest = sorted(
            o for o, fans in self.followers.items() if me in fans and o > request.page_token
        )
        return ListFollowingResponse(
            targets=[
                target(one, "concert" if one in self.concerts else "profile") for one in rest[:size]
            ],
            next_page_token=rest[size - 1] if len(rest) > size else "",
        )

    async def _check(self, context: Any) -> None:
        if self.is_down:
            await context.abort(grpc.StatusCode.UNAVAILABLE, "")

    async def BatchGetFollowerCounts(  # noqa: N802
        self, request: BatchGetFollowerCountsRequest, context: Any
    ) -> BatchGetFollowerCountsResponse:
        await self._check(context)
        return BatchGetFollowerCountsResponse(
            counts=[len(self.followers[one.id]) for one in request.targets]
        )

    async def BatchGetEngagement(  # noqa: N802
        self, request: BatchGetEngagementRequest, context: Any
    ) -> BatchGetEngagementResponse:
        await self._check(context)
        return BatchGetEngagementResponse(
            results=self._engagement(request.viewer_profile_id, request.targets)
        )

    def _engagement(self, viewer: str, targets: Iterable[Target]) -> list[Engagement]:
        return [
            Engagement(
                like_count=3,
                followed_by_viewer=viewer in self.followers[t.id],
                follower_count=len(self.followers[t.id]),
            )
            for t in targets
        ]

    async def ListFollowers(  # noqa: N802
        self, request: ListFollowersRequest, context: Any
    ) -> ListFollowersResponse:
        await self._check(context)
        size = min(request.page_size, self.most_in_page)
        rest = sorted(one for one in self.followers[request.target.id] if one > request.page_token)
        return ListFollowersResponse(
            follower_profile_ids=rest[:size],
            next_page_token=rest[size - 1] if len(rest) > size else "",
        )
