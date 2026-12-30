import random
import threading
import uuid
from uuid import UUID

import psycopg
import pytest

from tests.conftest import Conn, Database


@pytest.fixture(scope="module", autouse=True)
def _tables(db: Database) -> None:
    db.load("_shared.sql", "notification.sql")


def people(db: Database, count: int) -> list[UUID]:
    new = [uuid.uuid4() for _ in range(count)]
    for person in new:
        db.run("INSERT INTO recipients (user_id) VALUES (%s)", person)
    return new


def notify(conn: Conn, event: UUID, users: list[UUID], collapse_key: str | None = None) -> None:
    """The steps for a batch written in notification.sql."""
    locked = conn.execute(
        """SELECT user_id, last_seq FROM recipients WHERE user_id = ANY(%s)
           ORDER BY user_id FOR UPDATE""",
        (users,),
    ).fetchall()
    for user, last_seq in locked:
        known = conn.execute(
            """SELECT 1 FROM notifications WHERE user_id = %s
                 AND (source_event_id = %s OR (collapse_key = %s AND read_at IS NULL))""",
            (user, event, collapse_key),
        ).fetchone()
        if known:
            continue
        conn.execute(
            """INSERT INTO notifications (user_id, seq, type, profile_id, subject_type,
                                          subject_id, source_event_id, collapse_key)
               VALUES (%s, %s, 'comment', gen_random_uuid(), 'post', gen_random_uuid(), %s, %s)""",
            (user, last_seq + 1, event, collapse_key),
        )
        conn.execute("UPDATE recipients SET last_seq = %s WHERE user_id = %s", (last_seq + 1, user))
    conn.commit()


def test_everyone_is_told_once_and_a_resuming_reader_misses_nothing(db: Database) -> None:
    users = people(db, 20)
    events = [(uuid.uuid4(), random.sample(users, 12)) for _ in range(40)]
    watched, seen, finished = users[0], list[int](), threading.Event()

    def reader() -> None:
        with psycopg.connect(db.dsn, autocommit=True) as conn:
            while True:
                last_look = finished.is_set()
                rows = conn.execute(
                    "SELECT seq FROM notifications WHERE user_id = %s AND seq > %s ORDER BY seq",
                    (watched, seen[-1] if seen else 0),
                )
                seen.extend(row[0] for row in rows)
                if last_look:
                    return

    def worker(conn: Conn) -> None:
        for event, told in random.sample(events, len(events)):
            notify(conn, event, told)

    thread = threading.Thread(target=reader)
    thread.start()
    try:
        db.race(worker, worker, worker)
    finally:
        finished.set()
        thread.join(timeout=30)
    assert db.value("SELECT count(*) FROM notifications") == 40 * 12
    assert seen == list(range(1, sum(watched in told for _, told in events) + 1))


def test_many_messages_make_one_unread_alert(db: Database) -> None:
    user = people(db, 1)

    def worker(conn: Conn) -> None:
        for _ in range(10):
            notify(conn, uuid.uuid4(), user, "conversation:1")

    db.race(worker, worker, worker)
    count = "SELECT count(*) FROM notifications WHERE collapse_key = 'conversation:1'"
    assert db.value(count) == 1
    db.run("UPDATE notifications SET read_at = now() WHERE collapse_key = 'conversation:1'")
    notify(db.conn, uuid.uuid4(), user, "conversation:1")
    assert db.value(count) == 2


def test_rules(db: Database) -> None:
    profile = "INSERT INTO known_profiles VALUES (gen_random_uuid(), %s, %s, 1)"
    db.run(profile, "Rude", "hidden")
    db.run(profile, "", "deleted")
    db.rejects("deleted_profiles_have_no_name", profile, "Rude", "deleted")
    db.rejects("status", profile, "Rude", "gone")
