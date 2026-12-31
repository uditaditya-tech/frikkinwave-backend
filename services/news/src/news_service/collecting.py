"""One run of news-job, every 30 minutes.

    fetch --> save new ones --> what do they mean? --> same story as another? --> join it
                                                       '--> no: label it --> new story

It holds a lock, so two runs never make two stories out of one. Everything happens on the
connection that holds the lock: if that is lost, so is the run. Each article is finished in
its own transaction, and the next run continues with what is left.
"""

import uuid
from collections import Counter
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from frikkinwave_service.database import Connection, fetch_all, fetch_one
from frikkinwave_service.logs import Log
from frikkinwave_service.models import BadAnswer, Models
from psycopg import AsyncConnection

from news_service import stories
from news_service.articles import Article, Articles
from news_service.labels import label

log = Log(__name__)
ATTEMPTS = 3
AT_ONCE = 100
# How similar two articles must be to count as one story. Depends on the model: measured
# with scripts/news_quality.py.
ALIKE = 0.76


@asynccontextmanager
async def only_run(address: str) -> AsyncIterator[Connection | None]:
    """None if another run is still at it."""
    conn = await AsyncConnection.connect(address, autocommit=True, connect_timeout=10)
    async with conn:
        row = await fetch_one(conn, "SELECT pg_try_advisory_lock(hashtext('news-job')) AS is_free")
        yield conn if row and row["is_free"] else None


async def collect(
    conn: Connection, source: Articles, model: Models, *, alike: float = ALIKE
) -> Counter[str]:
    """Raises Unavailable if the model is down or its budget used up. Nothing is lost."""
    oldest = datetime.now(UTC) - timedelta(days=stories.COMPARED_DAYS)
    # Too old for a story to join, and no news any more.
    found = [one for one in await source.newest() if one.published_at > oldest]
    result = Counter(new=await save(conn, found))
    await _give_up_on_old(conn, oldest)
    summaries = {one.url: one.summary for one in found}
    waiting = await fetch_all(
        conn,
        """SELECT id, source_id, url, title, published_at, embedding FROM news_articles
           WHERE status = 'new' ORDER BY published_at, id LIMIT %(most)s""",
        most=AT_ONCE,
    )
    for article in waiting:
        article["text"] = f"{article['title']}\n{summaries.get(article['url'], '')}".strip()
    await _understand(conn, model, waiting)
    others = await stories.recent(conn)
    for article in waiting:
        if article["embedding"]:
            result[await _finish(conn, model, article, others, alike)] += 1
    await _clean(conn)
    return result


async def save(conn: Connection, articles: Iterable[Article]) -> int:
    """Returns how many were not known yet."""
    new = 0
    for one in articles:
        async with conn.transaction():
            source = await fetch_one(
                conn,
                """INSERT INTO news_sources (id, domain, name) VALUES (%(id)s, %(domain)s, %(name)s)
                   ON CONFLICT (domain) DO UPDATE SET domain = excluded.domain
                   RETURNING id, is_enabled""",
                id=uuid.uuid4(),
                domain=one.domain,
                name=one.publisher,
            )
            assert source is not None  # noqa: S101
            if not source["is_enabled"]:
                continue
            added = await conn.execute(
                """INSERT INTO news_articles (id, source_id, url, title, published_at)
                   VALUES (%s, %s, %s, %s, least(%s, now())) ON CONFLICT (url) DO NOTHING""",
                (uuid.uuid4(), source["id"], one.url, one.title, one.published_at),
            )
            new += added.rowcount
    return new


async def _understand(conn: Connection, model: Models, articles: list[dict[str, Any]]) -> None:
    """Saved at once, so that nothing is paid for twice after a crash."""
    missing = [article for article in articles if not article["embedding"]]
    if not missing:
        return
    try:
        vectors = await model.embed([article["text"] for article in missing])
    except BadAnswer:
        if len(missing) == 1:
            await _failed(conn, missing[0])
            return
        for article in missing:  # one of them is bad, alone the others succeed
            await _understand(conn, model, [article])
        return
    for article, vector in zip(missing, vectors, strict=True):
        await conn.execute(
            "UPDATE news_articles SET embedding = %s::real[] WHERE id = %s", (vector, article["id"])
        )
        article["embedding"] = vector


async def _finish(
    conn: Connection,
    model: Models,
    article: dict[str, Any],
    others: list[tuple[UUID, list[float]]],
    alike: float,
) -> str:
    embedding = article["embedding"]
    if story := stories.closest(embedding, others, alike):
        # Already labelled, so nothing more is paid for it.
        async with conn.transaction():
            await stories.join(conn, article, story)
        others.append((story, embedding))
        return "joined"
    try:
        found = await label(model, article["text"])
    except BadAnswer:
        return await _failed(conn, article)
    async with conn.transaction():
        if not found.is_music:
            await stories.finish(conn, article["id"], None)
            return "not music"
        story = await stories.create(conn, article, found)
    others.append((story, embedding))
    return "published"


async def _failed(conn: Connection, article: dict[str, Any]) -> str:
    log.warning("The model cannot read an article", article_id=str(article["id"]))
    await conn.execute(
        """UPDATE news_articles SET attempts = attempts + 1,
                  status = CASE WHEN attempts + 1 >= %s THEN 'skipped' ELSE 'new' END
           WHERE id = %s""",
        (ATTEMPTS, article["id"]),
    )
    return "failed"


async def _give_up_on_old(conn: Connection, oldest: datetime) -> None:
    """After a long outage of the model."""
    await conn.execute(
        "UPDATE news_articles SET status = 'skipped' WHERE status = 'new' AND published_at < %s",
        (oldest,),
    )


async def _clean(conn: Connection) -> None:
    """Links of published stories stay, because people may have commented on those."""
    await conn.execute(
        """UPDATE news_articles SET embedding = NULL WHERE embedding IS NOT NULL
             AND (status = 'skipped' OR published_at < now() - make_interval(days => %s))""",
        (stories.COMPARED_DAYS + 1,),
    )
    await conn.execute(
        """DELETE FROM news_articles
           WHERE status = 'skipped' AND published_at < now() - interval '30 days'"""
    )
