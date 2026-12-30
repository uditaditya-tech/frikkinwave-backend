"""The account's life: active, banned, deleting, deleted.

Every change locks the user's row first. That keeps its events in order, and means a
ban and a sign-in at the same moment cannot leave a live session behind.
"""

import uuid
from collections.abc import Sequence
from enum import Enum

import psycopg
from frikkinwave.events.v1.auth_pb2 import (
    AuthEvent,
    UserBanned,
    UserDeletionRequested,
    UserEmailChanged,
    UserErased,
    UserRegistered,
    UserUnbanned,
)
from frikkinwave.events.v1.moderation_pb2 import ModerationEvent
from frikkinwave_service.database import Connection, Database
from frikkinwave_service.outbox import announcer

from auth_service import sessions
from auth_service.google import Person
from auth_service.sessions import NewSession

announce = announcer("auth")
TOPIC = "auth.events"


class Refused(Enum):
    BANNED = "account_banned"
    DELETING = "account_deleting"


async def _announce(
    conn: Connection, event: AuthEvent, user_id: uuid.UUID, version: int, *, by_user: bool = False
) -> None:
    await announce(
        conn,
        TOPIC,
        event,
        aggregate_id=str(user_id),
        aggregate_version=version,
        actor_user_id=str(user_id) if by_user else "",
    )


async def sign_in(database: Database, person: Person) -> NewSession | Refused:
    try:
        async with database.transaction() as conn:
            return await _sign_in(conn, person)
    except psycopg.errors.UniqueViolation:
        # Two first sign-ins at once. The other one won, so its user exists now.
        async with database.transaction() as conn:
            return await _sign_in(conn, person)


async def _sign_in(conn: Connection, person: Person) -> NewSession | Refused:
    row = await (
        await conn.execute(
            """SELECT u.id, u.status, u.email FROM users u
               JOIN identities i ON i.user_id = u.id
               WHERE i.provider = 'google' AND i.provider_user_id = %s
               FOR UPDATE OF u""",
            (person.sub,),
        )
    ).fetchone()
    if row is None:
        user_id = uuid.uuid4()
        await conn.execute("INSERT INTO users (id, email) VALUES (%s, %s)", (user_id, person.email))
        await conn.execute(
            """INSERT INTO identities (provider, provider_user_id, user_id)
               VALUES ('google', %s, %s)""",
            (person.sub, user_id),
        )
        registered = UserRegistered(user_id=str(user_id), email=person.email)
        await _announce(conn, AuthEvent(user_registered=registered), user_id, 1, by_user=True)
        return await sessions.start(conn, user_id)

    user_id, status, email = row
    if status == "banned":
        return Refused.BANNED
    if status != "active":
        return Refused.DELETING
    if email != person.email:
        version = await _change(conn, user_id, "active", email=person.email)
        changed = UserEmailChanged(user_id=str(user_id), email=person.email)
        await _announce(conn, AuthEvent(user_email_changed=changed), user_id, version, by_user=True)
    return await sessions.start(conn, user_id)


async def _change(conn: Connection, user_id: uuid.UUID, status: str, *, email: str | None) -> int:
    row = await (
        await conn.execute(
            """UPDATE users SET status = %s, email = %s, version = version + 1
               WHERE id = %s RETURNING version""",
            (status, email, user_id),
        )
    ).fetchone()
    assert row is not None  # noqa: S101 - the caller holds its lock
    return int(row[0])


async def lock(conn: Connection, user_id: uuid.UUID) -> str | None:
    row = await (
        await conn.execute("SELECT status FROM users WHERE id = %s FOR UPDATE", (user_id,))
    ).fetchone()
    return row[0] if row else None


async def request_deletion(conn: Connection, user_id: uuid.UUID) -> bool:
    """False when there is no account to delete. Asking twice is harmless."""
    status = await lock(conn, user_id)
    if status == "deleting":
        return True
    if status != "active":
        return False
    row = await (
        await conn.execute(
            """UPDATE users SET status = 'deleting', deletion_requested_at = now(),
                   version = version + 1
               WHERE id = %s RETURNING version, deletion_requested_at + interval '30 days'""",
            (user_id,),
        )
    ).fetchone()
    assert row is not None  # noqa: S101 - locked above
    await sessions.end_all(conn, user_id)
    requested = UserDeletionRequested(user_id=str(user_id), erase_after=row[1])
    event = AuthEvent(user_deletion_requested=requested)
    await _announce(conn, event, user_id, row[0], by_user=True)
    return True


async def moderate(conn: Connection, events: Sequence[ModerationEvent]) -> None:
    """Bans from Social. Decisions about profiles are for Profile."""
    for event in events:
        match event.WhichOneof("payload"):
            case "user_ban_decided":
                await _ban(conn, uuid.UUID(event.user_ban_decided.user_id))
            case "user_ban_lifted":
                await _lift_ban(conn, uuid.UUID(event.user_ban_lifted.user_id))


async def _switch(conn: Connection, user_id: uuid.UUID, now: str, to: str) -> int | None:
    row = await (
        await conn.execute(
            """UPDATE users SET status = %s, version = version + 1
               WHERE id = %s AND status = %s RETURNING version""",
            (to, user_id, now),
        )
    ).fetchone()
    return row[0] if row else None


async def _ban(conn: Connection, user_id: uuid.UUID) -> None:
    if version := await _switch(conn, user_id, "active", "banned"):
        await sessions.end_all(conn, user_id)
        event = AuthEvent(user_banned=UserBanned(user_id=str(user_id)))
        await _announce(conn, event, user_id, version)


async def _lift_ban(conn: Connection, user_id: uuid.UUID) -> None:
    if version := await _switch(conn, user_id, "banned", "active"):
        event = AuthEvent(user_unbanned=UserUnbanned(user_id=str(user_id)))
        await _announce(conn, event, user_id, version)


async def erase_due(conn: Connection, limit: int = 100) -> int:
    """Accounts whose 30 days are over. The empty user row stays, so that its ID never
    points at someone else.
    """
    due = await (
        await conn.execute(
            """SELECT id FROM users
               WHERE status = 'deleting' AND deletion_requested_at < now() - interval '30 days'
               ORDER BY deletion_requested_at LIMIT %s FOR UPDATE SKIP LOCKED""",
            (limit,),
        )
    ).fetchall()
    for (user_id,) in due:
        await conn.execute("DELETE FROM identities WHERE user_id = %s", (user_id,))
        await conn.execute("DELETE FROM sessions WHERE user_id = %s", (user_id,))
        version = await _change(conn, user_id, "deleted", email=None)
        event = AuthEvent(user_erased=UserErased(user_id=str(user_id)))
        await _announce(conn, event, user_id, version)
    return len(due)
