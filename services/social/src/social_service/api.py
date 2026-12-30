"""The REST API in contracts/openapi/social.yaml. moderation_api adds reporting."""

from typing import Annotated, Any
from uuid import UUID

from fastapi import Depends, FastAPI, Header, Query, Response
from fastapi.responses import JSONResponse
from frikkinwave_service.database import Database
from frikkinwave_service.http import (
    Problem,
    create_app,
    maybe_signed_in,
    recently_wrote,
    signed_in,
)
from frikkinwave_service.storage import Storage
from frikkinwave_service.tokens import TokenVerifier, User

from social_service import comments, follows, likes, moderation_api, posts
from social_service.access import Access, enter, forbidden, not_found
from social_service.engagement import engagement
from social_service.models import AddComment, CreatePost, FollowType, ReactType

Fresh = Annotated[bool, Depends(recently_wrote)]
Acting = Annotated[UUID, Header(alias="X-Acting-Profile-Id")]
MaybeActing = Annotated[UUID | None, Header(alias="X-Acting-Profile-Id")]
Cursor = Annotated[str | None, Query(max_length=200)]
Limit = Annotated[int, Query(ge=1, le=100)]
Seen = Annotated[
    str,
    Query(
        pattern=r"^(profile|post|concert|news_story):[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}\z"
    ),
]


