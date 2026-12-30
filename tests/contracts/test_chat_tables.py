import uuid
from functools import partial
from uuid import UUID

import pytest

from tests.contracts.conftest import Conn, Database


@pytest.fixture(scope="module", autouse=True)
def _tables(db: Database) -> None:
    db.load("_shared.sql", "chat.sql")


def send(conn: Conn, me: UUID, to: UUID, client_id: UUID) -> int | None:
    """The sending steps written in chat.sql. None means "wait for a reply"."""
    low, high = sorted((me, to))
    conn.execute(
        """INSERT INTO conversations (id, profile_low, profile_high, requested_by)
           VALUES (gen_random_uuid(), %s, %s, %s) ON CONFLICT DO NOTHING""",
        (low, high, me),
    )
    row = conn.execute(
        """SELECT id, status, requested_by, last_seq FROM conversations
           WHERE profile_low = %s AND profile_high = %s FOR UPDATE""",
        (low, high),
    ).fetchone()
    assert row is not None
    conversation, status, requested_by, last_seq = row
    sent = conn.execute(
        """SELECT seq FROM messages WHERE conversation_id = %s AND sender_user_id = %s
             AND client_message_id = %s""",
        (conversation, me, client_id),
    ).fetchone()
    if sent:
        conn.commit()
        return int(sent[0])
    if status != "accepted":
        if requested_by != me:
            status = "accepted"
        elif status == "declined" or last_seq:
            conn.rollback()
            return None
    conn.execute(
        """INSERT INTO messages (conversation_id, seq, sender_profile_id, sender_user_id,
                                 client_message_id, body)
           VALUES (%s, %s, %s, %s, %s, 'hello')""",
        (conversation, last_seq + 1, me, me, client_id),
    )
    conn.execute(
        "UPDATE conversations SET last_seq = %s, status = %s WHERE id = %s",
        (last_seq + 1, status, conversation),
    )
    conn.commit()
    return int(last_seq) + 1


def test_writing_to_each_other_first_at_once_keeps_both(db: Database) -> None:
    for _ in range(30):
        one, two = uuid.uuid4(), uuid.uuid4()
        results = db.race(
            partial(send, me=one, to=two, client_id=uuid.uuid4()),
            partial(send, me=two, to=one, client_id=uuid.uuid4()),
        )
        assert set(results) == {1, 2}
        status = db.value("SELECT status FROM conversations WHERE profile_low = %s", min(one, two))
        assert status == "accepted"


def test_only_one_first_message_is_held(db: Database) -> None:
    for _ in range(30):
        one, two = uuid.uuid4(), uuid.uuid4()
        results = db.race(
            *[partial(send, me=one, to=two, client_id=uuid.uuid4()) for _ in range(2)]
        )
        assert set(results) == {1, None}


def test_declined_stays_closed_until_the_other_side_writes(db: Database) -> None:
    one, two = uuid.uuid4(), uuid.uuid4()
    send(db.conn, one, two, uuid.uuid4())
    db.run("UPDATE conversations SET status = 'declined' WHERE requested_by = %s", one)
    assert send(db.conn, one, two, uuid.uuid4()) is None
    assert send(db.conn, two, one, uuid.uuid4()) == 2
    assert send(db.conn, one, two, uuid.uuid4()) == 3


def test_messages_are_numbered_without_gaps_or_repeats(db: Database) -> None:
    one, two = uuid.uuid4(), uuid.uuid4()
    send(db.conn, one, two, uuid.uuid4())
    send(db.conn, two, one, uuid.uuid4())

    def write(conn: Conn, me: UUID, to: UUID) -> None:
        for _ in range(50):
            client_id = uuid.uuid4()
            assert send(conn, me, to, client_id) == send(conn, me, to, client_id)  # a retry

    db.race(*[partial(write, me=one, to=two), partial(write, me=two, to=one)] * 2)
    numbers = db.rows(
        """SELECT seq FROM messages JOIN conversations ON id = conversation_id
           WHERE requested_by = %s ORDER BY seq""",
        one,
    )
    assert [row[0] for row in numbers] == list(range(1, 203))
