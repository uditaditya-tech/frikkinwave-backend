"""Finds what could be in somebody's feed. Everything as it was at one moment, so that
ranking again later gives nearly the same list.
"""

# ruff: noqa: S608 - only fixed text is joined, which mypy checks. Values are parameters.

from collections.abc import Iterable, Sequence
from datetime import datetime
from typing import Any
from uuid import UUID

from frikkinwave_service.database import Connection, fetch_all

from feed_service.others import Followed
from feed_service.ranking import Candidate, Reader

COPIED = 500
MERGED_PER_AUTHOR = 50
NEARBY = 100
ENOUGH_NEARBY = 20
NEWS = 100

SHOWN = """i.status = 'active' AND (i.expires_at IS NULL OR i.expires_at > %(moment)s)
           AND i.occurred_at <= %(moment)s
           AND (i.actor_profile_id IS NULL OR i.actor_profile_id <> ALL(%(blocked)s))
           AND NOT (i.subject_type = 'profile' AND i.subject_id = ANY(%(blocked)s))"""


async def blocked_by_or_blocking(conn: Connection, reader: UUID) -> list[UUID]:
    rows = await fetch_all(
        conn,
        """SELECT blocked_profile_id AS id FROM viewer_blocks WHERE blocker_profile_id = %(me)s
           UNION
           SELECT blocker_profile_id FROM viewer_blocks WHERE blocked_profile_id = %(me)s""",
        me=reader,
    )
    return [row["id"] for row in rows]


def _candidates(rows: Iterable[dict[str, Any]]) -> list[Candidate]:
    return [
        Candidate(
            row["id"], row["occurred_at"], row["country"], frozenset(row.get("genre_ids") or ())
        )
        for row in rows
    ]


async def followed(
    conn: Connection,
    reader: UUID,
    follows: Sequence[Followed] | None,
    moment: datetime,
    blocked: list[UUID],
) -> list[Candidate]:
    """follows is None when Social could not say. Then only the copies are left.

    The copies are checked against the follows, because one may have been written just
    after an unfollow.
    """
    known = follows is not None
    kinds, ids = [kind for kind, _ in follows or ()], [found for _, found in follows or ()]
    rows = await fetch_all(
        conn,
        """SELECT i.id, i.occurred_at, i.country
           FROM (SELECT feed_item_id FROM feed_entries
                 WHERE owner_profile_id = %(me)s AND occurred_at <= %(moment)s
                 ORDER BY occurred_at DESC LIMIT %(most)s) AS e
           JOIN feed_items i ON i.id = e.feed_item_id
           WHERE """
        + SHOWN
        + """ AND (NOT %(known)s OR EXISTS (
                 -- IN, so that Postgres builds the list of follows once, not per copy.
                 SELECT 1 FROM feed_item_audiences a
                 WHERE a.feed_item_id = i.id AND (a.target_type, a.target_id) IN (
                     SELECT kind, id FROM unnest(%(kinds)s::text[], %(ids)s::uuid[])
                         AS f (kind, id))))""",
        me=reader,
        moment=moment,
        most=COPIED,
        known=known,
        kinds=kinds,
        ids=ids,
        blocked=blocked,
    )
    rows += await fetch_all(
        conn,
        """SELECT i.id, i.occurred_at, i.country
           FROM unnest(%(kinds)s::text[], %(ids)s::uuid[]) AS f (kind, id)
           CROSS JOIN LATERAL (
               SELECT feed_item_id FROM feed_item_audiences
               WHERE target_type = f.kind AND target_id = f.id AND delivery = 'merge'
                 AND occurred_at <= %(moment)s
               ORDER BY occurred_at DESC LIMIT %(each)s) AS m
           JOIN feed_items i ON i.id = m.feed_item_id
           WHERE """
        + SHOWN
        + " ORDER BY i.occurred_at DESC LIMIT %(most)s",
        kinds=kinds,
        ids=ids,
        moment=moment,
        each=MERGED_PER_AUTHOR,
        most=COPIED,
        blocked=blocked,
    )
    # Nobody follows themselves, but people should see what they did.
    rows += await fetch_all(
        conn,
        """SELECT i.id, i.occurred_at, i.country
           FROM (SELECT feed_item_id FROM feed_item_audiences
                 WHERE target_type = 'profile' AND target_id = %(me)s
                   AND occurred_at <= %(moment)s
                 ORDER BY occurred_at DESC LIMIT %(each)s) AS own
           JOIN feed_items i ON i.id = own.feed_item_id
           WHERE """
        + SHOWN,
        me=reader,
        moment=moment,
        each=MERGED_PER_AUTHOR,
        blocked=blocked,
    )
    return _candidates(rows)


async def nearby(
    conn: Connection, reader: Reader, moment: datetime, blocked: list[UUID]
) -> list[Candidate]:
    """The reader's city. If that is too little, the rest of the country as well."""
    if reader.country is None:
        return []
    rows = await fetch_all(
        conn,
        """SELECT i.id, i.occurred_at, i.country FROM feed_items i
           WHERE i.country = %(country)s AND i.city_key = %(city)s AND i.type <> 'news' AND """
        + SHOWN
        + " ORDER BY i.occurred_at DESC LIMIT %(most)s",
        country=reader.country,
        city=reader.city,
        moment=moment,
        blocked=blocked,
        most=NEARBY,
    )
    if len(rows) < ENOUGH_NEARBY:
        rows += await fetch_all(
            conn,
            """SELECT i.id, i.occurred_at, i.country FROM feed_items i
               WHERE i.country = %(country)s AND i.type <> 'news' AND """
            + SHOWN
            + " ORDER BY i.occurred_at DESC LIMIT %(most)s",
            country=reader.country,
            moment=moment,
            blocked=blocked,
            most=NEARBY,
        )
    return _candidates(rows)


async def news(conn: Connection, moment: datetime) -> list[Candidate]:
    rows = await fetch_all(
        conn,
        """SELECT i.id, i.occurred_at, i.country, i.genre_ids FROM feed_items i
           WHERE i.type = 'news' AND i.status = 'active' AND i.occurred_at <= %(moment)s
             AND (i.expires_at IS NULL OR i.expires_at > %(moment)s)
           ORDER BY i.occurred_at DESC LIMIT %(most)s""",
        moment=moment,
        most=NEWS,
    )
    return _candidates(rows)


async def rows_for(
    conn: Connection, ids: Sequence[UUID], moment: datetime, blocked: list[UUID]
) -> dict[UUID, dict[str, Any]]:
    """Those that can still be shown. The list may be ten minutes old."""
    rows = await fetch_all(
        conn,
        """SELECT i.id, i.type, i.occurred_at, i.actor_profile_id, i.subject_type,
                  i.subject_id, i.payload
           FROM feed_items i WHERE i.id = ANY(%(ids)s) AND """
        + SHOWN,
        ids=list(ids),
        moment=moment,
        blocked=blocked,
    )
    return {row["id"]: row for row in rows}