def create(
    database: Database,
    verifier: TokenVerifier,
    access: Access,
    storage: Storage | None,
    moderators: frozenset[UUID] = frozenset(),
) -> FastAPI:
    app = create_app("social")
    SignedIn = Annotated[User, Depends(signed_in(verifier))]  # noqa: N806 - a type
    Viewer = Annotated[User | None, Depends(maybe_signed_in(verifier))]  # noqa: N806
    done = 204

    # --- Posts ---

    @app.get("/v1/posts")
    async def list_posts(
        author_profile_id: UUID, fresh: Fresh, cursor: Cursor = None, limit: Limit = 20
    ) -> JSONResponse:
        async with database.reader(fresh=fresh) as conn:
            return JSONResponse(await posts.list_by(conn, author_profile_id, cursor, limit))

    @app.post("/v1/posts")
    async def create_post(user: SignedIn, acting: Acting, body: CreatePost) -> JSONResponse:
        if storage is None:
            raise Problem(503, "try_again", "Uploads are not set up here")
        await access.act(user.id, acting)
        async with database.transaction() as conn:
            await enter(conn, acting)
            return JSONResponse(await posts.create(conn, storage, acting, body), 201)

    @app.get("/v1/posts/{post_id}")
    async def get_post(post_id: UUID, viewer: Viewer, fresh: Fresh) -> JSONResponse:
        async with database.reader(fresh=fresh) as conn:
            row, is_public = await posts.find(conn, post_id)
            (shown,) = await posts.show(conn, [row])
        if not is_public and not (
            viewer and await access.controls(viewer.id, row["author_profile_id"])
        ):
            raise not_found()
        return JSONResponse(shown)

    @app.delete("/v1/posts/{post_id}")
    async def delete_post(post_id: UUID, user: SignedIn, acting: Acting) -> Response:
        await access.act(user.id, acting)
        async with database.transaction() as conn:
            await enter(conn, acting)
            await posts.delete(conn, acting, post_id, user.id)
        return Response(status_code=done)

    @app.post("/v1/posts/{post_id}/complete")
    async def complete_post(post_id: UUID, user: SignedIn, acting: Acting) -> JSONResponse:
        await access.act(user.id, acting)
        async with database.transaction() as conn:
            await enter(conn, acting)
            return JSONResponse(await posts.complete(conn, user.id, acting, post_id), 202)

    # --- Follows ---

    @app.get("/v1/follows")
    async def list_following(
        user: SignedIn,
        acting: Acting,
        fresh: Fresh,
        target_type: FollowType | None = None,
        cursor: Cursor = None,
        limit: Limit = 20,
    ) -> JSONResponse:
        await access.act(user.id, acting)
        async with database.reader(fresh=fresh) as conn:
            found = await follows.following(conn, acting, target_type, cursor, limit)
            return JSONResponse(follows.show(*found))

    @app.put("/v1/follows/{target_type}/{target_id}")
    async def follow(
        target_type: FollowType, target_id: UUID, user: SignedIn, acting: Acting
    ) -> Response:
        if target_id == acting:
            raise Problem(400, "invalid", "A profile cannot follow itself")
        await access.follow(user.id, acting, target_type, target_id)
        async with database.transaction() as conn:
            await follows.follow(conn, user.id, acting, target_type, target_id)
        return Response(status_code=done)

    @app.delete("/v1/follows/{target_type}/{target_id}")
    async def unfollow(
        target_type: FollowType, target_id: UUID, user: SignedIn, acting: Acting
    ) -> Response:
        await access.act(user.id, acting)
        async with database.transaction() as conn:
            await follows.unfollow(conn, user.id, acting, target_type, target_id)
        return Response(status_code=done)

    # --- Likes ---

    @app.put("/v1/likes/{target_type}/{target_id}")
    async def like(
        target_type: ReactType, target_id: UUID, user: SignedIn, acting: Acting
    ) -> Response:
        await access.react(user.id, acting, target_type, target_id)
        async with database.transaction() as conn:
            await likes.like(conn, acting, target_type, target_id)
        return Response(status_code=done)

    @app.delete("/v1/likes/{target_type}/{target_id}")
    async def unlike(
        target_type: ReactType, target_id: UUID, user: SignedIn, acting: Acting
    ) -> Response:
        await access.act(user.id, acting)
        async with database.transaction() as conn:
            await likes.unlike(conn, acting, target_type, target_id)
        return Response(status_code=done)

    # --- Comments ---

    @app.get("/v1/comments")
    async def list_comments(
        target_type: ReactType,
        target_id: UUID,
        fresh: Fresh,
        cursor: Cursor = None,
        limit: Limit = 20,
    ) -> JSONResponse:
        async with database.reader(fresh=fresh) as conn:
            return JSONResponse(await comments.list_on(conn, target_type, target_id, cursor, limit))

    @app.post("/v1/comments")
    async def add_comment(user: SignedIn, acting: Acting, body: AddComment) -> JSONResponse:
        await access.react(user.id, acting, body.target_type, body.target_id)
        async with database.transaction() as conn:
            return JSONResponse(await comments.add(conn, user.id, acting, body), 201)

    @app.delete("/v1/comments/{comment_id}")
    async def delete_comment(comment_id: UUID, user: SignedIn, acting: Acting) -> Response:
        await access.act(user.id, acting)
        async with database.transaction() as conn:
            await comments.delete(conn, user.id, acting, comment_id)
        return Response(status_code=done)

    # --- Counts ---

    @app.get("/v1/engagement")
    async def get_engagement(
        target: Annotated[list[Seen], Query(min_length=1, max_length=50)],
        viewer: Viewer,
        fresh: Fresh,
        acting: MaybeActing = None,
    ) -> JSONResponse:
        if acting and viewer is None:
            raise forbidden()
        if acting and viewer and not await access.may_view(viewer.id, acting):
            acting = None
        wanted = [(kind, UUID(found)) for kind, _, found in (t.partition(":") for t in target)]
        async with database.reader(fresh=fresh) as conn:
            rows = await engagement(conn, wanted, acting)
        items: list[dict[str, Any]] = [
            {
                "target": asked,
                "like_count": row["likes"],
                "comment_count": row["comments"],
                "follower_count": row["followers"],
                "liked": row["liked"],
                "followed": row["followed"],
            }
            for asked, row in zip(target, rows, strict=True)
        ]
        return JSONResponse({"items": items})

    moderation_api.add(app, database, verifier, access, moderators)
    return app
