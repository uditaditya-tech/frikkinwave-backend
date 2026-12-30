from typing import Any
from uuid import UUID

from frikkinwave.events.v1.profile_pb2 import ProfileBlocked, ProfileEvent, ProfileUnblocked
from frikkinwave_service import paging
from frikkinwave_service.database import Connection, fetch_all
from frikkinwave_service.http import invalid

from profile_service import access
from profile_service.closing import cancel_between
from profile_service.events import publish
from profile_service.profiles import summaries


async def list_blocks(
    conn: Connection, user_id: UUID, acting: UUID, cursor: str | None, limit: int
) -> dict[str, Any]:
    await access.require_acting(conn, user_id, acting)
    time, row_id = paging.after(cursor)
    rows = await fetch_all(
        conn,
        """SELECT b.blocked_profile_id AS id, b.created_at
           FROM blocks b JOIN profiles p ON p.id = b.blocked_profile_id
           WHERE b.blocker_profile_id = %(acting)s AND p.status IN ('active', 'inactive')
             AND (%(time)s::timestamptz IS NULL
                  OR (b.created_at, b.blocked_profile_id) < (%(time)s, %(row_id)s::uuid))
           ORDER BY b.created_at DESC, b.blocked_profile_id DESC LIMIT %(limit)s""",
        acting=acting,
        time=time,
        row_id=row_id,
        limit=limit + 1,
    )
    rows, next_cursor = paging.page(rows, limit, time="created_at", row_id="id")
    people = await summaries(conn, (row["id"] for row in rows))
    return {
        "items": [people[row["id"]] for row in rows if row["id"] in people],
        "next_cursor": next_cursor,
    }


async def block(conn: Connection, user_id: UUID, acting: UUID, target: UUID) -> None:
    if acting == target:
        raise invalid("profile_id", "is the acting profile")
    # A new request locks its band too, so one cannot slip in beside this block.
    await access.lock_bands(conn, acting, target)
    await access.require_acting(conn, user_id, acting)
    await access.visible_type(conn, target)
    added = await conn.execute(
        """INSERT INTO blocks (blocker_profile_id, blocked_profile_id) VALUES (%s, %s)
           ON CONFLICT DO NOTHING""",
        (acting, target),
    )
    if not added.rowcount:
        return
    await cancel_between(conn, acting, target, user_id)
    blocked = ProfileBlocked(blocker_profile_id=str(acting), blocked_profile_id=str(target))
    await publish(conn, acting, ProfileEvent(profile_blocked=blocked), user_id)


async def unblock(conn: Connection, user_id: UUID, acting: UUID, target: UUID) -> None:
    await access.lock_bands(conn, acting, target)
    await access.require_acting(conn, user_id, acting)
    removed = await conn.execute(
        "DELETE FROM blocks WHERE blocker_profile_id = %s AND blocked_profile_id = %s",
        (acting, target),
    )
    if removed.rowcount:
        event = ProfileUnblocked(blocker_profile_id=str(acting), blocked_profile_id=str(target))
        await publish(conn, acting, ProfileEvent(profile_unblocked=event), user_id)
