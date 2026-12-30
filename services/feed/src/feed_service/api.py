"""The REST API in contracts/openapi/feed.yaml."""

from typing import Annotated
from uuid import UUID

from fastapi import Depends, FastAPI, Header, Query
from fastapi.responses import JSONResponse
from frikkinwave_service.http import create_app, signed_in
from frikkinwave_service.tokens import TokenVerifier, User

from feed_service.asking import Asking
from feed_service.pages import Pages


def create(verifier: TokenVerifier, asking: Asking, pages: Pages) -> FastAPI:
    app = create_app("feed")

    @app.get("/v1/feed")
    async def get_feed(
        user: Annotated[User, Depends(signed_in(verifier))],
        acting: Annotated[UUID, Header(alias="X-Acting-Profile-Id")],
        cursor: Annotated[str | None, Query(max_length=200)] = None,
        limit: Annotated[int, Query(ge=1, le=50)] = 20,
    ) -> JSONResponse:
        await asking.check(user.id, acting)
        return JSONResponse(await pages.page(acting, cursor, limit))

    return app
