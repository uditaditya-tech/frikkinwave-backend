"""The REST API in contracts/openapi/moderation.yaml."""

from typing import Annotated, Literal
from uuid import UUID

from fastapi import Depends, FastAPI, Query, Response
from fastapi.responses import JSONResponse
from frikkinwave_service.database import Database
from frikkinwave_service.http import Problem, signed_in
from frikkinwave_service.tokens import TokenVerifier, User

from social_service import moderation, reports
from social_service.access import Access, not_found
from social_service.models import Decision, Report, Undo

Cursor = Annotated[str | None, Query(max_length=200)]
Limit = Annotated[int, Query(ge=1, le=100)]


def add(
    app: FastAPI,
    database: Database,
    verifier: TokenVerifier,
    access: Access,
    moderators: frozenset[UUID],
) -> None:
    check = signed_in(verifier)
    SignedIn = Annotated[User, Depends(check)]  # noqa: N806 - a type

    async def moderator(user: SignedIn) -> User:
        """Everybody else is told that there is nothing here."""
        if user.id not in moderators:
            raise not_found()
        return user

    Moderator = Annotated[User, Depends(moderator)]  # noqa: N806

    @app.post("/v1/reports")
    async def report(user: SignedIn, body: Report) -> Response:
        profile = await access.profile(body.target_id) if body.target_type == "profile" else None
        async with database.transaction() as conn:
            await reports.add(conn, user.id, body, profile)
        return Response(status_code=204)

    # Always from the primary: two moderators must not work from an old list.

    @app.get("/v1/moderation/cases")
    async def list_cases(
        _: Moderator,
        status: Literal["open", "closed"] = "open",
        cursor: Cursor = None,
        limit: Limit = 20,
    ) -> JSONResponse:
        async with database.transaction() as conn:
            return JSONResponse(await moderation.list_cases(conn, status, cursor, limit))

    @app.get("/v1/moderation/cases/{case_id}")
    async def get_case(case_id: UUID, _: Moderator) -> JSONResponse:
        async with database.transaction() as conn:
            case = await moderation.get_case(conn, case_id)
        controllers = await access.controllers(UUID(case["owner_profile_id"]))
        return JSONResponse(case | {"controllers": [str(user) for user in controllers]})

    @app.post("/v1/moderation/cases/{case_id}/decide")
    async def decide_case(case_id: UUID, user: Moderator, body: Decision) -> JSONResponse:
        if body.user_id:
            if body.user_id in moderators:
                raise Problem(409, "is_moderator", "A moderator cannot be banned here")
            async with database.transaction() as conn:
                owner = await moderation.owner_in(conn, case_id)
            if body.user_id not in await access.controllers(owner):
                raise Problem(409, "not_a_controller", "This user does not run the profile")
        async with database.transaction() as conn:
            return JSONResponse(await moderation.decide(conn, user.id, case_id, body))

    @app.get("/v1/moderation/actions")
    async def list_actions(_: Moderator, cursor: Cursor = None, limit: Limit = 20) -> JSONResponse:
        async with database.transaction() as conn:
            return JSONResponse(await moderation.list_actions(conn, cursor, limit))

    @app.post("/v1/moderation/actions/{action_id}/undo")
    async def undo_action(action_id: UUID, user: Moderator, body: Undo) -> JSONResponse:
        async with database.transaction() as conn:
            return JSONResponse(await moderation.undo(conn, user.id, action_id, body.note))
