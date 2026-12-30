"""Invites, requests to join, and listing past members. Nobody ends up in a band, or
in its history, without agreeing to it.
"""

import uuid
from collections.abc import Sequence
from typing import Any
from uuid import UUID

from frikkinwave.events.v1.opportunity_pb2 import ApplicationSelected, OpportunityType
from frikkinwave.events.v1.profile_pb2 import (
    MembershipRequested,
    PastMemberListed,
    ProfileEvent,
)
from frikkinwave_service import paging
from frikkinwave_service.database import Connection, fetch_all, fetch_one
from frikkinwave_service.http import Problem, invalid

from profile_service import access, members
from profile_service.closing import expire, kind_number, publish_closed
from profile_service.events import publish
from profile_service.models import CreateRequest
from profile_service.profiles import summaries

# An invite and a request to join are the same question asked from two sides.
OPPOSITE = {"invite": "join_request", "join_request": "invite"}
# Who asks. The other side answers.
ASKED_BY = {"invite": "band", "past_member": "band", "join_request": "musician"}


def _conflict(code: str, title: str) -> Problem:
    return Problem(409, code, title)


async def _request(conn: Connection, request_id: UUID) -> dict[str, Any] | None:
    return await fetch_one(
        conn,
        """SELECT r.id, r.band_id, r.musician_id, r.kind, r.status, r.created_at, r.expires_at,
                  r.responded_at, r.past_joined_on, r.past_left_on,
                  p.owner_user_id AS user_id, r.expires_at <= now() AS is_late
           FROM membership_requests r JOIN profiles p ON p.id = r.musician_id
           WHERE r.id = %(id)s""",
        id=request_id,
    )


async def show(conn: Connection, request_id: UUID) -> dict[str, Any]:
    row = await _request(conn, request_id)
    assert row is not None  # noqa: S101
    (shown,) = await _show(conn, [row])
    return shown


