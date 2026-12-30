import asyncio
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated

import psycopg
import pytest
from fastapi import Depends, FastAPI
from frikkinwave_service.http import HttpServer, Problem, create_app, signed_in
from frikkinwave_service.tokens import User
from pydantic import BaseModel, Field

from tests.service.conftest import ask, free_port
from tests.service.test_tokens import CSRF, USER, Auth, token, verifier

pytestmark = pytest.mark.anyio
SIGNED_IN = {"Cookie": f"access_token={token()}"}


class Body(BaseModel):
    name: str = Field(max_length=5)


def app() -> FastAPI:
    made = create_app("test")
    user_needed = signed_in(verifier(Auth()))

    @made.get("/me")
    async def me(user: Annotated[User, Depends(user_needed)]) -> uuid.UUID:
        return user.id

    @made.post("/me")
    async def change(user: Annotated[User, Depends(user_needed)], body: Body) -> str:
        return f"{user.id} {body.name}"

    @made.get("/fail/{how}")
    async def fail(how: str) -> None:
        raise {
            "problem": Problem(409, "handle_taken", "That handle is taken"),
            "database": psycopg.OperationalError("secret host"),
            "bug": RuntimeError("secret value"),
        }[how]

    return made


@asynccontextmanager
async def serving() -> AsyncIterator[int]:
    port, stop = free_port(), asyncio.Event()
    server = HttpServer(app(), port=port, host="127.0.0.1")
    task = asyncio.create_task(server.run(stop))
    await server.started.wait()
    try:
        yield port
    finally:
        stop.set()
        await task


async def test_reads_need_a_token_and_writes_also_need_the_csrf_header() -> None:
    async with serving() as port:
        refused = await ask(port, "/me")
        assert (refused.status, refused.code) == (401, "sign_in_required")
        assert refused.headers["content-type"] == "application/problem+json"
        assert (await ask(port, "/me", headers=SIGNED_IN)).text == f'"{USER}"'

        write = {"method": "POST", "body": '{"name": "ok"}'}
        json_type = SIGNED_IN | {"Content-Type": "application/json"}
        for wrong in ({}, {"X-CSRF-Token": "guess"}):
            answer = await ask(port, "/me", headers=json_type | wrong, **write)
            assert (answer.status, answer.code) == (403, "csrf_failed")
        good = json_type | {"X-CSRF-Token": CSRF}
        written = await ask(port, "/me", headers=good, **write)
        assert written.status == 200
        assert "recent_write=1; Max-Age=5" in written.set_cookies[0]

        invalid = await ask(
            port, "/me", method="POST", headers=good, body='{"name": "too private"}'
        )
        assert (invalid.status, invalid.code) == (400, "invalid")
        assert '"field":"name"' in invalid.text
        assert "too private" not in invalid.text


async def test_failures_become_problems_without_details() -> None:
    async with serving() as port:
        for path, status, code in (
            ("/fail/problem", 409, "handle_taken"),
            ("/fail/database", 503, "try_again"),
            ("/fail/bug", 500, "internal"),
            ("/nothing", 404, "not_found"),
        ):
            answer = await ask(port, path)
            assert (answer.status, answer.code) == (status, code)
            assert "secret" not in answer.text
        assert (await ask(port, "/fail/database")).headers["retry-after"] == "1"
