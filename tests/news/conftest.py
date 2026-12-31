"""A News database, a source and a model that do what a test says. Nothing costs money."""

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from frikkinwave.events.v1.news_pb2 import NewsEvent
from frikkinwave_service.database import Connection
from frikkinwave_service.models import BadAnswer, Pretend
from news_service.articles import Article
from news_service.collecting import collect, only_run
from news_service.labels import guess

from tests.conftest import Database


def article(name: str, title: str, *, publisher: str = "one", hours: float = 1) -> Article:
    domain = f"{publisher}.example.com"
    moment = datetime.now(UTC) - timedelta(hours=hours)
    return Article(f"https://{domain}/{name}", title, "", domain, publisher.title(), moment)


class Model(Pretend):
    """Counts what it is asked."""

    def __init__(self) -> None:
        super().__init__(self._say)
        self.embedded: list[str] = []
        self.labelled: list[str] = []
        self.says: Any = None
        self.broken: Exception | None = None  # for labels
        self.refuses = "nothing"  # texts with this cannot be embedded

    def _say(self, text: str) -> object:
        self.labelled.append(text)
        if self.broken:
            raise self.broken
        return self.says or guess(text)

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        if any(self.refuses in text for text in texts):
            raise BadAnswer("strange")
        self.embedded += texts
        return await super().embed(texts)


class News:
    def __init__(self, db: Database) -> None:
        self.db = db
        self.model = Model()
        self.articles: list[Article] = []

    async def newest(self) -> list[Article]:
        return self.articles

    @asynccontextmanager
    async def lock(self) -> AsyncIterator[Connection | None]:
        async with only_run(self.db.dsn) as conn:
            yield conn

    async def run(self, *articles: Article) -> dict[str, int]:
        self.articles = list(articles)
        async with self.lock() as conn:
            assert conn is not None
            return dict(await collect(conn, self, self.model))

    def events(self) -> list[NewsEvent]:
        rows = self.db.rows("SELECT payload FROM outbox_events ORDER BY position")
        return [NewsEvent.FromString(row[0]) for row in rows]

    def kinds(self) -> list[str]:
        return [str(event.WhichOneof("payload")) for event in self.events()]


@pytest.fixture(scope="module", autouse=True)
def _tables(db: Database) -> None:
    db.load("_shared.sql", "news.sql")


@pytest.fixture
def news(db: Database) -> News:
    db.run("TRUNCATE news_sources, news_stories, news_articles, news_story_genres, outbox_events")
    return News(db)
