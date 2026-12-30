"""The REST API and the live stream in contracts/openapi/notification.yaml."""

from typing import Annotated, Any
from uuid import UUID

from fastapi import Depends, FastAPI, Header, Query, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from frikkinwave_service.database import Connection, Database, fetch_all, fetch_one
from frikkinwave_service.http import create_app, invalid, recently_wrote, signed_in
from frikkinwave_service.inputs import Input
from frikkinwave_service.tokens import TokenVerifier, User
from pydantic import Field

from notification_service.streams import Streams

LARGEST = 2**63 - 1
Seq = Annotated[int, Field(ge=1, le=LARGEST)]


class ReadSome(Input):
    seqs: Annotated[list[Seq], Field(min_length=1, max_length=100)]


class ReadUpTo(Input):
    up_to_seq: Seq


def create(verifier: TokenVerifier, database: Database, streams: Streams) -> FastAPI:
    app = create_app("notification")
    check = signed_in(verifier)

    @app.get("/v1/live")
    async def open_live_stream(
        user: Annotated[User, Depends(check)],
        last_event_id: Annotated[str | None, Header()] = None,
    ) -> StreamingResponse:
        streams.admit(user.id)
        return StreamingResponse(
            streams.follow(user.id, _number(last_event_id) or 0, user.expires_at),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    @app.get("/v1/notifications")
    async def list_notifications(
        request: Request,
        user: Annotated[User, Depends(check)],
        cursor: Annotated[str | None, Query(max_length=200)] = None,
        limit: Annotated[int, Query(ge=1, le=100)] = 20,
        min_seq: Annotated[int | None, Query(ge=1, le=LARGEST)] = None,
    ) -> JSONResponse:
        before = _number(cursor)
        if cursor is not None and before is None:
            raise invalid("cursor", "is not a next_cursor")
        async with database.reader(fresh=recently_wrote(request)) as conn:
            if min_seq is None or await _newest(conn, user.id) >= min_seq:
                return JSONResponse(await _list(conn, user.id, before, limit))
        # The replica has not received it yet.
        async with database.transaction() as conn:
            return JSONResponse(await _list(conn, user.id, before, limit))

    @app.post("/v1/notifications/read", status_code=204, response_class=Response)
    async def mark_read(user: Annotated[User, Depends(check)], body: ReadSome | ReadUpTo) -> None:
        async with database.transaction() as conn:
            if isinstance(body, ReadSome):
                await conn.execute(
                    """UPDATE notifications SET read_at = now()
                       WHERE user_id = %s AND seq = ANY(%s) AND read_at IS NULL""",
                    (user.id, body.seqs),
                )
            else:
                await conn.execute(
                    """UPDATE notifications SET read_at = now()
                       WHERE user_id = %s AND seq <= %s AND read_at IS NULL""",
                    (user.id, body.up_to_seq),
                )

    return app


def _number(text: str | None) -> int | None:
    """A browser may send anything here."""
    if text and text.isascii() and text.isdigit() and len(text) < 20 and int(text) <= LARGEST:
        return int(text)
    return None


async def _newest(conn: Connection, user: UUID) -> int:
    row = await fetch_one(
        conn, "SELECT last_seq FROM recipients WHERE user_id = %(user)s", user=user
    )
    return int(row["last_seq"]) if row else 0


async def _list(conn: Connection, user: UUID, before: int | None, limit: int) -> dict[str, Any]:
    rows = await fetch_all(
        conn,
        """SELECT n.seq, n.type, n.profile_id, n.actor_profile_id, n.subject_type, n.subject_id,
                  n.payload, n.created_at, n.read_at, k.display_name
           FROM notifications n
           LEFT JOIN known_profiles k
             ON k.profile_id = n.actor_profile_id AND k.status IN ('active', 'inactive')
           WHERE n.user_id = %(user)s AND (%(before)s::bigint IS NULL OR n.seq < %(before)s)
           ORDER BY n.seq DESC LIMIT %(limit)s""",
        user=user,
        before=before,
        limit=limit + 1,
    )
    unread = await fetch_one(
        conn,
        """SELECT count(*) AS count FROM (
               SELECT 1 FROM notifications WHERE user_id = %(user)s AND read_at IS NULL
               LIMIT 100) AS newest""",
        user=user,
    )
    assert unread is not None  # noqa: S101 - a count always has a row
    shown = rows[:limit]
    return {
        "items": [_show(row) for row in shown],
        "next_cursor": str(shown[-1]["seq"]) if len(rows) > limit else None,
        "unread_count": unread["count"],
    }


def _show(row: dict[str, Any]) -> dict[str, Any]:
    actor = None
    if row["display_name"] is not None:
        actor = {"profile_id": str(row["actor_profile_id"]), "display_name": row["display_name"]}
    return {
        "seq": row["seq"],
        "type": row["type"],
        "profile_id": str(row["profile_id"]),
        "actor": actor,
        "subject_type": row["subject_type"],
        "subject_id": str(row["subject_id"]),
        "payload": row["payload"],
        "read": row["read_at"] is not None,
        "created_at": row["created_at"].isoformat(),
    }
