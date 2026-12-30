"""Counts, and what the viewer has liked or followed, for many things at once."""

from collections.abc import Sequence
from typing import Any
from uuid import UUID

from frikkinwave_service.database import Connection, fetch_all

# A count can be below zero for a moment, when an unlike was counted before its like.
QUERY = """
    SELECT greatest(coalesce(l.count, 0), 0) AS likes,
           greatest(coalesce(f.count, 0), 0) AS followers,
           (SELECT count(*) FROM (
                SELECT 1 FROM comments c
                WHERE c.target_type = asked.type AND c.target_id = asked.id
                  AND c.deleted_at IS NULL
                  AND NOT EXISTS (SELECT 1 FROM unavailable_profiles u
                                  WHERE u.profile_id = c.author_profile_id)
                LIMIT 1000) AS counted) AS comments,
           EXISTS (SELECT 1 FROM likes
                   WHERE profile_id = %(viewer)s AND target_type = asked.type
                     AND target_id = asked.id) AS liked,
           EXISTS (SELECT 1 FROM follows
                   WHERE follower_profile_id = %(viewer)s AND target_type = asked.type
                     AND target_id = asked.id) AS followed
    FROM unnest(%(types)s::text[], %(ids)s::uuid[]) WITH ORDINALITY AS asked (type, id, position)
    LEFT JOIN like_counts l ON l.target_type = asked.type AND l.target_id = asked.id
    LEFT JOIN follower_counts f ON f.target_type = asked.type AND f.target_id = asked.id
    ORDER BY asked.position"""


async def engagement(
    conn: Connection, targets: Sequence[tuple[str, UUID]], viewer: UUID | None
) -> list[dict[str, Any]]:
    """In the same order as targets."""
    return await fetch_all(
        conn,
        QUERY,
        viewer=viewer,
        types=[kind for kind, _ in targets],
        ids=[target_id for _, target_id in targets],
    )
