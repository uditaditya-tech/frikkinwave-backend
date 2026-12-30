from typing import Any
from uuid import UUID

from frikkinwave_service.database import Connection, fetch_all
from frikkinwave_service.http import invalid

from social_service import events
from social_service.access import enter, not_found
from social_service.targets import is_visible

type Row = tuple[str, UUID]


async def follow(conn: Connection, user: UUID, acting: UUID, kind: str, target_id: UUID) -> None:
    await enter(conn, acting, target_id if kind == "profile" else None)
    if kind != "profile" and not await is_visible(conn, kind, target_id):
        raise not_found()
    added = await conn.execute(
        """INSERT INTO follows (follower_profile_id, target_type, target_id)
           VALUES (%s, %s, %s) ON CONFLICT DO NOTHING""",
        (acting, kind, target_id),
    )
    if added.rowcount:
        await events.followed(conn, acting, kind, target_id, user)


async def unfollow(conn: Connection, user: UUID, acting: UUID, kind: str, target_id: UUID) -> None:
    await enter(conn, acting)
    removed = await conn.execute(
        """DELETE FROM follows
           WHERE follower_profile_id = %s AND target_type = %s AND target_id = %s""",
        (acting, kind, target_id),
    )
    if removed.rowcount:
        await events.unfollowed(conn, acting, kind, target_id, user)


async def following(
    conn: Connection, follower: UUID, kind: str | None, cursor: str | None, limit: int
) -> tuple[list[Row], str | None]:
    """In the order of the primary key, which is the cheapest."""
    last = _after(cursor)
    rows = await fetch_all(
        conn,
        """SELECT target_type, target_id FROM follows
           WHERE follower_profile_id = %(follower)s
             AND (%(kind)s::text IS NULL OR target_type = %(kind)s)
             AND (%(type)s::text IS NULL OR (target_type, target_id) > (%(type)s, %(id)s::uuid))
           ORDER BY target_type, target_id LIMIT %(limit)s""",
        follower=follower,
        kind=kind,
        type=last[0] if last else None,
        id=last[1] if last else None,
        limit=limit + 1,
    )
    found = [(row["target_type"], row["target_id"]) for row in rows[:limit]]
    return found, f"{found[-1][0]}:{found[-1][1]}" if len(rows) > limit else None


def _after(cursor: str | None) -> Row | None:
    if not cursor:
        return None
    kind, _, target_id = cursor.partition(":")
    try:
        if kind not in {"profile", "concert"}:
            raise ValueError
        return kind, UUID(target_id)
    except ValueError:
        raise invalid("cursor", "is not a next_cursor") from None


def show(rows: list[Row], cursor: str | None) -> dict[str, Any]:
    return {
        "items": [{"target_type": kind, "target_id": str(found)} for kind, found in rows],
        "next_cursor": cursor,
    }


async def followers(
    conn: Connection, kind: str, target_id: UUID, after: UUID | None, limit: int
) -> list[UUID]:
    rows = await fetch_all(
        conn,
        """SELECT follower_profile_id FROM follows
           WHERE target_type = %(kind)s AND target_id = %(id)s
             AND (%(after)s::uuid IS NULL OR follower_profile_id > %(after)s)
           ORDER BY follower_profile_id LIMIT %(limit)s""",
        kind=kind,
        id=target_id,
        after=after,
        limit=limit,
    )
    return [row["follower_profile_id"] for row in rows]
