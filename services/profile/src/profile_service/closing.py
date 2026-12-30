"""Ending membership requests that nobody will answer. Expects the band to be locked."""

from collections.abc import Sequence
from typing import Any
from uuid import UUID

from frikkinwave.events.v1.profile_pb2 import (
    MembershipRequestClosed,
    MembershipRequestKind,
    MembershipRequestStatus,
    ProfileEvent,
)
from frikkinwave_service.database import Connection, fetch_all

from profile_service.events import publish


def kind_number(kind: str) -> "MembershipRequestKind.ValueType":
    return MembershipRequestKind.Value(f"MEMBERSHIP_REQUEST_KIND_{kind.upper()}")


async def publish_closed(
    conn: Connection, request: dict[str, Any], status: str, actor: UUID | None
) -> None:
    """request needs id, kind, band_id, musician_id and user_id, the musician's owner."""
    closed = MembershipRequestClosed(
        request_id=str(request["id"]),
        kind=kind_number(request["kind"]),
        band_id=str(request["band_id"]),
        musician_id=str(request["musician_id"]),
        musician_user_id=str(request["user_id"]),
        status=MembershipRequestStatus.Value(f"MEMBERSHIP_REQUEST_STATUS_{status.upper()}"),
    )
    await publish(conn, request["band_id"], ProfileEvent(membership_request_closed=closed), actor)


async def _publish_all(
    conn: Connection, rows: Sequence[dict[str, Any]], actor: UUID | None = None
) -> None:
    for row in sorted(rows, key=lambda row: (row["created_at"], row["id"])):
        await publish_closed(conn, row, row["status"], actor)


async def expire(conn: Connection, band_id: UUID, musician_id: UUID) -> None:
    """Requests past their 30 days, which would otherwise block a new one. People
    already see them as expired.
    """
    rows = await fetch_all(
        conn,
        """UPDATE membership_requests r SET status = 'expired' FROM profiles p
           WHERE r.band_id = %(band)s AND r.musician_id = %(musician)s AND p.id = r.musician_id
             AND r.status = 'pending' AND r.expires_at <= now()
           RETURNING r.id, r.band_id, r.musician_id, r.kind, r.status, r.created_at,
                     p.owner_user_id AS user_id""",
        band=band_id,
        musician=musician_id,
    )
    await _publish_all(conn, rows)


async def cancel_for_band(conn: Connection, band_id: UUID) -> None:
    rows = await fetch_all(
        conn,
        """UPDATE membership_requests r SET status = 'cancelled' FROM profiles p
           WHERE r.band_id = %(band)s AND p.id = r.musician_id AND r.status = 'pending'
           RETURNING r.id, r.band_id, r.musician_id, r.kind, r.status, r.created_at,
                     p.owner_user_id AS user_id""",
        band=band_id,
    )
    await _publish_all(conn, rows)


async def cancel_for_musician(conn: Connection, musician_id: UUID) -> None:
    """Expects every band in question to be locked."""
    rows = await fetch_all(
        conn,
        """UPDATE membership_requests r SET status = 'cancelled' FROM profiles p
           WHERE r.musician_id = %(musician)s AND p.id = r.musician_id AND r.status = 'pending'
           RETURNING r.id, r.band_id, r.musician_id, r.kind, r.status, r.created_at,
                     p.owner_user_id AS user_id""",
        musician=musician_id,
    )
    await _publish_all(conn, rows)


async def cancel_between(conn: Connection, first: UUID, second: UUID, actor: UUID) -> None:
    rows = await fetch_all(
        conn,
        """UPDATE membership_requests r SET status = 'cancelled' FROM profiles p
           WHERE (r.band_id, r.musician_id) IN ((%(a)s, %(b)s), (%(b)s, %(a)s))
             AND p.id = r.musician_id AND r.status = 'pending'
           RETURNING r.id, r.band_id, r.musician_id, r.kind, r.status, r.created_at,
                     p.owner_user_id AS user_id""",
        a=first,
        b=second,
    )
    await _publish_all(conn, rows, actor)
