"""One session per signed-in browser, with a refresh token replaced on each use."""

import hashlib
import secrets
import uuid
from base64 import urlsafe_b64encode
from dataclasses import dataclass
from datetime import datetime
from enum import Enum, auto

from frikkinwave_service.database import Connection


@dataclass(frozen=True, slots=True)
class Session:
    id: uuid.UUID
    user_id: uuid.UUID
    expires_at: datetime
    csrf_hash: bytes

    @property
    def csrf_claim(self) -> str:
        return urlsafe_b64encode(self.csrf_hash).rstrip(b"=").decode()


@dataclass(frozen=True, slots=True)
class NewSession:
    session: Session
    refresh_token: str
    csrf_token: str


@dataclass(frozen=True, slots=True)
class Refreshed:
    session: Session
    refresh_token: str | None  # None when another tab has just received the new one


class Refusal(Enum):
    CSRF = auto()
    ENDED = auto()


def _hash(value: str) -> bytes:
    return hashlib.sha256(value.encode()).digest()


async def start(conn: Connection, user_id: uuid.UUID) -> NewSession:
    """The caller holds the user's row lock, so a ban cannot miss this session."""
    session_id, secret, csrf_token = (
        uuid.uuid4(),
        secrets.token_urlsafe(32),
        secrets.token_urlsafe(32),
    )
    row = await (
        await conn.execute(
            """INSERT INTO sessions (id, user_id, refresh_token_hash, csrf_token_hash)
               VALUES (%s, %s, %s, %s) RETURNING expires_at""",
            (session_id, user_id, _hash(secret), _hash(csrf_token)),
        )
    ).fetchone()
    assert row is not None  # noqa: S101 - an insert without a condition
    return NewSession(
        Session(session_id, user_id, row[0], _hash(csrf_token)),
        f"{session_id}.{secret}",
        csrf_token,
    )


def _parse(refresh_token: str) -> tuple[uuid.UUID, str] | None:
    session_id, _, secret = refresh_token.partition(".")
    try:
        return uuid.UUID(session_id), secret
    except ValueError:
        return None


async def refresh(conn: Connection, refresh_token: str, csrf_token: str) -> Refreshed | Refusal:
    """Returns a refusal instead of raising, or ending a stolen session would be
    rolled back.
    """
    if not (parsed := _parse(refresh_token)):
        return Refusal.ENDED
    session_id, presented = parsed
    new = secrets.token_urlsafe(32)
    row = await (
        await conn.execute(
            """UPDATE sessions
               SET previous_token_hash = refresh_token_hash, refresh_token_hash = %s,
                   rotated_at = clock_timestamp()
               WHERE id = %s AND refresh_token_hash = %s AND csrf_token_hash = %s
                 AND revoked_at IS NULL AND expires_at > now()
               RETURNING user_id, expires_at, csrf_token_hash""",
            (_hash(new), session_id, _hash(presented), _hash(csrf_token)),
        )
    ).fetchone()
    if row:
        return Refreshed(Session(session_id, *row), f"{session_id}.{new}")

    # Read again: if another tab was first, the update above waited for it.
    row = await (
        await conn.execute(
            """SELECT user_id, expires_at, csrf_token_hash,
                      revoked_at IS NOT NULL OR expires_at <= now(),
                      csrf_token_hash = %s,
                      coalesce(previous_token_hash = %s
                               AND rotated_at > clock_timestamp() - interval '30 seconds', false)
               FROM sessions WHERE id = %s""",
            (_hash(csrf_token), _hash(presented), session_id),
        )
    ).fetchone()
    if row is None:
        return Refusal.ENDED
    user_id, expires_at, csrf_hash, ended, csrf_matches, just_replaced = row
    if ended:
        return Refusal.ENDED
    if not csrf_matches:
        return Refusal.CSRF
    if just_replaced:
        return Refreshed(Session(session_id, user_id, expires_at, csrf_hash), None)
    # An old token came back, so somebody may have stolen it.
    await conn.execute(
        "UPDATE sessions SET revoked_at = now() WHERE id = %s AND revoked_at IS NULL", (session_id,)
    )
    return Refusal.ENDED


async def end(conn: Connection, refresh_token: str, csrf_token: str) -> Refusal | None:
    if not (parsed := _parse(refresh_token)):
        return None
    row = await (
        await conn.execute(
            "SELECT csrf_token_hash = %s FROM sessions WHERE id = %s FOR UPDATE",
            (_hash(csrf_token), parsed[0]),
        )
    ).fetchone()
    if row is None:
        return None
    if not row[0]:
        return Refusal.CSRF
    await conn.execute(
        "UPDATE sessions SET revoked_at = now() WHERE id = %s AND revoked_at IS NULL", (parsed[0],)
    )
    return None


async def end_all(conn: Connection, user_id: uuid.UUID) -> None:
    """The caller holds the user's row lock."""
    await conn.execute(
        "UPDATE sessions SET revoked_at = now() WHERE user_id = %s AND revoked_at IS NULL",
        (user_id,),
    )
