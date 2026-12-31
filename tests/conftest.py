"""One real Postgres for all tests, with a fresh database per test file."""

import threading
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, LiteralString

import psycopg
import pytest
import yaml
from psycopg import sql
from testcontainers.community.postgres import PostgresContainer

ROOT = Path(__file__).parent.parent
CONTRACTS = ROOT / "contracts"
# A table design moves here from contracts/tables when its service is built, where it
# is the first migration. So there is only ever one copy.
TABLES = {
    "_shared.sql": ROOT / "libs/service/src/frikkinwave_service/event_tables_v1.sql",
    "auth.sql": ROOT / "services/auth/src/auth_service/migrations/versions/v0001_tables.sql",
    "profile.sql": ROOT
    / "services/profile/src/profile_service/migrations/versions/v0001_tables.sql",
    "social.sql": ROOT / "services/social/src/social_service/migrations/versions/v0001_tables.sql",
    "concert.sql": ROOT
    / "services/concert/src/concert_service/migrations/versions/v0001_tables.sql",
    "opportunity.sql": ROOT
    / "services/opportunity/src/opportunity_service/migrations/versions/v0001_tables.sql",
    "feed.sql": ROOT / "services/feed/src/feed_service/migrations/versions/v0001_tables.sql",
    "chat.sql": ROOT / "services/chat/src/chat_service/migrations/versions/v0001_tables.sql",
    "notification.sql": ROOT
    / "services/notification/src/notification_service/migrations/versions/v0001_tables.sql",
    "news.sql": ROOT / "services/news/src/news_service/migrations/versions/v0001_tables.sql",
    "moderation.sql": ROOT
    / "services/social/src/social_service/migrations/versions/v0002_reporting.sql",
}

type Conn = psycopg.Connection


def image(service: str) -> str:
    """The image compose.yaml pins, so tests and development use the same one."""
    compose = yaml.safe_load((ROOT / "compose.yaml").read_text())
    return str(compose["services"][service]["image"])


class Database:
    def __init__(self, dsn: str) -> None:
        self.dsn = dsn
        self.conn = psycopg.connect(dsn, autocommit=True)

    def load(self, *names: str) -> None:
        for name in names:
            self.conn.execute(TABLES.get(name, CONTRACTS / "tables" / name).read_text())

    def run(self, query: LiteralString, *args: object) -> None:
        self.conn.execute(query, args)

    def rows(self, query: LiteralString, *args: object) -> list[tuple[Any, ...]]:
        return self.conn.execute(query, args).fetchall()

    def value(self, query: LiteralString, *args: object) -> Any:
        row = self.conn.execute(query, args).fetchone()
        assert row is not None
        return row[0]

    def rejects(self, constraint: str, query: LiteralString, *args: object) -> None:
        """The database itself must refuse this, because of the named rule."""
        with pytest.raises(psycopg.errors.IntegrityError) as caught:
            self.conn.execute(query, args)
        assert constraint in str(caught.value)

    def race[T](self, *functions: Callable[[Conn], T]) -> list[T]:
        """Run every function at the same moment, each on its own connection."""
        results: dict[int, T] = {}
        errors: list[Exception] = []
        gate = threading.Barrier(len(functions))

        def work(index: int, function: Callable[[Conn], T]) -> None:
            try:
                with psycopg.connect(self.dsn) as conn:
                    gate.wait(timeout=30)
                    results[index] = function(conn)
            except Exception as error:
                errors.append(error)

        threads = [threading.Thread(target=work, args=item) for item in enumerate(functions)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        if errors:
            raise errors[0]
        assert len(results) == len(functions), "a thread did not finish"
        return [results[index] for index in range(len(functions))]


@pytest.fixture(scope="session")
def postgres() -> Iterator[str]:
    container = PostgresContainer(image("postgres-core"), driver=None)
    # Test data is thrown away, so skip waiting for the disk.
    with container.with_command("postgres -c fsync=off -c max_connections=100") as running:
        yield running.get_connection_url()


@pytest.fixture(scope="module")
def db(postgres: str) -> Iterator[Database]:
    name = f"test_{uuid.uuid4().hex}"
    with psycopg.connect(postgres, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    database = Database(postgres.rsplit("/", 1)[0] + "/" + name)
    yield database
    database.conn.close()
