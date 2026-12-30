import uuid

import psycopg
import pytest

from tests.contracts.conftest import Database


@pytest.fixture(scope="module", autouse=True)
def _tables(db: Database) -> None:
    db.load("_shared.sql", "news.sql")


def test_rules(db: Database) -> None:
    add_source = "INSERT INTO news_sources (id, name, feed_url) VALUES (%s, %s, %s)"
    source = uuid.uuid4()
    db.run(add_source, source, "One", "https://example.com/feed")
    db.rejects("feed_url", add_source, uuid.uuid4(), "Two", "http://example.com/other")
    article = """INSERT INTO news_articles (id, source_id, url, title, published_at)
                 VALUES (gen_random_uuid(), %s, 'https://example.com/a', 'Title', now())"""
    db.run(article, source)
    db.rejects("url", article, source)
    db.rejects("done_means_in_a_story", "UPDATE news_articles SET status = 'done'")


def test_a_second_run_of_the_job_leaves(db: Database) -> None:
    lock = "SELECT pg_try_advisory_lock(hashtext('news-job'))"
    with psycopg.connect(db.dsn) as second:
        assert db.value(lock) is True
        assert second.execute(lock).fetchone() == (False,)