async def _show(conn: Connection, rows: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    people = await summaries(
        conn, (row[side] for row in rows for side in ("band_id", "musician_id"))
    )

    def text(value: Any) -> str | None:
        return value.isoformat() if value else None

    return [
        {
            "id": str(row["id"]),
            "kind": row["kind"],
            "status": "expired" if row["status"] == "pending" and row["is_late"] else row["status"],
            "band": people[row["band_id"]],
            "musician": people[row["musician_id"]],
            "created_at": text(row["created_at"]),
            "expires_at": text(row["expires_at"]),
            "responded_at": text(row["responded_at"]),
            "past_joined_on": text(row["past_joined_on"]),
            "past_left_on": text(row["past_left_on"]),
        }
        for row in rows
        if row["band_id"] in people and row["musician_id"] in people
    ]


async def list_requests(
    conn: Connection,
    user_id: UUID,
    acting: UUID,
    *,
    box: str,
    status: str | None,
    cursor: str | None,
    limit: int,
) -> dict[str, Any]:
    kind = await access.require_acting(conn, user_id, acting)
    time, row_id = paging.after(cursor)
    asked = [k for k, side in ASKED_BY.items() if (side == kind) == (box == "outgoing")]
    rows = await fetch_all(
        conn,
        """SELECT * FROM (
               SELECT r.id, r.band_id, r.musician_id, r.kind, r.status, r.created_at, r.expires_at,
                  r.responded_at, r.past_joined_on, r.past_left_on,
                  r.expires_at <= now() AS is_late,
                      CASE WHEN r.status = 'pending' AND r.expires_at <= now() THEN 'expired'
                           ELSE r.status END AS shown_status
               FROM membership_requests r
               JOIN profiles b ON b.id = r.band_id AND b.status IN ('active', 'inactive')
               JOIN profiles m ON m.id = r.musician_id AND m.status IN ('active', 'inactive')
               WHERE (r.band_id = %(acting)s OR r.musician_id = %(acting)s)
                 AND r.kind = ANY(%(kinds)s)
           ) AS found
           WHERE (%(status)s::text IS NULL OR shown_status = %(status)s)
             AND (%(time)s::timestamptz IS NULL
                  OR (created_at, id) < (%(time)s, %(row_id)s::uuid))
           ORDER BY created_at DESC, id DESC LIMIT %(limit)s""",
        acting=acting,
        kinds=asked,
        status=status,
        time=time,
        row_id=row_id,
        limit=limit + 1,
    )
    rows, next_cursor = paging.page(rows, limit, time="created_at", row_id="id")
    return {"items": await _show(conn, rows), "next_cursor": next_cursor}


async def _lock_musician(conn: Connection, musician_id: UUID) -> UUID | None:
    """The musician's user, or None if hidden. Until we are done they cannot be hidden
    either, so nobody joins a band just after their account was banned.
    """
    row = await fetch_one(
        conn,
        """SELECT owner_user_id FROM profiles
           WHERE id = %(id)s AND type = 'musician' AND status = 'active' FOR SHARE""",
        id=musician_id,
    )
    return row["owner_user_id"] if row else None


async def _find_pending(
    conn: Connection, band_id: UUID, musician_id: UUID, kind: str
) -> dict[str, Any] | None:
    """Whatever holds the slot that this kind of request needs."""
    return await fetch_one(
        conn,
        """SELECT r.id, r.band_id, r.musician_id, r.kind, r.status, r.created_at, r.expires_at,
                  r.responded_at, r.past_joined_on, r.past_left_on,
                  p.owner_user_id AS user_id
           FROM membership_requests r JOIN profiles p ON p.id = r.musician_id
           WHERE r.band_id = %(band)s AND r.musician_id = %(musician)s AND r.status = 'pending'
             AND (r.kind = 'past_member') = %(is_past)s""",
        band=band_id,
        musician=musician_id,
        is_past=kind == "past_member",
    )


async def _is_member(conn: Connection, band_id: UUID, musician_id: UUID) -> bool:
    row = await fetch_one(
        conn,
        """SELECT 1 FROM band_members
           WHERE band_id = %(band)s AND musician_id = %(musician)s AND left_at IS NULL""",
        band=band_id,
        musician=musician_id,
    )
    return row is not None


async def create(
    conn: Connection, user_id: UUID, acting: UUID, body: CreateRequest
) -> tuple[UUID, bool]:
    """The request, and whether it is new. If not, it was the other side's and is now
    accepted.
    """
    if acting == body.target_profile_id:
        raise invalid("target_profile_id", "is the acting profile")
    await access.lock_bands(conn, acting, body.target_profile_id)
    side = ASKED_BY[body.kind]
    if await access.require_acting(conn, user_id, acting) != side:
        raise invalid("kind", f"must be sent by a {side}")
    target_type = await access.visible_type(conn, body.target_profile_id)
    if target_type != ("musician" if side == "band" else "band"):
        raise access.not_found()

    band_id, musician_id = (
        (acting, body.target_profile_id) if side == "band" else (body.target_profile_id, acting)
    )
    musician_user_id = await _lock_musician(conn, musician_id)
    if musician_user_id is None:
        raise access.not_found()
    if await access.is_blocked(conn, band_id, musician_id):
        raise _conflict("not_allowed", "This is not possible")  # and does not say why
    if body.kind != "past_member" and await _is_member(conn, band_id, musician_id):
        raise _conflict("already_member", "They are already in the band")

    await expire(conn, band_id, musician_id)
    if waiting := await _find_pending(conn, band_id, musician_id, body.kind):
        if waiting["kind"] == body.kind:
            raise _conflict("already_pending", "This was already asked")
        await _accept(conn, waiting, user_id, share_to_feed=body.share_to_feed)
        return waiting["id"], False
    if body.kind == "join_request":
        await _may_ask_to_join(conn, band_id, musician_id)
    return await _insert(conn, band_id, musician_id, musician_user_id, user_id, body), True


async def _may_ask_to_join(conn: Connection, band_id: UUID, musician_id: UUID) -> None:
    row = await fetch_one(
        conn,
        """SELECT b.accepts_join_requests AND p.status = 'active' AS is_open,
                  EXISTS (SELECT 1 FROM membership_requests
                          WHERE band_id = b.profile_id AND musician_id = %(musician)s
                            AND kind = 'join_request' AND status = 'rejected'
                            AND responded_at > now() - interval '30 days') AS too_soon
           FROM bands b JOIN profiles p ON p.id = b.profile_id
           WHERE b.profile_id = %(band)s""",
        band=band_id,
        musician=musician_id,
    )
    assert row is not None  # noqa: S101
    if not row["is_open"]:
        raise _conflict("join_requests_closed", "This band does not take requests")
    if row["too_soon"]:
        raise _conflict("rejected_recently", "Wait 30 days before asking again")


async def _insert(
    conn: Connection,
    band_id: UUID,
    musician_id: UUID,
    musician_user_id: UUID,
    created_by: UUID,
    body: CreateRequest | None = None,
    source_application_id: UUID | None = None,
) -> UUID:
    kind = body.kind if body else "invite"
    row = await fetch_one(
        conn,
        """INSERT INTO membership_requests (id, band_id, musician_id, kind, created_by,
                                            past_joined_on, past_left_on, source_application_id)
           VALUES (%(id)s, %(band)s, %(musician)s, %(kind)s, %(by)s, %(joined)s, %(left)s,
                   %(source)s)
           RETURNING id, expires_at""",
        id=uuid.uuid4(),
        band=band_id,
        musician=musician_id,
        kind=kind,
        by=created_by,
        joined=body.past_joined_on if body else None,
        left=body.past_left_on if body else None,
        source=source_application_id,
    )
    assert row is not None  # noqa: S101
    requested = MembershipRequested(
        request_id=str(row["id"]),
        kind=kind_number(kind),
        band_id=str(band_id),
        musician_id=str(musician_id),
        musician_user_id=str(musician_user_id),
        expires_at=row["expires_at"],
    )
    await publish(conn, band_id, ProfileEvent(membership_requested=requested), created_by)
    request_id: UUID = row["id"]
    return request_id


async def _open(
    conn: Connection, user_id: UUID, acting: UUID, request_id: UUID, *, answering: bool
) -> dict[str, Any] | None:
    """Locks the band and returns the request if it is still pending. Anyone who may
    not do this is told it does not exist, because requests are private.
    """
    found = await _request(conn, request_id)
    if found is None:
        raise access.not_found()
    await access.lock_bands(conn, found["band_id"])
    asker, other = (
        ("band_id", "musician_id")
        if ASKED_BY[found["kind"]] == "band"
        else ("musician_id", "band_id")
    )
    if acting != found[other if answering else asker] or not await access.controls(
        conn, user_id, acting
    ):
        raise access.not_found()
    for side in ("band_id", "musician_id"):
        await access.visible_type(conn, found[side])
    await expire(conn, found["band_id"], found["musician_id"])
    # Read again: somebody may have answered while we waited for the band.
    request = await _request(conn, request_id)
    return request if request and request["status"] == "pending" else None


async def accept(
    conn: Connection, user_id: UUID, acting: UUID, request_id: UUID, *, share_to_feed: bool
) -> dict[str, Any] | None:
    """None if it can no longer be answered. Not an error here, because an error would
    undo marking it as expired.
    """
    request = await _open(conn, user_id, acting, request_id, answering=True)
    if request is None or await _lock_musician(conn, request["musician_id"]) is None:
        return None
    await _accept(conn, request, user_id, share_to_feed=share_to_feed)
    return await show(conn, request_id)


async def _accept(
    conn: Connection, request: dict[str, Any], user_id: UUID, *, share_to_feed: bool
) -> None:
    band_id, musician_id = request["band_id"], request["musician_id"]
    await _close(conn, request, "accepted", user_id)
    if request["kind"] != "past_member":
        await members.join(
            conn, band_id, musician_id, request["user_id"], user_id, share_to_feed=share_to_feed
        )
        return
    stay = await fetch_one(
        conn,
        """INSERT INTO band_members (id, band_id, musician_id, joined_at, left_at)
           VALUES (%(id)s, %(band)s, %(musician)s,
                   %(joined)s::timestamp AT TIME ZONE 'UTC', %(left)s::timestamp AT TIME ZONE 'UTC')
           RETURNING joined_at, left_at""",
        id=uuid.uuid4(),
        band=band_id,
        musician=musician_id,
        joined=request["past_joined_on"],
        left=request["past_left_on"],
    )
    assert stay is not None  # noqa: S101
    listed = PastMemberListed(band_id=str(band_id), musician_id=str(musician_id), **stay)
    await publish(conn, band_id, ProfileEvent(past_member_listed=listed), user_id)


async def _close(conn: Connection, request: dict[str, Any], status: str, user_id: UUID) -> None:
    answered = status in {"accepted", "rejected"}
    await conn.execute(
        """UPDATE membership_requests
           SET status = %(status)s, responded_by = CASE WHEN %(answered)s THEN %(user)s::uuid END,
               responded_at = CASE WHEN %(answered)s THEN now() END
           WHERE id = %(id)s""",
        {"status": status, "answered": answered, "user": user_id, "id": request["id"]},
    )
    await publish_closed(conn, request, status, user_id)


async def reject(
    conn: Connection, user_id: UUID, acting: UUID, request_id: UUID
) -> dict[str, Any] | None:
    request = await _open(conn, user_id, acting, request_id, answering=True)
    if request is None:
        return None
    await _close(conn, request, "rejected", user_id)
    return await show(conn, request_id)


async def withdraw(
    conn: Connection, user_id: UUID, acting: UUID, request_id: UUID
) -> dict[str, Any] | None:
    request = await _open(conn, user_id, acting, request_id, answering=False)
    if request is None:
        return None
    await _close(conn, request, "withdrawn", user_id)
    return await show(conn, request_id)


async def invite_from_audition(conn: Connection, selected: ApplicationSelected) -> None:
    """Decision 0009. Does nothing when Profile already knows better."""
    if selected.type != OpportunityType.OPPORTUNITY_TYPE_AUDITION:
        return
    band_id, musician_id = UUID(selected.author_profile_id), UUID(selected.applicant_profile_id)
    user_id, application_id = UUID(selected.selected_by_user_id), UUID(selected.application_id)
    if not await access.lock_bands(conn, band_id):
        return
    band = await fetch_one(
        conn, "SELECT 1 FROM profiles WHERE id = %(id)s AND status = 'active'", id=band_id
    )
    musician_user_id = await _lock_musician(conn, musician_id)
    repeated = await fetch_one(
        conn,
        "SELECT 1 FROM membership_requests WHERE source_application_id = %(id)s",
        id=application_id,
    )
    if (
        band is None
        or musician_user_id is None
        or repeated
        or await access.is_blocked(conn, band_id, musician_id)
        or await _is_member(conn, band_id, musician_id)
    ):
        return
    await expire(conn, band_id, musician_id)
    waiting = await _find_pending(conn, band_id, musician_id, "invite")
    if waiting is None:
        await _insert(
            conn,
            band_id,
            musician_id,
            musician_user_id,
            user_id,
            source_application_id=application_id,
        )
    elif waiting["kind"] == OPPOSITE["invite"]:
        # Both sides agree. Nobody was asked about the feed, so it stays private.
        await _accept(conn, waiting, user_id, share_to_feed=False)
