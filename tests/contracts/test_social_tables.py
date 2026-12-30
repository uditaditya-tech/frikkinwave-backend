import random
import threading
import uuid
from collections import Counter
from functools import partial
from uuid import UUID

import pytest

from tests.contracts.conftest import Conn, Database

COMMENT = """INSERT INTO comments
                 (id, target_type, target_id, author_profile_id, client_comment_id, body)
             VALUES (gen_random_uuid(), 'post', %s, %s, %s, %s)"""


@pytest.fixture(scope="module", autouse=True)
def _tables(db: Database) -> None:
    db.load("_shared.sql", "social.sql", "moderation.sql")


def post(db: Database) -> tuple[UUID, list[UUID]]:
    new, images = uuid.uuid4(), [uuid.uuid4(), uuid.uuid4()]
    db.run(
        "INSERT INTO posts (id, author_profile_id, status) VALUES (%s, %s, 'processing')",
        new,
        uuid.uuid4(),
    )
    for position, item in enumerate(images):
        db.run(
            """INSERT INTO post_images (id, post_id, position, content_type)
               VALUES (%s, %s, %s, 'image/png')""",
            item,
            new,
            position,
        )
    return new, images


def approve(conn: Conn, target: UUID, item: UUID, before_check: threading.Barrier | None) -> int:
    """before_check: skip the lock and pause, to show what the lock prevents."""
    if before_check is None:
        conn.execute("SELECT 1 FROM posts WHERE id = %s FOR UPDATE", (target,))
    changed = conn.execute(
        """UPDATE post_images SET status = 'approved', image_key = 'k', widths = '{320}',
               width = 320, height = 200
           WHERE id = %s AND status = 'pending'""",
        (item,),
    ).rowcount
    if before_check:
        before_check.wait(timeout=30)
    published = 0
    if changed:
        published = conn.execute(
            """UPDATE posts SET status = 'published', published_at = clock_timestamp()
               WHERE id = %(id)s AND status = 'processing' AND deleted_at IS NULL
                 AND NOT EXISTS (SELECT 1 FROM post_images
                                 WHERE post_id = %(id)s AND status <> 'approved')""",
            {"id": target},
        ).rowcount
    conn.commit()
    return published


def test_rules(db: Database) -> None:
    me, target, retry = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    db.rejects(
        "nobody_follows_themselves", "INSERT INTO follows VALUES (%s, 'profile', %s)", me, me
    )
    db.rejects("target_type", "INSERT INTO likes VALUES (%s, 'profile', %s)", me, target)
    db.run(COMMENT, target, me, retry, "hi")
    db.rejects("client_comment_id", COMMENT, target, me, retry, "hi")
    db.rejects("deleted_comments_are_blank", COMMENT, target, me, uuid.uuid4(), "")
    _, images = post(db)
    db.rejects(
        "approved_images_are_complete",
        "UPDATE post_images SET status = 'approved' WHERE id = %s",
        images[0],
    )


def test_images_finishing_at_once_publish_the_post_once(db: Database) -> None:
    for _ in range(30):
        target, images = post(db)
        # Each result arrives twice, as Kafka may do.
        results = db.race(
            *[
                lambda c, i=item, t=target: approve(c, t, i, None) + approve(c, t, i, None)
                for item in images
            ]
        )
        assert sum(results) == 1


def test_without_the_lock_the_post_would_never_be_published(db: Database) -> None:
    target, images = post(db)
    gate = threading.Barrier(2)
    assert db.race(*[lambda c, i=item: approve(c, target, i, gate) for item in images]) == [0, 0]


