import datetime as dt
import random
import re
import uuid
from uuid import UUID

import pytest

from tests.contracts.conftest import Conn, Database

ITEM = """INSERT INTO feed_items
              (id, source_event_id, type, actor_profile_id, subject_type, subject_id, occurred_at)
          VALUES (%s, %s, 'post', %s, 'post', gen_random_uuid(), %s)"""
WRITE = """INSERT INTO feed_entries (owner_profile_id, feed_item_id, occurred_at)
           SELECT owner, %s, %s FROM unnest(%s::uuid[]) AS owner ON CONFLICT DO NOTHING"""
READ = """
    WITH found AS (
        (SELECT feed_item_id, occurred_at FROM feed_entries
         WHERE owner_profile_id = %s ORDER BY occurred_at DESC LIMIT 200)
        UNION
        SELECT m.feed_item_id, m.occurred_at FROM unnest(%s::uuid[]) AS followed (id)
        CROSS JOIN LATERAL (
            SELECT feed_item_id, occurred_at FROM feed_item_audiences
            WHERE target_type = 'profile' AND target_id = followed.id AND delivery = 'merge'
            ORDER BY occurred_at DESC LIMIT 200) AS m
    )
    SELECT feed_item_id FROM found ORDER BY occurred_at DESC LIMIT 200"""
NOW = dt.datetime.now(dt.UTC)


@pytest.fixture(scope="module", autouse=True)
def _tables(db: Database) -> None:
    db.load("_shared.sql", "feed.sql")


def test_rules(db: Database) -> None:
    event = uuid.uuid4()
    db.run(ITEM, uuid.uuid4(), event, uuid.uuid4(), NOW)
    db.rejects("source_event_id", ITEM, uuid.uuid4(), event, uuid.uuid4(), NOW)
    db.rejects("only_news_has_no_actor", ITEM, uuid.uuid4(), uuid.uuid4(), None, NOW)


def test_every_follower_limit_gives_the_same_feeds(db: Database) -> None:
    chooser = random.Random(7)
    bands = [uuid.uuid4() for _ in range(12)]
    # The first band is the celebrity: nearly everyone follows it.
    follows = {
        uuid.uuid4(): [
            *chooser.sample(bands[1:], chooser.randint(0, 6)),
            *(bands[:1] if chooser.random() < 0.9 else []),
        ]
        for _ in range(60)
    }
    fans = {band: [person for person in follows if band in follows[person]] for band in bands}
    audiences = [chooser.sample(bands, chooser.randint(1, 4)) for _ in range(60)]

    def feeds(limit: int) -> tuple[dict[UUID, list[int]], int]:
        db.run("TRUNCATE feed_item_audiences, feed_entries, feed_items")
        number: dict[UUID, int] = {}
        for index, audience in enumerate(audiences):
            item, at = uuid.uuid4(), NOW - dt.timedelta(minutes=index)
            number[item] = index
            db.run(ITEM, item, uuid.uuid4(), uuid.uuid4(), at)
            for band in audience:
                delivery = "fanout" if len(fans[band]) <= limit else "merge"
                db.run(
                    "INSERT INTO feed_item_audiences VALUES (%s, 'profile', %s, %s, %s)",
                    item,
                    band,
                    delivery,
                    at,
                )
                if delivery == "fanout":
                    db.run(WRITE, item, at, fans[band])
                    db.run(WRITE, item, at, fans[band])  # a repeated job
        shown = {
            person: [number[row[0]] for row in db.rows(READ, person, followed)]
            for person, followed in follows.items()
        }
        return shown, db.value("SELECT count(*) FROM feed_entries")

    wanted = {
        person: [i for i, audience in enumerate(audiences) if set(audience) & set(followed)]
        for person, followed in follows.items()
    }
    (fan_in, none), (fan_out, most), (hybrid, some) = feeds(0), feeds(10**9), feeds(40)
    assert fan_in == fan_out == hybrid == wanted
    assert none == 0 < some < most


def test_fan_out_with_repeats_writes_each_entry_once(db: Database) -> None:
    owners, item = [uuid.uuid4() for _ in range(20_000)], uuid.uuid4()
    batches = [owners[i : i + 1000] for i in range(0, len(owners), 1000)]

    def worker(conn: Conn) -> None:
        for batch in random.sample(batches, len(batches)):
            conn.execute(WRITE, (item, NOW, sorted(batch)))
            conn.commit()

    db.race(worker, worker, worker)
    assert db.value("SELECT count(*) FROM feed_entries WHERE feed_item_id = %s", item) == 20_000


def test_reading_one_feed_touches_one_partition(db: Database) -> None:
    plan = db.rows(
        """EXPLAIN SELECT feed_item_id FROM feed_entries WHERE owner_profile_id = %s
           ORDER BY occurred_at DESC LIMIT 200""",
        uuid.uuid4(),
    )
    # One scan can name its partition twice: for the table and for its index.
    assert len(set(re.findall(r"feed_entries_p\d+", str(plan)))) == 1
