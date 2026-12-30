"""What Feed asks, defined in frikkinwave/social/v1/social_service.proto."""

from collections.abc import Iterable
from typing import Any
from uuid import UUID

import grpc
from frikkinwave.common.v1.types_pb2 import Target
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
    PostImage,
)
from frikkinwave.social.v1.social_service_pb2_grpc import SocialServiceServicer
from frikkinwave_service.database import Database, fetch_all
from frikkinwave_service.http import Problem

from social_service import follows
from social_service.engagement import engagement
from social_service.posts import images_of
from social_service.targets import kind_of, target

MOST = 200
MOST_IN_PAGE = 5000


async def _refuse(context: Any, why: str) -> None:
    await context.abort(grpc.StatusCode.INVALID_ARGUMENT, why)


async def _ids(context: Any, texts: Iterable[str]) -> list[UUID]:
    try:
        return [UUID(text) for text in texts]
    except ValueError:
        await _refuse(context, "an ID is not a UUID")
        raise


async def _targets(context: Any, asked: Iterable[Target]) -> list[tuple[str, UUID]]:
    wanted = list(asked)
    await _limit(context, len(wanted), MOST)
    if not all(kind_of(item) in {"profile", "post", "concert", "news_story"} for item in wanted):
        await _refuse(context, "a target has no type")
    ids = await _ids(context, (item.id for item in wanted))
    return [(kind_of(item), found) for item, found in zip(wanted, ids, strict=True)]


async def _limit(context: Any, count: int, most: int) -> None:
    if not 1 <= count <= most:
        await _refuse(context, f"ask for 1 to {most}")


class SocialService(SocialServiceServicer):
    def __init__(self, database: Database) -> None:
        self._database = database

    async def BatchGetPosts(  # noqa: N802 - gRPC's name
        self, request: BatchGetPostsRequest, context: Any
    ) -> BatchGetPostsResponse:
        await _limit(context, len(request.post_ids), MOST)
        ids = await _ids(context, request.post_ids)
        async with self._database.replica() as conn:
            rows = await fetch_all(
                conn,
                """SELECT id, author_profile_id, caption, created_at, published_at FROM posts p
                   WHERE id = ANY(%(ids)s) AND status = 'published' AND deleted_at IS NULL
                     AND NOT EXISTS (SELECT 1 FROM unavailable_profiles
                                     WHERE profile_id = p.author_profile_id)""",
                ids=ids,
            )
            images = await images_of(conn, *(row["id"] for row in rows))
        answer = BatchGetPostsResponse()
        for row in rows:
            post = Post(
                id=str(row["id"]),
                author_profile_id=str(row["author_profile_id"]),
                caption=row["caption"],
                images=[
                    PostImage(
                        id=str(image["id"]),
                        key=image["image_key"],
                        widths=image["widths"],
                        width=image["width"],
                        height=image["height"],
                    )
                    for image in images[row["id"]]
                ],
            )
            post.created_at.FromDatetime(row["created_at"])
            post.published_at.FromDatetime(row["published_at"])
            answer.posts.append(post)
        return answer

    async def BatchGetEngagement(  # noqa: N802
        self, request: BatchGetEngagementRequest, context: Any
    ) -> BatchGetEngagementResponse:
        wanted = await _targets(context, request.targets)
        viewer = None
        if request.viewer_profile_id:
            (viewer,) = await _ids(context, [request.viewer_profile_id])
        async with self._database.replica() as conn:
            rows = await engagement(conn, wanted, viewer)
        return BatchGetEngagementResponse(
            results=[
                Engagement(
                    like_count=row["likes"],
                    comment_count=row["comments"],
                    liked_by_viewer=row["liked"],
                    followed_by_viewer=row["followed"],
                    follower_count=row["followers"],
                )
                for row in rows
            ]
        )

    async def BatchGetFollowerCounts(  # noqa: N802
        self, request: BatchGetFollowerCountsRequest, context: Any
    ) -> BatchGetFollowerCountsResponse:
        wanted = await _targets(context, request.targets)
        async with self._database.replica() as conn:
            rows = await fetch_all(
                conn,
                """SELECT greatest(coalesce(f.count, 0), 0) AS count
                   FROM unnest(%(types)s::text[], %(ids)s::uuid[])
                        WITH ORDINALITY AS asked (type, id, position)
                   LEFT JOIN follower_counts f
                          ON f.target_type = asked.type AND f.target_id = asked.id
                   ORDER BY asked.position""",
                types=[kind for kind, _ in wanted],
                ids=[found for _, found in wanted],
            )
        return BatchGetFollowerCountsResponse(counts=[row["count"] for row in rows])

    async def ListFollowers(  # noqa: N802
        self, request: ListFollowersRequest, context: Any
    ) -> ListFollowersResponse:
        await _limit(context, request.page_size, MOST_IN_PAGE)
        ((kind, found),) = await _targets(context, [request.target])
        after = None
        if request.page_token:
            (after,) = await _ids(context, [request.page_token])
        async with self._database.replica() as conn:
            ids = await follows.followers(conn, kind, found, after, request.page_size + 1)
        more = len(ids) > request.page_size
        ids = ids[: request.page_size]
        return ListFollowersResponse(
            follower_profile_ids=map(str, ids), next_page_token=str(ids[-1]) if more else ""
        )

    async def ListFollowing(  # noqa: N802
        self, request: ListFollowingRequest, context: Any
    ) -> ListFollowingResponse:
        await _limit(context, request.page_size, MOST_IN_PAGE)
        (follower,) = await _ids(context, [request.follower_profile_id])
        try:
            async with self._database.replica() as conn:
                rows, following = await follows.following(
                    conn, follower, None, request.page_token, request.page_size
                )
        except Problem:
            await _refuse(context, "the page token is not valid")
            raise
        return ListFollowingResponse(
            targets=[target(kind, found) for kind, found in rows], next_page_token=following or ""
        )
