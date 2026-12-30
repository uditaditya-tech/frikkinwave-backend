import os
import uuid
from uuid import UUID

import psycopg
import pytest

from tests.contracts.conftest import Conn, Database

USER = "INSERT INTO users (id, email) VALUES (%s, 'someone@example.com')"
SESSION = """INSERT INTO sessions (id, user_id, refresh_token_hash, csrf_token_hash)
             VALUES (%s, %s, %s, %s)"""


@pytest.fixture(scope="module", autouse=True)
def _tables(db: Database) -> None:
    db.load("_shared.sql", "auth.sql")


@pytest.fixture
def user(db: Database) -> UUID:
    new = uuid.uuid4()
    db.run(USER, new)
    return new


def test_user_rules(db: Database, user: UUID) -> None:
    db.rejects(
        "only_deleted_users_have_no_email", "UPDATE users SET email = NULL WHERE id = %s", user
    )
    db.rejects("deletion_has_a_date", "UPDATE users SET status = 'deleting' WHERE id = %s", user)
    db.run(
        "UPDATE users SET status = 'deleting', deletion_requested_at = now() WHERE id = %s", user
    )
    db.run("UPDATE users SET status = 'deleted', email = NULL WHERE id = %s", user)


def test_token_hash_must_be_sha256(db: Database, user: UUID) -> None:
    db.rejects("refresh_token_hash", SESSION, uuid.uuid4(), user, b"short", os.urandom(32))


def test_two_tabs_refreshing_at_once_both_stay_signed_in(db: Database, user: UUID) -> None:
    def refresh(conn: Conn, session: UUID, presented: bytes) -> str:
        rotated = conn.execute(
            """UPDATE sessions SET previous_token_hash = refresh_token_hash,
                   refresh_token_hash = %s, rotated_at = clock_timestamp()
               WHERE id = %s AND refresh_token_hash = %s
                 AND revoked_at IS NULL AND expires_at > now()""",
            (os.urandom(32), session, presented),
        ).rowcount
        if rotated:
            return "rotated"
        tolerated = conn.execute(
            """SELECT 1 FROM sessions WHERE id = %s AND previous_token_hash = %s
                 AND rotated_at > clock_timestamp() - interval '30 seconds'""",
            (session, presented),
        ).fetchone()
        return "tolerated" if tolerated else "revoked"

    for _ in range(30):
        session, token = uuid.uuid4(), os.urandom(32)
        db.run(SESSION, session, user, token, os.urandom(32))
        results = db.race(*[lambda c, s=session, t=token: refresh(c, s, t)] * 2)
        assert sorted(results) == ["rotated", "tolerated"]


def test_two_first_sign_ins_at_once_make_one_user(db: Database) -> None:
    def sign_in(conn: Conn, subject: str) -> UUID:
        new = uuid.uuid4()
        try:
            conn.execute(USER, (new,))
            conn.execute("INSERT INTO identities VALUES ('google', %s, %s)", (subject, new))
            conn.commit()
        except psycopg.errors.UniqueViolation:
            conn.rollback()
        row = conn.execute(
            "SELECT user_id FROM identities WHERE provider_user_id = %s", (subject,)
        ).fetchone()
        assert row is not None
        found: UUID = row[0]
        return found

    before = db.value("SELECT count(*) FROM users")
    for number in range(30):
        first, second = db.race(*[lambda c, n=number: sign_in(c, f"sub-{n}")] * 2)
        assert first == second
    assert db.value("SELECT count(*) FROM users") == before + 30
