"""The REST API in contracts/openapi/profile.yaml."""

from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import Depends, FastAPI, Header, Path, Query, Response
from fastapi.responses import JSONResponse
from frikkinwave_service.database import Database, fetch_all
from frikkinwave_service.http import (
    Problem,
    create_app,
    maybe_signed_in,
    recently_wrote,
    signed_in,
)
from frikkinwave_service.storage import Storage
from frikkinwave_service.tokens import TokenVerifier, User

from profile_service import avatars, blocks, members, profiles, requests, videos
from profile_service.models import (
    AcceptRequest,
    AddVideo,
    CreateProfile,
    CreateRequest,
    ImageUpload,
    RequestStatus,
    UpdateMember,
    UpdateProfile,
)

Fresh = Annotated[bool, Depends(recently_wrote)]
Acting = Annotated[UUID, Header(alias="X-Acting-Profile-Id")]
Cursor = Annotated[str | None, Query(max_length=200)]
Limit = Annotated[int, Query(ge=1, le=100)]


def not_pending() -> Problem:
    return Problem(409, "not_pending", "This was already answered, or has expired")


def create(database: Database, verifier: TokenVerifier, storage: Storage | None) -> FastAPI:
    app = create_app("profile")
    SignedIn = Annotated[User, Depends(signed_in(verifier))]  # noqa: N806 - a type
    Viewer = Annotated[User | None, Depends(maybe_signed_in(verifier))]  # noqa: N806

    def viewer_id(viewer: User | None) -> UUID | None:
        return viewer.id if viewer else None

    # --- Fixed lists ---

    async def catalog(rows: list[dict[str, Any]]) -> JSONResponse:
        return JSONResponse(
            {"items": [profiles.catalog_item(row) for row in rows]},
            headers={"Cache-Control": "public, max-age=3600"},
        )

    @app.get("/v1/instruments")
    async def list_instruments() -> JSONResponse:
        async with database.replica() as conn:
            return await catalog(
                await fetch_all(conn, "SELECT id, name FROM instruments ORDER BY name")
            )

    @app.get("/v1/genres")
    async def list_genres() -> JSONResponse:
        async with database.replica() as conn:
            return await catalog(await fetch_all(conn, "SELECT id, name FROM genres ORDER BY name"))

    # --- Profiles ---

    @app.get("/v1/me/profiles")
    async def list_my_profiles(user: SignedIn, fresh: Fresh) -> JSONResponse:
        async with database.reader(fresh=fresh) as conn:
            return JSONResponse({"items": await profiles.list_mine(conn, user.id)})

    @app.post("/v1/profiles")
    async def create_profile(user: SignedIn, body: CreateProfile) -> JSONResponse:
        async with database.transaction() as conn:
            made = await profiles.create(conn, user.id, body)
            return JSONResponse(await profiles.show(conn, made, user.id), 201)

    @app.get("/v1/profiles")
    async def list_profiles(
        profile_ids: Annotated[list[UUID], Query(alias="id", min_length=1, max_length=100)],
        fresh: Fresh,
    ) -> JSONResponse:
        wanted = list(dict.fromkeys(profile_ids))
        async with database.reader(fresh=fresh) as conn:
            found = await profiles.summaries(conn, wanted)
        return JSONResponse({"items": [found[one] for one in wanted if one in found]})

    @app.get("/v1/profiles/by-handle/{handle}")
    async def get_profile_by_handle(
        handle: Annotated[str, Path(max_length=100)], viewer: Viewer, fresh: Fresh
    ) -> JSONResponse:
        async with database.reader(fresh=fresh) as conn:
            found = await profiles.find_by_handle(conn, handle)
            return JSONResponse(await profiles.show(conn, found, viewer_id(viewer)))

    @app.get("/v1/profiles/{profile_id}")
    async def get_profile(profile_id: UUID, viewer: Viewer, fresh: Fresh) -> JSONResponse:
        async with database.reader(fresh=fresh) as conn:
            return JSONResponse(await profiles.show(conn, profile_id, viewer_id(viewer)))

    @app.patch("/v1/profiles/{profile_id}")
    async def update_profile(profile_id: UUID, user: SignedIn, body: UpdateProfile) -> JSONResponse:
        async with database.transaction() as conn:
            await profiles.update(conn, user.id, profile_id, body)
            return JSONResponse(await profiles.show(conn, profile_id, user.id))

    # --- Avatars ---

    @app.post("/v1/profiles/{profile_id}/avatar-uploads")
    async def start_avatar_upload(
        profile_id: UUID, user: SignedIn, body: ImageUpload
    ) -> JSONResponse:
        if storage is None:
            raise Problem(503, "try_again", "Uploads are not set up here")
        async with database.transaction() as conn:
            return JSONResponse(await avatars.start(conn, storage, user.id, profile_id, body), 201)

    @app.post("/v1/profiles/{profile_id}/avatar-uploads/{upload_id}/complete")
    async def complete_avatar_upload(profile_id: UUID, upload_id: UUID, user: SignedIn) -> Response:
        async with database.transaction() as conn:
            await avatars.complete(conn, user.id, profile_id, upload_id)
        return Response(status_code=202)

    # --- Videos ---

    @app.get("/v1/musicians/{profile_id}/videos")
    async def list_videos(
        profile_id: UUID, fresh: Fresh, cursor: Cursor = None, limit: Limit = 20
    ) -> JSONResponse:
        async with database.reader(fresh=fresh) as conn:
            return JSONResponse(await videos.list_videos(conn, profile_id, cursor, limit))

    @app.post("/v1/musicians/{profile_id}/videos")
    async def add_video(profile_id: UUID, user: SignedIn, body: AddVideo) -> JSONResponse:
        async with database.transaction() as conn:
            return JSONResponse(await videos.add(conn, user.id, profile_id, body), 201)

    @app.delete("/v1/musicians/{profile_id}/videos/{video_id}")
    async def remove_video(profile_id: UUID, video_id: UUID, user: SignedIn) -> Response:
        async with database.transaction() as conn:
            await videos.remove(conn, user.id, profile_id, video_id)
        return Response(status_code=204)

    # --- Band members ---

    @app.get("/v1/bands/{band_id}/members")
    async def list_band_members(
        band_id: UUID,
        viewer: Viewer,
        fresh: Fresh,
        state: Literal["active", "past"] = "active",
        cursor: Cursor = None,
        limit: Limit = 20,
    ) -> JSONResponse:
        async with database.reader(fresh=fresh) as conn:
            return JSONResponse(
                await members.list_members(conn, band_id, viewer_id(viewer), state, cursor, limit)
            )

    @app.patch("/v1/bands/{band_id}/members/{musician_id}")
    async def update_band_member(
        band_id: UUID, musician_id: UUID, user: SignedIn, body: UpdateMember
    ) -> JSONResponse:
        async with database.transaction() as conn:
            return JSONResponse(await members.update(conn, user.id, band_id, musician_id, body))

    @app.delete("/v1/bands/{band_id}/members/{musician_id}")
    async def end_band_membership(band_id: UUID, musician_id: UUID, user: SignedIn) -> Response:
        async with database.transaction() as conn:
            await members.end_by_user(conn, user.id, band_id, musician_id)
        return Response(status_code=204)

    # --- Membership requests. Private, so never read from a replica: it might not
    # know yet that an admin was removed.

    @app.get("/v1/membership-requests")
    async def list_membership_requests(
        user: SignedIn,
        acting: Acting,
        box: Literal["incoming", "outgoing"],
        status: RequestStatus | None = None,
        cursor: Cursor = None,
        limit: Limit = 20,
    ) -> JSONResponse:
        async with database.transaction() as conn:
            return JSONResponse(
                await requests.list_requests(
                    conn, user.id, acting, box=box, status=status, cursor=cursor, limit=limit
                )
            )

    @app.post("/v1/membership-requests")
    async def create_membership_request(
        user: SignedIn, acting: Acting, body: CreateRequest
    ) -> JSONResponse:
        async with database.transaction() as conn:
            request_id, is_new = await requests.create(conn, user.id, acting, body)
            return JSONResponse(await requests.show(conn, request_id), 201 if is_new else 200)

    @app.post("/v1/membership-requests/{request_id}/accept")
    async def accept_membership_request(
        request_id: UUID, user: SignedIn, acting: Acting, body: AcceptRequest
    ) -> JSONResponse:
        async with database.transaction() as conn:
            done = await requests.accept(
                conn, user.id, acting, request_id, share_to_feed=body.share_to_feed
            )
        if done is None:
            raise not_pending()
        return JSONResponse(done)

    @app.post("/v1/membership-requests/{request_id}/reject")
    async def reject_membership_request(
        request_id: UUID, user: SignedIn, acting: Acting
    ) -> JSONResponse:
        async with database.transaction() as conn:
            done = await requests.reject(conn, user.id, acting, request_id)
        if done is None:
            raise not_pending()
        return JSONResponse(done)

    @app.post("/v1/membership-requests/{request_id}/withdraw")
    async def withdraw_membership_request(
        request_id: UUID, user: SignedIn, acting: Acting
    ) -> JSONResponse:
        async with database.transaction() as conn:
            done = await requests.withdraw(conn, user.id, acting, request_id)
        if done is None:
            raise not_pending()
        return JSONResponse(done)

    # --- Blocks ---

    @app.get("/v1/blocks")
    async def list_blocks(
        user: SignedIn, acting: Acting, cursor: Cursor = None, limit: Limit = 20
    ) -> JSONResponse:
        async with database.transaction() as conn:
            return JSONResponse(await blocks.list_blocks(conn, user.id, acting, cursor, limit))

    @app.put("/v1/blocks/{profile_id}")
    async def block_profile(profile_id: UUID, user: SignedIn, acting: Acting) -> Response:
        async with database.transaction() as conn:
            await blocks.block(conn, user.id, acting, profile_id)
        return Response(status_code=204)

    @app.delete("/v1/blocks/{profile_id}")
    async def unblock_profile(profile_id: UUID, user: SignedIn, acting: Acting) -> Response:
        async with database.transaction() as conn:
            await blocks.unblock(conn, user.id, acting, profile_id)
        return Response(status_code=204)

    return app