def test_like_counts_stay_exact_with_repeats_and_many_workers(db: Database) -> None:
    targets = [uuid.uuid4() for _ in range(5)]
    events = [
        (uuid.uuid4(), random.choice(targets), random.choice([1, 1, -1])) for _ in range(2000)
    ]

    def worker(conn: Conn) -> None:
        mine = random.sample(events, len(events))
        for start in range(0, len(mine), 200):
            batch = mine[start : start + 200]
            new = {
                row[0]
                for row in conn.execute(
                    """INSERT INTO processed_events (consumer, event_id)
                       SELECT 'counter', id FROM unnest(%s::uuid[]) AS id ORDER BY id
                       ON CONFLICT DO NOTHING RETURNING event_id""",
                    ([event for event, _, _ in batch],),
                )
            }
            totals: Counter[UUID] = Counter()
            for event, target, delta in batch:
                if event in new:
                    totals[target] += delta
            for target in sorted(totals):  # a fixed order prevents deadlocks
                conn.execute(
                    """INSERT INTO like_counts VALUES ('post', %s, %s)
                       ON CONFLICT (target_type, target_id)
                       DO UPDATE SET count = like_counts.count + excluded.count""",
                    (target, totals[target]),
                )
            conn.commit()

    db.race(*[worker] * 4)
    wanted: Counter[UUID] = Counter()
    for _, target, delta in events:
        wanted[target] += delta
    assert dict(db.rows("SELECT target_id, count FROM like_counts")) == dict(wanted)


def report(conn: Conn, target: UUID) -> None:
    while True:
        conn.execute(
            """INSERT INTO report_cases (id, target_type, target_id, owner_profile_id)
               VALUES (gen_random_uuid(), 'post', %s, gen_random_uuid())
               ON CONFLICT (target_type, target_id) WHERE status = 'open' DO NOTHING""",
            (target,),
        )
        case = conn.execute(
            """SELECT id FROM report_cases
               WHERE target_type = 'post' AND target_id = %s AND status = 'open' FOR UPDATE""",
            (target,),
        ).fetchone()
        if case:
            break
        conn.commit()  # a moderator closed it just now
    conn.execute("INSERT INTO reports VALUES (%s, gen_random_uuid(), 'spam')", case)
    conn.execute("UPDATE report_cases SET report_count = report_count + 1 WHERE id = %s", case)
    conn.commit()


def decide(conn: Conn, target: UUID) -> bool:
    case = conn.execute(
        """UPDATE report_cases SET status = 'closed', closed_at = now()
           WHERE target_id = %s AND status = 'open' RETURNING id""",
        (target,),
    ).fetchone()
    if case:
        conn.execute(
            """INSERT INTO moderation_actions (id, case_id, moderator_user_id, action)
               VALUES (gen_random_uuid(), %s, gen_random_uuid(), 'dismiss')""",
            case,
        )
    conn.commit()
    return case is not None


def test_reports_make_one_case_and_none_is_lost(db: Database) -> None:
    for _ in range(20):
        target = uuid.uuid4()
        db.race(*[partial(report, target=target)] * 4)
        assert db.rows("SELECT report_count FROM report_cases WHERE target_id = %s", target) == [
            (4,)
        ]
        db.race(partial(report, target=target), partial(decide, target=target))
        total = db.value("SELECT sum(report_count) FROM report_cases WHERE target_id = %s", target)
        assert total == 5


def test_only_one_moderator_decides(db: Database) -> None:
    for _ in range(20):
        target = uuid.uuid4()
        report(db.conn, target)
        assert sorted(db.race(*[partial(decide, target=target)] * 2)) == [False, True]


def test_a_ban_is_undone_once(db: Database) -> None:
    case, ban, person = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    db.run(
        """INSERT INTO report_cases (id, target_type, target_id, owner_profile_id)
           VALUES (%s, 'profile', gen_random_uuid(), gen_random_uuid())""",
        case,
    )
    act = """INSERT INTO moderation_actions
                 (id, case_id, moderator_user_id, action, subject_id, undoes_action_id)
             VALUES (%s, %s, gen_random_uuid(), %s, %s, %s)"""
    db.rejects("subject_when_needed", act, uuid.uuid4(), case, "ban_user", None, None)
    db.run(act, ban, case, "ban_user", person, None)
    db.rejects("one_decision_per_case", act, uuid.uuid4(), case, "dismiss", None, None)
    db.run(act, uuid.uuid4(), case, "lift_ban", person, ban)
    db.rejects("undoes_action_id", act, uuid.uuid4(), case, "lift_ban", person, ban)
