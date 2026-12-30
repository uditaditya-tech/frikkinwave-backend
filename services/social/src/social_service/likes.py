"""A like is one row and one event. counter-worker does the counting (decision 0008)."""

from uuid import UUID

from frikkinwave_service.database import Connection

from social_service.access import enter, not_found
from social_service.events import like_changed
from social_service.targets import is_visible


async def like(conn: Connection, acting: UUID, kind: str, target_id: UUID) -> None:
    await enter(conn, acting)
    # Without a lock on the post: thousands may like it at once. One that is deleted
    # in this very moment keeps a like that nobody sees.
    if not await is_visible(conn, kind, target_id):
        raise not_found()
    added = await conn.execute(
        """INSERT INTO likes (profile_id, target_type, target_id)
           VALUES (%s, %s, %s) ON CONFLICT DO NOTHING""",
        (acting, kind, target_id),
    )
    if added.rowcount:
        await like_changed(conn, kind, target_id, 1)


async def unlike(conn: Connection, acting: UUID, kind: str, target_id: UUID) -> None:
    await enter(conn, acting)
    removed = await conn.execute(
        "DELETE FROM likes WHERE profile_id = %s AND target_type = %s AND target_id = %s",
        (acting, kind, target_id),
    )
    if removed.rowcount:
        await like_changed(conn, kind, target_id, -1)
