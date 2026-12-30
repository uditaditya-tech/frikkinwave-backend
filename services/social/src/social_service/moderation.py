"""What moderators see and decide. Every decision is recorded for good."""

import os
import uuid
from typing import Any
from uuid import UUID

import psycopg
from frikkinwave.events.v1.moderation_pb2 import (
    ModerationEvent,
    ProfileHideDecided,
    ProfileHideLifted,
    UserBanDecided,
    UserBanLifted,
)
from frikkinwave_service.database import Connection, fetch_all, fetch_one
from frikkinwave_service.http import Problem, invalid
from frikkinwave_service.locks import lock_shared
from frikkinwave_service.paging import after, page

from social_service import comments, posts
from social_service.access import not_found
from social_service.events import announce
from social_service.models import Decision

UNDONE_BY = {"hide_profile": "lift_hide", "ban_user": "lift_ban"}


async def list_cases(
    conn: Connection, status: str, cursor: str | None, limit: int
) -> dict[str, Any]:
    time, last = after(cursor)
    rows = await fetch_all(
        conn,
        """SELECT id, target_type, target_id, owner_profile_id, evidence, status, report_count,
                  created_at,
                  (SELECT jsonb_object_agg(reason, count) FROM (
                       SELECT reason, count(*) FROM reports WHERE case_id = c.id GROUP BY reason
                   ) AS found) AS reasons
           FROM report_cases c
           WHERE status = %(status)s
             AND (%(time)s::timestamptz IS NULL OR (created_at, id) > (%(time)s, %(last)s::uuid))
           ORDER BY created_at, id LIMIT %(limit)s""",
        status=status,
        time=time,
        last=last,
        limit=limit + 1,
    )
    rows, following = page(rows, limit, time="created_at", row_id="id")
    return {"items": [_show_case(row) for row in rows], "next_cursor": following}


async def get_case(conn: Connection, case_id: UUID) -> dict[str, Any]:
    """Everything but the controllers, whom only Profile knows."""
    row = await fetch_one(
        conn,
        """SELECT id, target_type, target_id, owner_profile_id, evidence, status, report_count,
                  created_at,
                  (SELECT jsonb_object_agg(reason, count) FROM (
                       SELECT reason, count(*) FROM reports WHERE case_id = c.id GROUP BY reason
                   ) AS found) AS reasons
           FROM report_cases c WHERE id = %(id)s""",
        id=case_id,
    )
    if row is None:
        raise not_found()
    notes = await fetch_all(
        conn,
        """SELECT note FROM reports WHERE case_id = %(id)s AND note <> ''
           ORDER BY created_at DESC LIMIT 100""",
        id=case_id,
    )
    decision = await fetch_one(
        conn,
        """SELECT id, case_id, moderator_user_id, action, subject_id, undoes_action_id, note,
                  created_at
           FROM moderation_actions WHERE case_id = %(id)s AND undoes_action_id IS NULL""",
        id=case_id,
    )
    return _show_case(row) | {
        "notes": [note["note"] for note in notes],
        "decision": _show_action(decision) if decision else None,
    }


def _show_case(row: dict[str, Any]) -> dict[str, Any]:
    evidence = row["evidence"]
    media = os.environ.get("MEDIA_URL", "")
    return {
        "id": str(row["id"]),
        "target_type": row["target_type"],
        "target_id": str(row["target_id"]),
        "owner_profile_id": str(row["owner_profile_id"]),
        "evidence": evidence
        and {
            "text": evidence["text"],
            "image_urls": [f"{media}/{file}" for file in evidence["images"]],
        },
        "status": row["status"],
        "report_count": row["report_count"],
        "reasons": row["reasons"],
        "created_at": row["created_at"].isoformat(),
    }


def _show_action(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "case_id": str(row["case_id"]),
        "moderator_user_id": str(row["moderator_user_id"]),
        "action": row["action"],
        "subject_id": str(row["subject_id"]) if row["subject_id"] else None,
        "undoes_action_id": str(row["undoes_action_id"]) if row["undoes_action_id"] else None,
        "note": row["note"],
        "created_at": row["created_at"].isoformat(),
    }


async def owner_in(conn: Connection, case_id: UUID) -> UUID:
    row = await fetch_one(
        conn, "SELECT owner_profile_id FROM report_cases WHERE id = %(id)s", id=case_id
    )
    if row is None:
        raise not_found()
    owner: UUID = row["owner_profile_id"]
    return owner


