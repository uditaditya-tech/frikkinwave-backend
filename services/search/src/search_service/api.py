"""The REST API in contracts/openapi/search.yaml."""

from typing import Annotated, Literal
from uuid import UUID

from fastapi import Depends, FastAPI, Header, Query
from fastapi.responses import JSONResponse
from frikkinwave_service.http import create_app, signed_in
from frikkinwave_service.tokens import TokenVerifier, User

from search_service.asking import Asking
from search_service.pages import Pages
from search_service.searching import Asked

Kind = Literal["musician", "band", "jampad", "venue", "post", "concert", "audition", "jam", "news"]
Few = Annotated[list[UUID], Query(max_length=5)]


def create(verifier: TokenVerifier, asking: Asking, pages: Pages) -> FastAPI:
    app = create_app("search")
    SignedIn = Annotated[User, Depends(signed_in(verifier))]  # noqa: N806 - a type
    Acting = Annotated[UUID, Header(alias="X-Acting-Profile-Id")]  # noqa: N806

    @app.get("/v1/search")
    async def search(
        user: SignedIn,
        acting: Acting,
        q: Annotated[str, Query(min_length=1, max_length=200, pattern=r"\S")],
        kind: Annotated[list[Kind], Query()] = [],  # noqa: B006 - FastAPI copies it
        instrument_id: Few = [],  # noqa: B006
        genre_id: Few = [],  # noqa: B006
        city: Annotated[str | None, Query(max_length=100)] = None,
        country: Annotated[str | None, Query(pattern="^[A-Z]{2}$")] = None,
        cursor: Annotated[str | None, Query(max_length=200)] = None,
        limit: Annotated[int, Query(ge=1, le=100)] = 20,
    ) -> JSONResponse:
        await asking.not_too_often(user.id)
        await asking.check(user.id, acting)
        asked = Asked(
            sorted(set(kind)), instrument_id, genre_id, (city or "").strip() or None, country
        )
        return JSONResponse(await pages.page(acting, q, asked, cursor, limit))

    @app.get("/v1/search/similar-posts")
    async def find_similar_posts(
        user: SignedIn,
        acting: Acting,
        post_id: UUID,
        limit: Annotated[int, Query(ge=1, le=20)] = 10,
    ) -> JSONResponse:
        await asking.check(user.id, acting)
        return JSONResponse(await pages.similar(acting, post_id, limit))

    return app
