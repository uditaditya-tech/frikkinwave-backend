"""What Feed asks."""

import uuid

import grpc
import pytest
from frikkinwave.common.v1.types_pb2 import Target, TargetType
from frikkinwave.social.v1.social_service_pb2 import (
    BatchGetEngagementRequest,
    BatchGetFollowerCountsRequest,
    BatchGetPostsRequest,
    ListFollowersRequest,
    ListFollowingRequest,
)
from frikkinwave.social.v1.social_service_pb2_grpc import SocialServiceStub
from frikkinwave_service.rpc import channel

from tests.fake_profile import status_changed
from tests.social.conftest import World

pytestmark = pytest.mark.anyio
PROFILE, POST = TargetType.TARGET_TYPE_PROFILE, TargetType.TARGET_TYPE_POST


async def test_what_feed_asks(world: World) -> None:
    author, hidden, *fans = [world.person() for _ in range(7)]
    post, unseen = await author.post(2, "Hello"), await hidden.post()
    draft, _ = await author.start_post()
    await world.react(status_changed(hidden.id, "hidden", 2))
    for fan in fans:
        await fan.ask("PUT", f"/v1/follows/profile/{author.id}")
        await fan.ask("PUT", f"/v1/likes/post/{post}")
    await fans[0].comment(post)
    await world.count(author.id)
    await world.count(post)

    async with channel(f"127.0.0.1:{world.grpc_port}") as line:
        social = SocialServiceStub(line)
        ids = [post, unseen, draft, str(uuid.uuid4())]
        found = (await social.BatchGetPosts(BatchGetPostsRequest(post_ids=ids))).posts
        assert [(p.id, p.caption, len(p.images)) for p in found] == [(post, "Hello", 2)]
        assert list(found[0].images[0].widths) == [320, 640]
        assert uuid.UUID(found[0].images[0].id)
        assert found[0].created_at.seconds <= found[0].published_at.seconds
        assert found[0].created_at.seconds > 0

        about = [Target(type=POST, id=post), Target(type=PROFILE, id=author.id)]
        engaged = await social.BatchGetEngagement(
            BatchGetEngagementRequest(viewer_profile_id=fans[0].id, targets=about)
        )
        first, second = engaged.results
        assert (first.like_count, first.comment_count, first.liked_by_viewer) == (5, 1, True)
        assert (second.followed_by_viewer, second.follower_count) == (True, 5)
        nobody = await social.BatchGetEngagement(BatchGetEngagementRequest(targets=about))
        assert not nobody.results[0].liked_by_viewer

        counts = await social.BatchGetFollowerCounts(
            BatchGetFollowerCountsRequest(targets=[about[1], Target(type=PROFILE, id=fans[0].id)])
        )
        assert list(counts.counts) == [5, 0]

        seen: list[str] = []
        token = ""
        while True:
            page = await social.ListFollowers(
                ListFollowersRequest(target=about[1], page_size=2, page_token=token)
            )
            seen += page.follower_profile_ids
            token = page.next_page_token
            if not token:
                break
        assert sorted(seen) == sorted(fan.id for fan in fans)

        following = await social.ListFollowing(
            ListFollowingRequest(follower_profile_id=fans[0].id, page_size=5000)
        )
        assert [target.id for target in following.targets] == [author.id]


async def test_wrong_questions_are_refused(world: World) -> None:
    async with channel(f"127.0.0.1:{world.grpc_port}") as line:
        social = SocialServiceStub(line)
        me = str(uuid.uuid4())
        for question in (
            social.BatchGetPosts(BatchGetPostsRequest()),
            social.BatchGetPosts(BatchGetPostsRequest(post_ids=[me] * 201)),
            social.BatchGetPosts(BatchGetPostsRequest(post_ids=["nonsense"])),
            social.BatchGetEngagement(BatchGetEngagementRequest(targets=[Target(id=me)])),
            social.ListFollowers(
                ListFollowersRequest(target=Target(type=PROFILE, id=me), page_size=5001)
            ),
            social.ListFollowing(
                ListFollowingRequest(follower_profile_id=me, page_size=5, page_token="x")  # noqa: S106
            ),
        ):
            with pytest.raises(grpc.aio.AioRpcError) as caught:
                await question
            assert caught.value.code() is grpc.StatusCode.INVALID_ARGUMENT
