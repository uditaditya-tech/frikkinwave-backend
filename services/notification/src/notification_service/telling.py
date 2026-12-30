"""Saves alerts, one row for each person told."""

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, LiteralString
from uuid import UUID

from frikkinwave_service.database import Connection, fetch_all

MOST = 1000
CLEAN: LiteralString = """DELETE FROM notifications WHERE (user_id, seq) IN (
                              SELECT user_id, seq FROM notifications
                              WHERE created_at < now() - interval '90 days' LIMIT 5000)"""


@dataclass(frozen=True, slots=True)
class Alert:
    type: str
    subject_type: str
    subject_id: UUID
    actor: UUID | None  # a profile
    payload: dict[str, Any] = field(default_factory=dict)
    # While an alert with this key is unread, no other one is added.
    collapse_key: str | None = None


def channel(user: UUID | str) -> str:
    """Where a person's newest number is announced."""
    return f"alerts:{user}"


async def tell(
    conn: Connection, event_id: UUID, alerts: Sequence[tuple[Alert, Mapping[UUID, UUID]]]
) -> dict[UUID, int]:
    """Everything one event leads to. Each alert comes with its users, and which of their
    profiles it is about. Returns everyone's newest number.

    First everyone is locked, in the same order everywhere. Locking alert by alert
    would let two events wait for each other.
    """
    everyone = sorted({user for _, people in alerts for user in people})
    for part in _parts(everyone):
        await conn.execute(
            """INSERT INTO recipients (user_id) SELECT unnest(%s::uuid[]) ORDER BY 1
               ON CONFLICT DO NOTHING""",
            (part,),
        )
        await conn.execute(
            "SELECT 1 FROM recipients WHERE user_id = ANY(%s) ORDER BY user_id FOR UPDATE", (part,)
        )
    numbers: dict[UUID, int] = {}
    for alert, people in alerts:
        for part in _parts(sorted(people)):
            numbers |= await _add(conn, event_id, alert, {user: people[user] for user in part})
    return numbers


def _parts(users: list[UUID]) -> list[list[UUID]]:
    return [users[start : start + MOST] for start in range(0, len(users), MOST)]


async def _add(
    conn: Connection, event_id: UUID, alert: Alert, people: Mapping[UUID, UUID]
) -> dict[UUID, int]:
    """Runs after the locks, so it sees what others saved before we got them."""
    rows = await fetch_all(
        conn,
        """WITH new AS (
               SELECT p.user_id, p.profile_id, r.last_seq + 1 AS seq
               FROM unnest(%(users)s::uuid[], %(profiles)s::uuid[]) AS p (user_id, profile_id)
               JOIN recipients r ON r.user_id = p.user_id
               WHERE NOT EXISTS (
                         SELECT 1 FROM notifications n
                         WHERE n.source_event_id = %(event)s AND n.user_id = p.user_id
                           AND n.type = %(type)s AND n.profile_id = p.profile_id)
                 AND NOT EXISTS (
                         SELECT 1 FROM notifications n
                         WHERE n.user_id = p.user_id AND n.collapse_key = %(key)s
                           AND n.read_at IS NULL)
           ), counted AS (
               UPDATE recipients r SET last_seq = new.seq FROM new
               WHERE r.user_id = new.user_id
           )
           INSERT INTO notifications (user_id, seq, type, profile_id, actor_profile_id,
                                      subject_type, subject_id, payload, source_event_id,
                                      collapse_key)
           SELECT user_id, seq, %(type)s, profile_id, %(actor)s, %(subject_type)s,
                  %(subject_id)s, %(payload)s, %(event)s, %(key)s
           FROM new
           RETURNING user_id, seq""",
        users=list(people),
        profiles=list(people.values()),
        event=event_id,
        type=alert.type,
        actor=alert.actor,
        subject_type=alert.subject_type,
        subject_id=alert.subject_id,
        payload=json.dumps(alert.payload),
        key=alert.collapse_key,
    )
    return {row["user_id"]: row["seq"] for row in rows}
