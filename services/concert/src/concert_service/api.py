"""The REST API in contracts/openapi/concert.yaml."""

from typing import Annotated, Literal
from uuid import UUID

from fastapi import Depends, FastAPI, Header, Query, Response
from fastapi.responses import JSONResponse
from frikkinwave_service.database import Database
from frikkinwave_service.http import create_app, invalid, recently_wrote, signed_in
from frikkinwave_service.tokens import TokenVerifier, User

from concert_service import concerts
from concert_service.access import Access, enter
from concert_service.models import CreateConcert, UpdateConcert

Fresh = Annotated[bool, Depends(recently_wrote)]
Acting = Annotated[UUID, Header(alias="X-Acting-Profile-Id")]
Cursor = Annotated[str | None, Query(max_length=200)]
Limit = Annotated[int, Query(ge=1, le=100)]


def create(database: Database, verifier: TokenVerifier, access: Access) -> FastAPI:
    app = create_app("concert")
    SignedIn = Annotated[User, Depends(signed_in(verifier))]  # noqa: N806 - a type

    @app.get("/v1/concerts")
    async def list_concerts(
        fresh: Fresh,
        venue_id: UUID | None = None,
        band_id: UUID | None = None,
        when: Literal["upcoming", "past"] = "upcoming",
        cursor: Cursor = None,
        limit: Limit = 20,
    ) -> JSONResponse:
        if (venue_id is None) == (band_id is None):
            raise invalid("venue_id", "send exactly one of venue_id and band_id")
        async with database.reader(fresh=fresh) as conn:
            return JSONResponse(
                await concerts.list_by(
                    conn,
                    venue=venue_id,
                    band=band_id,
                    upcoming=when == "upcoming",
                    cursor=cursor,
                    limit=limit,
                )
            )

    @app.post("/v1/concerts")
    async def create_concert(user: SignedIn, acting: Acting, body: CreateConcert) -> JSONResponse:
        await access.act_as_venue(user.id, acting)
        async with database.transaction() as conn:
            earlier = await concerts.already_created(conn, acting, body.client_request_id)
        if earlier:
            return JSONResponse(earlier, 201)
        await access.may_play(acting, body.performer_band_ids)
        async with database.transaction() as conn:
            await enter(conn, acting, body.performer_band_ids)
            return JSONResponse(await concerts.create(conn, user.id, acting, body), 201)

    @app.get("/v1/concerts/{concert_id}")
    async def get_concert(concert_id: UUID, fresh: Fresh) -> JSONResponse:
        async with database.reader(fresh=fresh) as conn:
            return JSONResponse(
                await concerts.show_one(conn, await concerts.find(conn, concert_id))
            )

    @app.patch("/v1/concerts/{concert_id}")
    async def update_concert(
        concert_id: UUID, user: SignedIn, acting: Acting, body: UpdateConcert
    ) -> JSONResponse:
        await access.act_as_venue(user.id, acting)
        async with database.transaction() as conn:
            _, added = await concerts.new_bands(conn, acting, concert_id, body)
        await access.may_play(acting, added)
        async with database.transaction() as conn:
            await enter(conn, acting, added)
            return JSONResponse(await concerts.update(conn, user.id, acting, concert_id, body))

    @app.post("/v1/concerts/{concert_id}/cancel")
    async def cancel_concert(concert_id: UUID, user: SignedIn, acting: Acting) -> JSONResponse:
        await access.act_as_venue(user.id, acting)
        async with database.transaction() as conn:
            await enter(conn, acting)
            return JSONResponse(await concerts.cancel(conn, user.id, acting, concert_id))

    @app.post("/v1/concerts/{concert_id}/withdraw")
    async def withdraw(concert_id: UUID, user: SignedIn, acting: Acting) -> Response:
        await access.act_as_band(user.id, acting)
        async with database.transaction() as conn:
            await enter(conn, acting)
            await concerts.withdraw(conn, user.id, acting, concert_id)
        return Response(status_code=204)

    return app
