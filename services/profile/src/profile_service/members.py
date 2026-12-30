"""Band membership. A band always has an admin while it has members.

Every function that changes something expects the band's row to be locked. Without
that, two admins leaving together would each see the other one staying.
"""

import uuid
from typing import Any
from uuid import UUID

from frikkinwave.events.v1.profile_pb2 import (
    BandAdminChanged,
    MemberJoined,
    MemberLeft,
    MemberLeftReason,
    ProfileEvent,
)
from frikkinwave_service import paging
from frikkinwave_service.database import Connection, fetch_all, fetch_one
from frikkinwave_service.http import Problem, invalid

from profile_service import access
from profile_service.closing import cancel_for_band
from profile_service.events import publish, publish_status
from profile_service.models import UpdateMember
from profile_service.profiles import catalog_item, summaries


async def list_members(
    conn: Connection, band_id: UUID, viewer: UUID | None, state: str, cursor: str | None, limit: int
) -> dict[str, Any]:
    if await access.visible_type(conn, band_id) != "band":
        raise access.not_found()
    time, row_id = paging.after(cursor)
    if state == "past":
        band = await fetch_one(
            conn, "SELECT show_past_members FROM bands WHERE profile_id = %(id)s", id=band_id
        )
        shown = band is not None and band["show_past_members"]
        if not shown and not (viewer and await access.controls(conn, viewer, band_id)):
            return {"items": [], "next_cursor": None}
    rows = await fetch_all(
        conn,
        """SELECT m.id, m.musician_id, m.is_admin, m.joined_at, m.left_at
           FROM band_members m JOIN profiles p ON p.id = m.musician_id
           WHERE m.band_id = %(band)s AND (m.left_at IS NOT NULL) = %(past)s
             AND p.status IN ('active', 'inactive')
             AND (%(time)s::timestamptz IS NULL
                  OR (m.joined_at, m.id) > (%(time)s, %(row_id)s::uuid))
           ORDER BY m.joined_at, m.id LIMIT %(limit)s""",
        band=band_id,
        past=state == "past",
        time=time,
        row_id=row_id,
        limit=limit + 1,
    )
    rows, next_cursor = paging.page(rows, limit, time="joined_at", row_id="id")
    return {"items": await _show(conn, rows), "next_cursor": next_cursor}


