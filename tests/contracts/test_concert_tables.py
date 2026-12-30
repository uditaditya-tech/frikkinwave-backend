import uuid
from uuid import UUID

import pytest

from tests.conftest import Conn, Database

CONCERT = """INSERT INTO concerts (id, venue_id, client_request_id, title, starts_at, time_zone)
             VALUES (%s, %s, %s, 'Show', now() + %s::interval, 'Asia/Kolkata')"""
REMIND = """UPDATE concerts SET reminded_for = starts_at, version = version + 1
            WHERE id IN (SELECT id FROM concerts
                         WHERE status = 'scheduled' AND starts_at > now()
                           AND starts_at <= now() + interval '24 hours'
                           AND reminded_for IS DISTINCT FROM starts_at
                         ORDER BY starts_at LIMIT 100 FOR UPDATE SKIP LOCKED)
            RETURNING id"""


@pytest.fixture(scope="module", autouse=True)
def _tables(db: Database) -> None:
    db.load("_shared.sql", "concert.sql")


def test_reminder_jobs_running_at_once_remind_each_concert_once(db: Database) -> None:
    venue, first, request = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    db.run(CONCERT, first, venue, request, "5 hours")
    db.rejects("client_request_id", CONCERT, uuid.uuid4(), venue, request, "5 hours")
    for _ in range(149):
        db.run(CONCERT, uuid.uuid4(), venue, uuid.uuid4(), "6 hours")
    db.run(CONCERT, uuid.uuid4(), venue, uuid.uuid4(), "3 days")

    def job(conn: Conn) -> list[UUID]:
        return [row[0] for row in conn.execute(REMIND).fetchall()]

    reminded = [item for _ in range(4) for batch in db.race(job, job, job) for item in batch]
    assert len(reminded) == len(set(reminded)) == 150

    db.run("UPDATE concerts SET starts_at = starts_at + interval '1 hour' WHERE id = %s", first)
    assert job(db.conn) == [first]
