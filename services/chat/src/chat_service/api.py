"""The REST API and the socket in contracts/openapi/chat.yaml.

Every read goes to the primary. A browser that catches up must not be told by a replica
that there is nothing new.
"""

from typing import Annotated, Literal
from uuid import UUID

from fastapi import Depends, FastAPI, Header, Path, Query, Response, WebSocket
from fastapi.responses import JSONResponse
from frikkinwave_service.database import Database
from frikkinwave_service.errors import Unavailable
from frikkinwave_service.http import Problem, create_app, invalid, problem_response, signed_in
from frikkinwave_service.live import Publisher
from frikkinwave_service.tokens import InvalidToken, TokenVerifier, User
from starlette.background import BackgroundTask

from chat_service import conversations, messages
from chat_service.access import Access
from chat_service.frames import Frames
from chat_service.models import NewMessage, Read, Seq
from chat_service.sockets import Sockets
from chat_service.talking import Talking

Acting = Annotated[UUID, Header(alias="X-Acting-Profile-Id")]
Limit = Annotated[int, Query(ge=1, le=100)]


def create(
    database: Database,
    verifier: TokenVerifier,
    access: Access,
    live: Publisher,
    sockets: Sockets,
    *,
    web_url: str,
) -> FastAPI:
    app = create_app("chat")
    SignedIn = Annotated[User, Depends(signed_in(verifier))]  # noqa: N806 - a type
    talking = Talking(database, access, live)
    frames = Frames(talking)

    @app.websocket("/v1/chat/socket")
    async def open_chat_socket(web: WebSocket) -> None:
        try:
            # Browsers send cookies with sockets that any website opens.
            if web.headers.get("origin") != web_url:
                raise Problem(403, "forbidden", "Not from this website")
            user = await verifier.verify(web.cookies.get("access_token", ""))
            sockets.admit(user.id)
        except InvalidToken:
            refusal = problem_response(401, "sign_in_required", "Sign in first")
        except Unavailable:
            refusal = problem_response(503, "try_again", "Try again soon")
        except Problem as problem:
            refusal = problem_response(
                problem.status, problem.code, problem.title, headers=problem.headers
            )
        else:
            await sockets.serve(web, user.id, user.expires_at, frames.handle)
            return
        await web.send_denial_response(refusal)

    @app.get("/v1/conversations")
    async def list_conversations(
        user: SignedIn,
        acting: Acting,
        box: Literal["inbox", "requests"] = "inbox",
        cursor: Annotated[str | None, Query(max_length=200)] = None,
        limit: Limit = 20,
    ) -> JSONResponse:
        await access.act(user.id, acting)
        async with database.transaction() as conn:
            rows, following = await conversations.list_box(
                conn, user.id, acting, box, cursor, limit
            )
        items = await conversations.show(access, live, user.id, acting, rows)
        return JSONResponse({"items": items, "next_cursor": following})

    @app.post("/v1/messages")
    async def send_message(user: SignedIn, acting: Acting, body: NewMessage) -> JSONResponse:
        message, deliver = await talking.send(
            user.id, acting, body.to_profile_id, body.client_message_id, body.body
        )
        return JSONResponse(message, 201, background=BackgroundTask(deliver))

    @app.get("/v1/conversations/{conversation_id}/messages")
    async def list_messages(
        conversation_id: UUID,
        user: SignedIn,
        acting: Acting,
        before_seq: Annotated[Seq | None, Query()] = None,
        after_seq: Annotated[int | None, Query(ge=0, le=2**63 - 1)] = None,
        limit: Limit = 20,
    ) -> JSONResponse:
        if before_seq is not None and after_seq is not None:
            raise invalid("after_seq", "cannot be combined with before_seq")
        await access.act(user.id, acting)
        async with database.transaction() as conn:
            found = await messages.list_some(
                conn,
                user.id,
                acting,
                conversation_id,
                before=before_seq,
                after=after_seq,
                limit=limit,
            )
        return JSONResponse(found)

    @app.delete("/v1/conversations/{conversation_id}/messages/{seq}")
    async def delete_message(
        conversation_id: UUID, seq: Annotated[Seq, Path()], user: SignedIn, acting: Acting
    ) -> Response:
        deliver = await talking.delete(user.id, acting, conversation_id, seq)
        return Response(status_code=204, background=BackgroundTask(deliver))

    @app.put("/v1/conversations/{conversation_id}/read")
    async def mark_read(
        conversation_id: UUID, user: SignedIn, acting: Acting, body: Read
    ) -> Response:
        await talking.read(user.id, acting, conversation_id, body.seq)
        return Response(status_code=204)

    @app.post("/v1/conversations/{conversation_id}/{answer}")
    async def answer_conversation(
        conversation_id: UUID,
        answer: Literal["accept", "decline"],
        user: SignedIn,
        acting: Acting,
    ) -> JSONResponse:
        await access.act(user.id, acting)
        async with database.transaction() as conn:
            row = await conversations.answer(
                conn, user.id, acting, conversation_id, accept=answer == "accept"
            )
        (shown,) = await conversations.show(access, live, user.id, acting, [row])
        return JSONResponse(shown)

    return app
