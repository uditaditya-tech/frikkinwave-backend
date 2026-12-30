"""Auditions, posted by bands, and jams, posted by musicians."""

import uuid
from datetime import datetime
from typing import Any
from uuid import UUID

from frikkinwave.events.v1.opportunity_pb2 import (
    OpportunityClosed,
    OpportunityEvent,
    OpportunityPosted,
    OpportunitySnapshot,
    OpportunityUpdated,
)
from frikkinwave_service.database import Connection, fetch_all, fetch_one
from frikkinwave_service.http import Problem, invalid
from frikkinwave_service.paging import after, page

from opportunity_service.access import forbidden, not_found
from opportunity_service.events import TYPES, publish
from opportunity_service.models import CreateOpportunity, UpdateOpportunity


def closed() -> Problem:
    return Problem(409, "closed", "This is closed")


async def find(conn: Connection, opportunity_id: UUID, *, lock: bool = False) -> dict[str, Any]:
    """One that everyone can see, so none of a hidden or deleted author."""
    query = """SELECT id, type, author_id, title, description, jampad_id, closes_at, version,
                      created_at, status = 'open' AND closes_at > now() AS is_open
               FROM opportunities o
               WHERE id = %(id)s
                 AND NOT EXISTS (SELECT 1 FROM unavailable_profiles
                                 WHERE profile_id = o.author_id AND status <> 'inactive')"""
    row = await (
        fetch_one(conn, query + " FOR UPDATE OF o", id=opportunity_id)
        if lock
        else fetch_one(conn, query, id=opportunity_id)
    )
    if row is None:
        raise not_found()
    return row


async def list_by(
    conn: Connection, author: UUID, *, is_open: bool, cursor: str | None, limit: int
) -> dict[str, Any]:
    time, last = after(cursor)
    rows = await fetch_all(
        conn,
        """SELECT id, type, author_id, title, description, jampad_id, closes_at, version,
                  created_at, status = 'open' AND closes_at > now() AS is_open
           FROM opportunities
           WHERE author_id = %(author)s
             AND (status = 'open' AND closes_at > now()) = %(is_open)s
             AND NOT EXISTS (SELECT 1 FROM unavailable_profiles
                             WHERE profile_id = %(author)s AND status <> 'inactive')
             AND (%(time)s::timestamptz IS NULL OR (created_at, id) < (%(time)s, %(last)s::uuid))
           ORDER BY created_at DESC, id DESC LIMIT %(limit)s""",
        author=author,
        is_open=is_open,
        time=time,
        last=last,
        limit=limit + 1,
    )
    rows, following = page(rows, limit, time="created_at", row_id="id")
    return {"items": [show(row) for row in rows], "next_cursor": following}


def show(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "type": row["type"],
        "author_profile_id": str(row["author_id"]),
        "title": row["title"],
        "description": row["description"],
        "jampad_id": str(row["jampad_id"]) if row["jampad_id"] else None,
        "state": "open" if row["is_open"] else "closed",
        "closes_at": row["closes_at"].isoformat(),
        "version": row["version"],
        "created_at": row["created_at"].isoformat(),
    }


def _snapshot(row: dict[str, Any]) -> OpportunitySnapshot:
    found = OpportunitySnapshot(
        id=str(row["id"]),
        type=TYPES[row["type"]],
        author_profile_id=str(row["author_id"]),
        title=row["title"],
        description=row["description"],
        jampad_id=str(row["jampad_id"] or ""),
    )
    found.closes_at.FromDatetime(row["closes_at"])
    return found


async def _check_closing(conn: Connection, closes_at: datetime, posted: datetime | None) -> None:
    """The database's clock decides, because it also enforces the rule."""
    row = await fetch_one(
        conn,
        """SELECT %(closes)s > now()
                  AND %(closes)s <= coalesce(%(posted)s, now()) + interval '90 days' AS is_good""",
        closes=closes_at,
        posted=posted,
    )
    if not (row and row["is_good"]):
        raise invalid("closes_at", "must be in the future, and at most 90 days after posting")


async def already_posted(conn: Connection, author: UUID, request: UUID) -> dict[str, Any] | None:
    """What an earlier attempt of the same request made."""
    row = await fetch_one(
        conn,
        """SELECT id, type, author_id, title, description, jampad_id, closes_at, version,
                  created_at, status = 'open' AND closes_at > now() AS is_open
           FROM opportunities
           WHERE author_id = %(author)s AND client_request_id = %(request)s""",
        author=author,
        request=request,
    )
    return show(row) if row else None