async def _show(conn: Connection, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    people = await summaries(conn, (row["musician_id"] for row in rows))
    plays: dict[UUID, list[dict[str, str]]] = {row["id"]: [] for row in rows}
    for item in await fetch_all(
        conn,
        """SELECT band_member_id, i.id, i.name FROM band_member_instruments
           JOIN instruments i ON i.id = instrument_id
           WHERE band_member_id = ANY(%(ids)s) ORDER BY i.name""",
        ids=list(plays),
    ):
        plays[item["band_member_id"]].append(catalog_item(item))
    return [
        {
            "musician": people[row["musician_id"]],
            "is_admin": row["is_admin"],
            "instruments": plays[row["id"]],
            "joined_at": row["joined_at"].isoformat(),
            "left_at": row["left_at"].isoformat() if row["left_at"] else None,
        }
        for row in rows
        if row["musician_id"] in people
    ]


async def _membership(conn: Connection, band_id: UUID, musician_id: UUID) -> dict[str, Any] | None:
    return await fetch_one(
        conn,
        """SELECT m.id, m.musician_id, m.is_admin, m.joined_at, m.left_at,
                  p.owner_user_id AS user_id
           FROM band_members m JOIN profiles p ON p.id = m.musician_id
           WHERE m.band_id = %(band)s AND m.musician_id = %(musician)s AND m.left_at IS NULL""",
        band=band_id,
        musician=musician_id,
    )


async def _open(
    conn: Connection, band_id: UUID, musician_id: UUID, user_id: UUID
) -> tuple[dict[str, Any], bool]:
    """Locks the band. Returns the membership, and whether the user is an admin."""
    if not await access.lock_bands(conn, band_id):
        raise access.not_found()
    await access.visible_type(conn, band_id)
    is_admin = await access.controls(conn, user_id, band_id)
    member = await _membership(conn, band_id, musician_id)
    if not is_admin and (member is None or member["user_id"] != user_id):
        raise access.forbidden()
    if member is None:
        raise access.not_found()
    return member, is_admin


async def update(
    conn: Connection, user_id: UUID, band_id: UUID, musician_id: UUID, body: UpdateMember
) -> dict[str, Any]:
    member, by_admin = await _open(conn, band_id, musician_id, user_id)
    await access.visible_type(conn, musician_id)
    sent = body.model_fields_set
    if "is_admin" in sent:
        if not by_admin:
            raise access.forbidden()
        if body.is_admin != member["is_admin"]:
            await _set_admin(conn, band_id, member, user_id, is_admin=body.is_admin)
    if "instrument_ids" in sent:
        await conn.execute(
            "DELETE FROM band_member_instruments WHERE band_member_id = %s", (member["id"],)
        )
        added = await conn.execute(
            """INSERT INTO band_member_instruments (band_member_id, instrument_id)
               SELECT %s, id FROM instruments WHERE id = ANY(%s)""",
            (member["id"], body.instrument_ids),
        )
        if added.rowcount != len(body.instrument_ids):
            raise invalid("instrument_ids", "contains an unknown instrument")
    changed = await _membership(conn, band_id, musician_id)
    assert changed is not None  # noqa: S101 - the band is locked
    (shown,) = await _show(conn, [changed])
    return shown


async def _set_admin(
    conn: Connection, band_id: UUID, member: dict[str, Any], actor: UUID, *, is_admin: bool
) -> None:
    if not is_admin:
        other = await fetch_one(
            conn,
            """SELECT 1 FROM band_members
               WHERE band_id = %(band)s AND left_at IS NULL AND is_admin AND id <> %(id)s""",
            band=band_id,
            id=member["id"],
        )
        if other is None:
            raise Problem(409, "last_admin", "Promote someone else first")
    await conn.execute(
        "UPDATE band_members SET is_admin = %s WHERE id = %s", (is_admin, member["id"])
    )
    await _publish_admin(
        conn, band_id, member["musician_id"], member["user_id"], actor, is_admin=is_admin
    )


async def _publish_admin(
    conn: Connection,
    band_id: UUID,
    musician_id: UUID,
    musician_user_id: UUID,
    actor: UUID | None,
    *,
    is_admin: bool,
) -> None:
    changed = BandAdminChanged(
        band_id=str(band_id),
        musician_id=str(musician_id),
        musician_user_id=str(musician_user_id),
        is_admin=is_admin,
    )
    await publish(conn, band_id, ProfileEvent(band_admin_changed=changed), actor)


async def end_by_user(conn: Connection, user_id: UUID, band_id: UUID, musician_id: UUID) -> None:
    member, _ = await _open(conn, band_id, musician_id, user_id)
    own = member["user_id"] == user_id
    reason = (
        MemberLeftReason.MEMBER_LEFT_REASON_LEFT
        if own
        else MemberLeftReason.MEMBER_LEFT_REASON_REMOVED
    )
    await end(conn, band_id, musician_id, reason, user_id)


async def end(
    conn: Connection,
    band_id: UUID,
    musician_id: UUID,
    reason: "MemberLeftReason.ValueType",
    actor: UUID | None = None,
) -> None:
    member = await _membership(conn, band_id, musician_id)
    if member is None:
        return
    left = await fetch_one(
        conn,
        """UPDATE band_members SET left_at = clock_timestamp(), is_admin = false
           WHERE id = %(id)s RETURNING left_at""",
        id=member["id"],
    )
    assert left is not None  # noqa: S101
    if member["is_admin"]:
        await _publish_admin(conn, band_id, musician_id, member["user_id"], actor, is_admin=False)
    gone = MemberLeft(
        band_id=str(band_id),
        musician_id=str(musician_id),
        musician_user_id=str(member["user_id"]),
        reason=reason,
        left_at=left["left_at"],
    )
    await publish(conn, band_id, ProfileEvent(member_left=gone), actor)

    promoted = await fetch_one(
        conn,
        """UPDATE band_members m SET is_admin = true FROM profiles p
           WHERE p.id = m.musician_id
             AND m.id = (SELECT id FROM band_members
                         WHERE band_id = %(band)s AND left_at IS NULL
                         ORDER BY joined_at, id LIMIT 1)
             AND NOT EXISTS (SELECT 1 FROM band_members
                             WHERE band_id = %(band)s AND left_at IS NULL AND is_admin)
           RETURNING m.musician_id, p.owner_user_id""",
        band=band_id,
    )
    if promoted:
        await _publish_admin(
            conn, band_id, promoted["musician_id"], promoted["owner_user_id"], None, is_admin=True
        )
    await _close_if_empty(conn, band_id, actor)


async def _close_if_empty(conn: Connection, band_id: UUID, actor: UUID | None) -> None:
    if await fetch_one(
        conn,
        "SELECT 1 FROM band_members WHERE band_id = %(band)s AND left_at IS NULL LIMIT 1",
        band=band_id,
    ):
        return
    closed = await conn.execute(
        "UPDATE profiles SET status = 'inactive' WHERE id = %s AND status = 'active'", (band_id,)
    )
    if closed.rowcount:
        await publish_status(conn, band_id, actor)
    await cancel_for_band(conn, band_id)  # nobody is left to answer


async def join(
    conn: Connection,
    band_id: UUID,
    musician_id: UUID,
    musician_user_id: UUID,
    actor: UUID,
    *,
    share_to_feed: bool,
) -> None:
    row = await fetch_one(
        conn,
        """INSERT INTO band_members (id, band_id, musician_id)
           VALUES (%(id)s, %(band)s, %(musician)s) RETURNING joined_at""",
        id=uuid.uuid4(),
        band=band_id,
        musician=musician_id,
    )
    assert row is not None  # noqa: S101
    joined = MemberJoined(
        band_id=str(band_id),
        musician_id=str(musician_id),
        musician_user_id=str(musician_user_id),
        joined_at=row["joined_at"],
        share_to_feed=share_to_feed,
    )
    await publish(conn, band_id, ProfileEvent(member_joined=joined), actor)
