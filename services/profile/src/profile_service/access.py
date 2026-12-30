"""Locks, and who may act as a profile.

Always lock first and check afterwards. A check made before the lock may describe a
band whose admin has just been removed.
"""

from collections.abc import Sequence
from uuid import UUID

from frikkinwave_service.database import Connection, fetch_all, fetch_one
from frikkinwave_service.http import Problem

CHECK = """
    SELECT p.type, p.status, coalesce(p.status = 'active' AND (
               p.owner_user_id = asked.user_id
               OR EXISTS (SELECT 1 FROM band_members m JOIN profiles me ON me.id = m.musician_id
                          WHERE m.band_id = p.id AND m.left_at IS NULL AND m.is_admin
                            AND me.owner_user_id = asked.user_id)), false) AS allowed
    FROM unnest(%(users)s::uuid[], %(profiles)s::uuid[])
         WITH ORDINALITY AS asked (user_id, profile_id, position)
    LEFT JOIN profiles p ON p.id = asked.profile_id
    ORDER BY asked.position"""


async def check(
    conn: Connection, pairs: Sequence[tuple[UUID, UUID]]
) -> list[tuple[bool, str | None]]:
    """For each (user, profile): may they act as it, and what type is it?"""
    rows = await fetch_all(
        conn, CHECK, users=[user for user, _ in pairs], profiles=[profile for _, profile in pairs]
    )
    return [(row["allowed"], row["type"]) for row in rows]


async def controls(conn: Connection, user_id: UUID, profile_id: UUID) -> bool:
    ((allowed, _),) = await check(conn, [(user_id, profile_id)])
    return allowed


async def require_acting(conn: Connection, user_id: UUID, profile_id: UUID) -> str:
    """The type of the profile this user is acting as."""
    ((allowed, kind),) = await check(conn, [(user_id, profile_id)])
    if not allowed or kind is None:
        raise forbidden()
    return kind


def forbidden() -> Problem:
    return Problem(403, "forbidden", "You cannot act as this profile")


def not_found() -> Problem:
    return Problem(404, "not_found", "There is nothing here")


async def lock_bands(conn: Connection, *ids: UUID) -> set[UUID]:
    """Which of these are bands. In a fixed order, so two requests cannot deadlock."""
    rows = await fetch_all(
        conn,
        """SELECT profile_id FROM bands WHERE profile_id = ANY(%(ids)s)
           ORDER BY profile_id FOR UPDATE""",
        ids=list(ids),
    )
    return {row["profile_id"] for row in rows}


async def lock_user(conn: Connection, user_id: UUID) -> None:
    """A new profile and a ban of its owner must not pass each other unseen."""
    await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (str(user_id),))


async def visible_type(conn: Connection, profile_id: UUID) -> str:
    row = await fetch_one(
        conn,
        "SELECT type FROM profiles WHERE id = %(id)s AND status IN ('active', 'inactive')",
        id=profile_id,
    )
    if row is None:
        raise not_found()
    return str(row["type"])


async def is_blocked(conn: Connection, first: UUID, second: UUID) -> bool:
    row = await fetch_one(
        conn,
        """SELECT 1 FROM blocks
           WHERE (blocker_profile_id, blocked_profile_id)
                 IN ((%(a)s, %(b)s), (%(b)s, %(a)s))""",
        a=first,
        b=second,
    )
    return row is not None
