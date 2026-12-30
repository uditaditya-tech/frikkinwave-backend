"""One musician asking another to jam. A decline stays silent: to the inviter it looks
like an invite nobody has answered, which then expires.
"""

import uuid
from typing import Any
from uuid import UUID

from frikkinwave.events.v1.opportunity_pb2 import (
    JamInviteAccepted,
    JamInviteEnded,
    JamInviteSent,
    OpportunityEvent,
)
from frikkinwave_service.database import Connection, fetch_all, fetch_one
from frikkinwave_service.http import Problem
from frikkinwave_service.paging import after, page

from opportunity_service.access import enter, not_found, refuse_blocked
from opportunity_service.events import publish
from opportunity_service.models import SendJamInvite


def show(row: dict[str, Any], viewer: UUID) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "inviter_profile_id": str(row["inviter_id"]),
        "invitee_profile_id": str(row["invitee_id"]),
        "jampad_id": str(row["jampad_id"]) if row["jampad_id"] else None,
        "message": row["message"],
        "status": _status(row, viewer),
        "created_at": row["created_at"].isoformat(),
        "expires_at": row["expires_at"].isoformat(),
    }


def _status(row: dict[str, Any], viewer: UUID) -> str:
    status = str(row["status"])
    if status == "rejected" and row["inviter_id"] == viewer:
        status = "pending"
    # Nothing closes an invite when its time is over, so nobody has to run a job.
    return "expired" if status == "pending" and row["has_expired"] else status


async def send(conn: Connection, user: UUID, inviter: UUID, body: SendJamInvite) -> dict[str, Any]:
    invitee = body.invitee_profile_id
    await enter(conn, inviter, invitee)
    await refuse_blocked(conn, inviter, invitee)
    await conn.execute(
        """UPDATE jam_invites SET status = 'expired'
           WHERE status = 'pending' AND expires_at <= now()
             AND (inviter_id, invitee_id) IN ((%(a)s, %(b)s), (%(b)s, %(a)s))""",
        {"a": inviter, "b": invitee},
    )
    row = None
    if not await _was_declined(conn, inviter, invitee):
        row = await fetch_one(
            conn,
            """INSERT INTO jam_invites (id, inviter_id, invitee_id, jampad_id, message)
               VALUES (%(id)s, %(inviter)s, %(invitee)s, %(jampad)s, %(message)s)
               ON CONFLICT DO NOTHING
               RETURNING id, inviter_id, invitee_id, jampad_id, message, status, created_at,
                         expires_at, false AS has_expired""",
            id=uuid.uuid4(),
            inviter=inviter,
            invitee=invitee,
            jampad=body.jampad_id,
            message=body.message,
        )
    if row is None:
        raise Problem(409, "already_pending", "There is an open invite between you two")
    fact = JamInviteSent(
        invite_id=str(row["id"]), inviter_profile_id=str(inviter), invitee_profile_id=str(invitee)
    )
    await publish(conn, row["id"], OpportunityEvent(jam_invite_sent=fact), user)
    return show(row, inviter)


async def _was_declined(conn: Connection, inviter: UUID, invitee: UUID) -> bool:
    """Then the inviter still sees it as open, and must get the matching answer."""
    row = await fetch_one(
        conn,
        """SELECT 1 FROM jam_invites
           WHERE inviter_id = %(inviter)s AND invitee_id = %(invitee)s
             AND status = 'rejected' AND expires_at > now()""",
        inviter=inviter,
        invitee=invitee,
    )
    return row is not None


async def list_box(
    conn: Connection, viewer: UUID, *, incoming: bool, cursor: str | None, limit: int
) -> dict[str, Any]:
    time, last = after(cursor)
    rows = await fetch_all(
        conn,
        """SELECT id, inviter_id, invitee_id, jampad_id, message, status, created_at, expires_at,
                  expires_at <= now() AS has_expired
           FROM jam_invites i
           WHERE ((%(incoming)s AND invitee_id = %(viewer)s)
                  OR (NOT %(incoming)s AND inviter_id = %(viewer)s))
             AND NOT EXISTS (
                 SELECT 1 FROM unavailable_profiles
                 WHERE profile_id = CASE WHEN %(incoming)s THEN i.inviter_id
                                         ELSE i.invitee_id END)
             AND (%(time)s::timestamptz IS NULL OR (created_at, id) < (%(time)s, %(last)s::uuid))
           ORDER BY created_at DESC, id DESC LIMIT %(limit)s""",
        incoming=incoming,
        viewer=viewer,
        time=time,
        last=last,
        limit=limit + 1,
    )
    rows, following = page(rows, limit, time="created_at", row_id="id")
    return {"items": [show(row, viewer) for row in rows], "next_cursor": following}


async def _find(
    conn: Connection, acting: UUID, invite_id: UUID, *, lock: bool = False
) -> dict[str, Any]:
    query = """SELECT id, inviter_id, invitee_id, jampad_id, message, status, created_at,
                      expires_at, expires_at <= now() AS has_expired
               FROM jam_invites WHERE id = %(id)s AND %(acting)s IN (inviter_id, invitee_id)"""
    row = await (
        fetch_one(conn, query + " FOR UPDATE", id=invite_id, acting=acting)
        if lock
        else fetch_one(conn, query, id=invite_id, acting=acting)
    )
    if row is None:
        raise not_found()
    return row


async def answer(
    conn: Connection, user: UUID, acting: UUID, invite_id: UUID, choice: str
) -> dict[str, Any]:
    row = await _find(conn, acting, invite_id)
    is_inviter = row["inviter_id"] == acting
    if is_inviter != (choice == "withdraw"):
        raise not_found()
    if is_inviter:
        await enter(conn, acting, refusal=not_found)
    else:
        await enter(conn, acting, row["inviter_id"], refusal=not_found)
    row = await _find(conn, acting, invite_id, lock=True)
    if is_inviter and row["status"] == "withdrawn":
        return show(row, acting)
    if _status(row, acting) != "pending":
        raise Problem(409, "not_pending", "This invite is no longer open")
    row["status"] = {"accept": "accepted", "reject": "rejected", "withdraw": "withdrawn"}[choice]
    if choice == "accept":
        await _save(conn, row)
        fact = JamInviteAccepted(
            invite_id=str(row["id"]),
            inviter_profile_id=str(row["inviter_id"]),
            invitee_profile_id=str(row["invitee_id"]),
        )
        await publish(conn, row["id"], OpportunityEvent(jam_invite_accepted=fact), user)
    else:
        await end(conn, row, row["status"], user)
    return show(row, acting)


async def _save(conn: Connection, row: dict[str, Any]) -> None:
    await conn.execute(
        """UPDATE jam_invites
           SET status = %(status)s,
               responded_at = CASE WHEN %(status)s IN ('accepted', 'rejected') THEN now() END
           WHERE id = %(id)s""",
        {"status": row["status"], "id": row["id"]},
    )


async def end(conn: Connection, row: dict[str, Any], status: str, user: UUID | None = None) -> None:
    """Expects the row to be locked."""
    await _save(conn, row | {"status": status})
    fact = JamInviteEnded(invite_id=str(row["id"]))
    await publish(conn, row["id"], OpportunityEvent(jam_invite_ended=fact), user)