async def create(
    conn: Connection, user: UUID, author: UUID, body: CreateOpportunity
) -> dict[str, Any]:
    await _check_closing(conn, body.closes_at, None)
    row = await fetch_one(
        conn,
        """INSERT INTO opportunities
               (id, type, author_id, client_request_id, title, description, jampad_id, closes_at)
           VALUES (%(id)s, %(type)s, %(author)s, %(request)s, %(title)s, %(description)s,
                   %(jampad)s, %(closes)s)
           ON CONFLICT (author_id, client_request_id) DO NOTHING
           RETURNING id, type, author_id, title, description, jampad_id, closes_at, version,
                     created_at, true AS is_open""",
        id=uuid.uuid4(),
        type=body.type,
        author=author,
        request=body.client_request_id,
        title=body.title,
        description=body.description,
        jampad=body.jampad_id,
        closes=body.closes_at,
    )
    if row is None:
        earlier = await already_posted(conn, author, body.client_request_id)
        assert earlier is not None  # noqa: S101 - the insert has just met it
        return earlier
    fact = OpportunityPosted(opportunity=_snapshot(row), share_to_feed=body.share_to_feed)
    await publish(conn, row["id"], OpportunityEvent(opportunity_posted=fact), user, row["version"])
    return show(row)


async def _lock_own(conn: Connection, author: UUID, opportunity_id: UUID) -> dict[str, Any]:
    row = await find(conn, opportunity_id, lock=True)
    if row["author_id"] != author:
        raise forbidden()
    return row


async def update(
    conn: Connection, user: UUID, author: UUID, opportunity_id: UUID, body: UpdateOpportunity
) -> dict[str, Any]:
    before = await _lock_own(conn, author, opportunity_id)
    if not before["is_open"]:
        raise closed()
    if before["version"] != body.version:
        raise Problem(409, "version_conflict", "Somebody changed this. Reload it.")
    sent = {field: getattr(body, field) for field in body.model_fields_set - {"version"}}
    if "jampad_id" in sent and before["type"] != "jam":
        raise invalid("jampad_id", "is only for a jam")
    if "closes_at" in sent:
        await _check_closing(conn, sent["closes_at"], before["created_at"])
    if all(before[field] == value for field, value in sent.items()):
        return show(before)
    after_it = before | sent
    row = await fetch_one(
        conn,
        """UPDATE opportunities
           SET title = %(title)s, description = %(description)s, jampad_id = %(jampad)s,
               closes_at = %(closes)s, version = version + 1
           WHERE id = %(id)s
           RETURNING id, type, author_id, title, description, jampad_id, closes_at, version,
                     created_at, true AS is_open""",
        id=opportunity_id,
        title=after_it["title"],
        description=after_it["description"],
        jampad=after_it["jampad_id"],
        closes=after_it["closes_at"],
    )
    assert row is not None  # noqa: S101 - the row is locked
    fact = OpportunityUpdated(opportunity=_snapshot(row))
    await publish(conn, row["id"], OpportunityEvent(opportunity_updated=fact), user, row["version"])
    return show(row)


async def close(conn: Connection, user: UUID, author: UUID, opportunity_id: UUID) -> dict[str, Any]:
    """Waits for the applications that are being saved right now."""
    row = await _lock_own(conn, author, opportunity_id)
    if row["is_open"]:
        await close_locked(conn, row, user)
        row = await find(conn, opportunity_id)
    return show(row)


async def close_locked(conn: Connection, row: dict[str, Any], user: UUID | None = None) -> None:
    saved = await fetch_one(
        conn,
        """UPDATE opportunities SET status = 'closed', version = version + 1
           WHERE id = %(id)s RETURNING version""",
        id=row["id"],
    )
    assert saved is not None  # noqa: S101
    fact = OpportunityClosed(
        opportunity_id=str(row["id"]),
        type=TYPES[row["type"]],
        author_profile_id=str(row["author_id"]),
    )
    event = OpportunityEvent(opportunity_closed=fact)
    await publish(conn, row["id"], event, user, saved["version"])
