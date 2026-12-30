"""The REST API in contracts/openapi/opportunity.yaml."""

from typing import Annotated, Literal
from uuid import UUID

from fastapi import Depends, FastAPI, Header, Query
from fastapi.responses import JSONResponse
from frikkinwave_service.database import Database
from frikkinwave_service.http import Problem, create_app, invalid, recently_wrote, signed_in
from frikkinwave_service.storage import Storage
from frikkinwave_service.tokens import TokenVerifier, User

from opportunity_service import applications, jams, opportunities, pdfs
from opportunity_service.access import AUTHORS, MUSICIAN, Access, enter, not_found
from opportunity_service.models import (
    Apply,
    CreateOpportunity,
    SendJamInvite,
    StartPdfUpload,
    UpdateOpportunity,
)

Fresh = Annotated[bool, Depends(recently_wrote)]
Acting = Annotated[UUID, Header(alias="X-Acting-Profile-Id")]
Cursor = Annotated[str | None, Query(max_length=200)]
Limit = Annotated[int, Query(ge=1, le=100)]


def create(
    database: Database, verifier: TokenVerifier, access: Access, storage: Storage | None
) -> FastAPI:
    app = create_app("opportunity")
    SignedIn = Annotated[User, Depends(signed_in(verifier))]  # noqa: N806 - a type

    # --- Auditions and jams ---

    @app.get("/v1/opportunities")
    async def list_opportunities(
        author_profile_id: UUID,
        fresh: Fresh,
        state: Literal["open", "closed"] = "open",
        cursor: Cursor = None,
        limit: Limit = 20,
    ) -> JSONResponse:
        async with database.reader(fresh=fresh) as conn:
            return JSONResponse(
                await opportunities.list_by(
                    conn, author_profile_id, is_open=state == "open", cursor=cursor, limit=limit
                )
            )

    @app.post("/v1/opportunities")
    async def post_opportunity(
        user: SignedIn, acting: Acting, body: CreateOpportunity
    ) -> JSONResponse:
        await access.act(user.id, acting, AUTHORS[body.type])
        async with database.transaction() as conn:
            earlier = await opportunities.already_posted(conn, acting, body.client_request_id)
        if earlier:
            return JSONResponse(earlier, 201)
        await access.jampad(body.jampad_id)
        async with database.transaction() as conn:
            await enter(conn, acting)
            return JSONResponse(await opportunities.create(conn, user.id, acting, body), 201)

    @app.get("/v1/opportunities/{opportunity_id}")
    async def get_opportunity(opportunity_id: UUID, fresh: Fresh) -> JSONResponse:
        async with database.reader(fresh=fresh) as conn:
            return JSONResponse(opportunities.show(await opportunities.find(conn, opportunity_id)))

    @app.patch("/v1/opportunities/{opportunity_id}")
    async def update_opportunity(
        opportunity_id: UUID, user: SignedIn, acting: Acting, body: UpdateOpportunity
    ) -> JSONResponse:
        await access.act(user.id, acting)
        await access.jampad(body.jampad_id)
        async with database.transaction() as conn:
            await enter(conn, acting)
            return JSONResponse(
                await opportunities.update(conn, user.id, acting, opportunity_id, body)
            )

    @app.post("/v1/opportunities/{opportunity_id}/close")
    async def close_opportunity(
        opportunity_id: UUID, user: SignedIn, acting: Acting
    ) -> JSONResponse:
        await access.act(user.id, acting)
        async with database.transaction() as conn:
            await enter(conn, acting)
            return JSONResponse(await opportunities.close(conn, user.id, acting, opportunity_id))

    # --- Applications. Private, so always read from the primary. ---

    @app.get("/v1/opportunities/{opportunity_id}/applications")
    async def list_received(
        opportunity_id: UUID,
        user: SignedIn,
        acting: Acting,
        status: Literal["applied", "shortlisted", "selected", "rejected", "withdrawn", "cancelled"]
        | None = None,
        cursor: Cursor = None,
        limit: Limit = 20,
    ) -> JSONResponse:
        await access.act(user.id, acting)
        async with database.transaction() as conn:
            return JSONResponse(
                await applications.received(conn, acting, opportunity_id, status, cursor, limit)
            )

    @app.post("/v1/opportunities/{opportunity_id}/applications")
    async def apply(
        opportunity_id: UUID, user: SignedIn, acting: Acting, body: Apply
    ) -> JSONResponse:
        async with database.transaction() as conn:
            author = (await opportunities.find(conn, opportunity_id))["author_id"]
        await access.apply(user.id, acting, author)
        async with database.transaction() as conn:
            return JSONResponse(
                await applications.apply(conn, user.id, acting, author, opportunity_id, body), 201
            )

    @app.get("/v1/applications")
    async def list_sent(
        user: SignedIn, acting: Acting, cursor: Cursor = None, limit: Limit = 20
    ) -> JSONResponse:
        await access.act(user.id, acting, MUSICIAN)
        async with database.transaction() as conn:
            return JSONResponse(await applications.sent_by(conn, acting, cursor, limit))

    @app.get("/v1/applications/{application_id}")
    async def get_application(application_id: UUID, user: SignedIn, acting: Acting) -> JSONResponse:
        await access.act(user.id, acting, refusal=not_found)
        async with database.transaction() as conn:
            return JSONResponse(await applications.get(conn, acting, application_id))

    @app.post("/v1/applications/{application_id}/{decision}")
    async def decide(
        application_id: UUID,
        decision: Literal["shortlist", "select", "reject", "withdraw"],
        user: SignedIn,
        acting: Acting,
    ) -> JSONResponse:
        await access.act(user.id, acting, refusal=not_found)
        async with database.transaction() as conn:
            return JSONResponse(
                await applications.decide(conn, user.id, acting, application_id, decision)
            )

    # --- PDFs ---

    def _storage() -> Storage:
        if storage is None:
            raise Problem(503, "try_again", "Uploads are not set up here")
        return storage

    @app.post("/v1/pdf-uploads")
    async def start_pdf(user: SignedIn, acting: Acting, body: StartPdfUpload) -> JSONResponse:
        await access.act(user.id, acting, MUSICIAN)
        async with database.transaction() as conn:
            await enter(conn, acting)
            return JSONResponse(await pdfs.start(conn, _storage(), acting, body), 201)

    @app.get("/v1/pdf-uploads/{upload_id}")
    async def get_pdf(upload_id: UUID, user: SignedIn, acting: Acting) -> JSONResponse:
        await access.act(user.id, acting, refusal=not_found)
        async with database.transaction() as conn:
            return JSONResponse(pdfs.show(await pdfs.find(conn, acting, upload_id)))

    @app.post("/v1/pdf-uploads/{upload_id}/complete")
    async def complete_pdf(upload_id: UUID, user: SignedIn, acting: Acting) -> JSONResponse:
        await access.act(user.id, acting, refusal=not_found)
        async with database.transaction() as conn:
            await enter(conn, acting, refusal=not_found)
            return JSONResponse(await pdfs.complete(conn, user.id, acting, upload_id), 202)

    @app.get("/v1/attachments/{attachment_id}/download")
    async def download(attachment_id: UUID, user: SignedIn, acting: Acting) -> JSONResponse:
        await access.act(user.id, acting, refusal=not_found)
        async with database.transaction() as conn:
            link = await pdfs.download(conn, _storage(), acting, attachment_id)
        return JSONResponse(link, headers={"Cache-Control": "no-store"})

    # --- Jam invites ---

    @app.get("/v1/jam-invites")
    async def list_invites(
        user: SignedIn,
        acting: Acting,
        box: Literal["incoming", "outgoing"],
        cursor: Cursor = None,
        limit: Limit = 20,
    ) -> JSONResponse:
        await access.act(user.id, acting, MUSICIAN)
        async with database.transaction() as conn:
            return JSONResponse(
                await jams.list_box(
                    conn, acting, incoming=box == "incoming", cursor=cursor, limit=limit
                )
            )

    @app.post("/v1/jam-invites")
    async def send_invite(user: SignedIn, acting: Acting, body: SendJamInvite) -> JSONResponse:
        if body.invitee_profile_id == acting:
            raise invalid("invitee_profile_id", "is you")
        await access.invite(user.id, acting, body.invitee_profile_id)
        await access.jampad(body.jampad_id)
        async with database.transaction() as conn:
            return JSONResponse(await jams.send(conn, user.id, acting, body), 201)

    @app.post("/v1/jam-invites/{invite_id}/{answer}")
    async def answer_invite(
        invite_id: UUID,
        answer: Literal["accept", "reject", "withdraw"],
        user: SignedIn,
        acting: Acting,
    ) -> JSONResponse:
        await access.act(user.id, acting, refusal=not_found)
        async with database.transaction() as conn:
            return JSONResponse(await jams.answer(conn, user.id, acting, invite_id, answer))

    return app
