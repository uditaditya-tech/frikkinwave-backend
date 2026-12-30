"""Things people can follow, like or comment on, and what may be seen."""

from uuid import UUID

from frikkinwave.common.v1.types_pb2 import Target, TargetType
from frikkinwave_service.database import Connection, fetch_one


def target(kind: str, target_id: object) -> Target:
    return Target(type=TargetType.Value(f"TARGET_TYPE_{kind.upper()}"), id=str(target_id))


def kind_of(found: Target) -> str:
    return TargetType.Name(found.type).removeprefix("TARGET_TYPE_").lower()


async def author_of(conn: Connection, post_id: UUID) -> UUID | None:
    """Of a post that everyone can see."""
    row = await fetch_one(
        conn,
        """SELECT author_profile_id FROM posts p
           WHERE id = %(id)s AND status = 'published' AND deleted_at IS NULL
             AND NOT EXISTS (SELECT 1 FROM unavailable_profiles
                             WHERE profile_id = p.author_profile_id)""",
        id=post_id,
    )
    return row["author_profile_id"] if row else None


async def is_visible(conn: Connection, kind: str, target_id: UUID) -> bool:
    if kind == "post":
        return await author_of(conn, target_id) is not None
    row = await fetch_one(
        conn,
        "SELECT 1 FROM known_targets WHERE target_type = %(kind)s AND target_id = %(id)s",
        kind=kind,
        id=target_id,
    )
    return row is not None