async def decide(
    conn: Connection, moderator: UUID, case_id: UUID, decision: Decision
) -> dict[str, Any]:
    """Expects a ban to be checked already: Profile knows who runs the profile."""
    owner = await owner_in(conn, case_id)
    case = await fetch_one(
        conn, "SELECT target_type, target_id FROM report_cases WHERE id = %(id)s", id=case_id
    )
    assert case is not None  # noqa: S101 - cases are never deleted
    kind, target_id = case["target_type"], case["target_id"]
    if decision.action == "remove_content" and kind == "profile":
        raise invalid("action", "a profile can be hidden, not removed")
    # In the same order as a report or a deletion, so that none of them deadlock.
    await lock_shared(conn, owner)
    content = await _lock_content(conn, kind, target_id)
    closed = await conn.execute(
        """UPDATE report_cases SET status = 'closed', closed_at = now(),
                  evidence = CASE WHEN %s THEN NULL ELSE evidence END
           WHERE id = %s AND status = 'open'""",
        (decision.action == "dismiss", case_id),
    )
    if not closed.rowcount:
        raise Problem(409, "already_decided", "Another moderator has decided this")

    if kind == "post" and content and content["deleted_at"]:
        await posts.delete_files(conn, target_id)  # they were kept for this decision
    elif decision.action == "remove_content" and content and not content["deleted_at"]:
        await (posts.remove if kind == "post" else comments.remove)(conn, content)

    subject = {"hide_profile": owner, "ban_user": decision.user_id}.get(decision.action)
    if subject:
        await _lock_subject(conn, subject)
        await _announce(conn, decision.action, subject)
    return await _record(conn, case_id, moderator, decision.action, subject, None, decision.note)


async def _lock_content(conn: Connection, kind: str, target_id: UUID) -> dict[str, Any] | None:
    if kind == "post":
        return await fetch_one(
            conn,
            """SELECT id, author_profile_id, status, deleted_at FROM posts
               WHERE id = %(id)s FOR UPDATE""",
            id=target_id,
        )
    if kind == "comment":
        return await fetch_one(
            conn,
            """SELECT id, target_type, target_id, deleted_at FROM comments
               WHERE id = %(id)s FOR UPDATE""",
            id=target_id,
        )
    return None


async def undo(conn: Connection, moderator: UUID, action_id: UUID, note: str) -> dict[str, Any]:
    action = await fetch_one(
        conn,
        "SELECT case_id, action, subject_id FROM moderation_actions WHERE id = %(id)s",
        id=action_id,
    )
    if action is None:
        raise not_found()
    lift = UNDONE_BY.get(action["action"])
    if lift is None:
        raise Problem(409, "cannot_undo", "This cannot be undone")
    subject = action["subject_id"]
    await _lock_subject(conn, subject)
    try:
        lifted = await _record(conn, action["case_id"], moderator, lift, subject, action_id, note)
    except psycopg.errors.UniqueViolation:
        raise Problem(409, "already_undone", "This was already undone") from None
    # Two cases can hide the same profile. It stays hidden until both are undone.
    standing = await fetch_one(
        conn,
        """SELECT 1 FROM moderation_actions a
           WHERE subject_id = %(subject)s AND action = %(action)s AND NOT EXISTS (
               SELECT 1 FROM moderation_actions WHERE undoes_action_id = a.id)
           LIMIT 1""",
        subject=subject,
        action=action["action"],
    )
    if standing is None:
        await _announce(conn, lift, subject)
    return lifted


async def _lock_subject(conn: Connection, subject: UUID) -> None:
    """Keeps the events about one person or profile in the order of the decisions."""
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"subject {subject}",)
    )


async def _announce(conn: Connection, action: str, subject: UUID) -> None:
    """Auth and Profile make the change. The moderator is not named."""
    who = str(subject)
    event = {
        "hide_profile": lambda: ModerationEvent(
            profile_hide_decided=ProfileHideDecided(profile_id=who)
        ),
        "lift_hide": lambda: ModerationEvent(profile_hide_lifted=ProfileHideLifted(profile_id=who)),
        "ban_user": lambda: ModerationEvent(user_ban_decided=UserBanDecided(user_id=who)),
        "lift_ban": lambda: ModerationEvent(user_ban_lifted=UserBanLifted(user_id=who)),
    }[action]()
    await announce(conn, "moderation.events", event, aggregate_id=who)


async def _record(
    conn: Connection,
    case_id: UUID,
    moderator: UUID,
    action: str,
    subject: UUID | None,
    undoes: UUID | None,
    note: str,
) -> dict[str, Any]:
    row = await fetch_one(
        conn,
        """INSERT INTO moderation_actions
               (id, case_id, moderator_user_id, action, subject_id, undoes_action_id, note)
           VALUES (%(id)s, %(case)s, %(moderator)s, %(action)s, %(subject)s, %(undoes)s, %(note)s)
           RETURNING id, case_id, moderator_user_id, action, subject_id, undoes_action_id, note,
                     created_at""",
        id=uuid.uuid4(),
        case=case_id,
        moderator=moderator,
        action=action,
        subject=subject,
        undoes=undoes,
        note=note,
    )
    assert row is not None  # noqa: S101
    return _show_action(row)


async def list_actions(conn: Connection, cursor: str | None, limit: int) -> dict[str, Any]:
    time, last = after(cursor)
    rows = await fetch_all(
        conn,
        """SELECT id, case_id, moderator_user_id, action, subject_id, undoes_action_id, note,
                  created_at
           FROM moderation_actions
           WHERE (%(time)s::timestamptz IS NULL OR (created_at, id) < (%(time)s, %(last)s::uuid))
           ORDER BY created_at DESC, id DESC LIMIT %(limit)s""",
        time=time,
        last=last,
        limit=limit + 1,
    )
    rows, following = page(rows, limit, time="created_at", row_id="id")
    return {"items": [_show_action(row) for row in rows], "next_cursor": following}
