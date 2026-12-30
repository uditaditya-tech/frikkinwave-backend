import uuid
from functools import partial
from uuid import UUID

import psycopg
import pytest

from tests.contracts.conftest import Conn, Database

CONCERT = """INSERT INTO concerts (id, venue_id, client_request_id, title, starts_at, time_zone)
             VALUES (%s, %s, %s, 'Show', now() + %s::interval, 'Asia/Kolkata')"""
REMIND = """UPDATE concerts SET reminded_for = starts_at, version = version + 1
            WHERE id IN (SELECT id FROM concerts
                         WHERE status = 'scheduled' AND starts_at > now()
                           AND starts_at <= now() + interval '24 hours'
                           AND reminded_for IS DISTINCT FROM starts_at
                         ORDER BY starts_at LIMIT 100 FOR UPDATE SKIP LOCKED)
            RETURNING id"""
OPPORTUNITY = """INSERT INTO opportunities
                     (id, type, author_id, client_request_id, title, jampad_id, closes_at)
                 VALUES (%s, %s, gen_random_uuid(), gen_random_uuid(), 'Drummer', %s,
                         now() + %s::interval)"""
APPLY = "INSERT INTO applications (id, opportunity_id, applicant_id) VALUES (%s, %s, %s)"
INVITE = """INSERT INTO jam_invites (id, inviter_id, invitee_id)
            VALUES (gen_random_uuid(), %s, %s)"""


@pytest.fixture(scope="module", autouse=True)
def _tables(db: Database) -> None:
    db.load("_shared.sql", "concert.sql", "opportunity.sql")


def audition(db: Database) -> UUID:
    new = uuid.uuid4()
    db.run(OPPORTUNITY, new, "audition", None, "1 day")
    return new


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


def test_opportunity_rules(db: Database) -> None:
    db.rejects(
        "only_jams_suggest_a_jampad", OPPORTUNITY, uuid.uuid4(), "audition", uuid.uuid4(), "1 day"
    )
    db.rejects("open_for_90_days_at_most", OPPORTUNITY, uuid.uuid4(), "jam", None, "100 days")
    target, person, application = audition(db), uuid.uuid4(), uuid.uuid4()
    db.run(APPLY, application, target, person)
    db.rejects("applicant_id", APPLY, uuid.uuid4(), target, person)
    attach = """INSERT INTO application_attachments (id, application_id, position, kind, url)
                VALUES (gen_random_uuid(), %s, 0, %s, %s)"""
    db.rejects("value_matches_kind", attach, application, "pdf", "https://example.com")
    db.rejects("url", attach, application, "link", "http://example.com")


def test_two_admins_deciding_at_once_give_one_answer(db: Database) -> None:
    def decide(conn: Conn, application: UUID, status: str) -> int:
        return conn.execute(
            """UPDATE applications
               SET status = %s, decided_by = gen_random_uuid(), decided_at = now()
               WHERE id = %s AND status IN ('applied', 'shortlisted')""",
            (status, application),
        ).rowcount

    for _ in range(30):
        application = uuid.uuid4()
        db.run(APPLY, application, audition(db), uuid.uuid4())
        results = db.race(
            partial(decide, application=application, status="selected"),
            partial(decide, application=application, status="rejected"),
        )
        assert sorted(results) == [0, 1]


def test_nobody_applies_after_closing(db: Database) -> None:
    target = audition(db)
    with psycopg.connect(db.dsn) as closing, psycopg.connect(db.dsn) as applying:
        closing.execute("UPDATE opportunities SET status = 'closed' WHERE id = %s", (target,))
        applying.execute("SET lock_timeout = '200ms'")
        still_open = """SELECT 1 FROM opportunities
                        WHERE id = %s AND status = 'open' AND closes_at > now() FOR SHARE"""
        with pytest.raises(psycopg.errors.LockNotAvailable), applying.transaction():
            applying.execute(still_open, (target,))  # must wait for the close to finish
        closing.commit()
        assert applying.execute(still_open, (target,)).fetchone() is None


def test_musicians_inviting_each_other_at_once_make_one_invite(db: Database) -> None:
    def invite(conn: Conn, inviter: UUID, invitee: UUID) -> int:
        try:
            conn.execute(INVITE, (inviter, invitee))
            conn.commit()
        except psycopg.errors.UniqueViolation:
            return 0
        return 1

    for _ in range(30):
        one, two = uuid.uuid4(), uuid.uuid4()
        results = db.race(
            partial(invite, inviter=one, invitee=two), partial(invite, inviter=two, invitee=one)
        )
        assert sorted(results) == [0, 1]
    db.rejects("nobody_invites_themselves", INVITE, one, one)
