"""Stories: several articles about the same thing, shown once with a link to each publisher."""

import uuid
from math import sumprod
from typing import Any
from uuid import UUID

from frikkinwave.events.v1.news_pb2 import (
    NewsCategory,
    NewsEvent,
    NewsSourceLink,
    NewsStoryPublished,
    NewsStoryRemoved,
    NewsStorySnapshot,
    NewsStoryUpdated,
)
from frikkinwave_service.database import Connection, fetch_all, fetch_one
from frikkinwave_service.outbox import announcer

from news_service.labels import Label

announce = announcer("news")
COMPARED_DAYS = 3
SHOWN_DAYS = 7


async def recent(conn: Connection) -> list[tuple[UUID, list[float]]]:
    """Articles that a new one could be about the same thing as, with their stories."""
    rows = await fetch_all(
        conn,
        """SELECT a.story_id, a.embedding
           FROM news_articles a JOIN news_stories s ON s.id = a.story_id
           WHERE a.status = 'done' AND a.embedding IS NOT NULL
             AND a.published_at > now() - make_interval(days => %(days)s)
             -- Nobody sees an expired story any more. A removed one must not come back.
             AND (s.expires_at > now() OR s.status = 'removed')""",
        days=COMPARED_DAYS,
    )
    return [(row["story_id"], row["embedding"]) for row in rows]


def closest(
    embedding: list[float], others: list[tuple[UUID, list[float]]], alike: float
) -> UUID | None:
    """The story of the most similar article, if it is similar enough. All vectors have
    length 1, so the product is the similarity.
    """
    best = max(others, key=lambda one: sumprod(one[1], embedding), default=None)
    return best[0] if best and sumprod(best[1], embedding) >= alike else None


async def create(conn: Connection, article: dict[str, Any], label: Label) -> UUID:
    story = uuid.uuid4()
    await conn.execute(
        """INSERT INTO news_stories (id, headline, category, artist_names, country, event_on,
                                     published_at, expires_at)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s::timestamptz + make_interval(days => %s))""",
        (
            story,
            article["title"],
            label.category,
            label.artists,
            label.country,
            label.event_on,
            article["published_at"],
            article["published_at"],
            SHOWN_DAYS,
        ),
    )
    for genre in label.genres:
        await conn.execute(
            "INSERT INTO news_story_genres (story_id, genre_id) VALUES (%s, %s)", (story, genre)
        )
    await finish(conn, article["id"], story)
    fact = NewsStoryPublished(story=await snapshot(conn, story))
    await _publish(conn, story, 1, NewsEvent(news_story_published=fact))
    return story


async def join(conn: Connection, article: dict[str, Any], story: UUID) -> None:
    """Nothing is announced if this publisher is already linked, or the story was removed."""
    row = await fetch_one(
        conn, "SELECT status FROM news_stories WHERE id = %(id)s FOR UPDATE", id=story
    )
    assert row is not None  # noqa: S101 - articles refer to it
    linked = await fetch_one(
        conn,
        "SELECT 1 FROM news_articles WHERE story_id = %(id)s AND source_id = %(source)s LIMIT 1",
        id=story,
        source=article["source_id"],
    )
    await finish(conn, article["id"], story)
    if linked or row["status"] == "removed":
        return
    version = await _next_version(conn, story)
    fact = NewsStoryUpdated(story=await snapshot(conn, story))
    await _publish(conn, story, version, NewsEvent(news_story_updated=fact))


async def remove(conn: Connection, story: UUID) -> bool:
    """For takedown requests. Later articles about it do not bring it back."""
    row = await fetch_one(
        conn,
        """UPDATE news_stories SET status = 'removed', version = version + 1
           WHERE id = %(id)s AND status = 'published' RETURNING version""",
        id=story,
    )
    if row is None:
        return False
    fact = NewsStoryRemoved(story_id=str(story))
    await _publish(conn, story, row["version"], NewsEvent(news_story_removed=fact))
    return True


async def finish(conn: Connection, article: UUID, story: UUID | None) -> None:
    """Without a story it is skipped."""
    await conn.execute(
        "UPDATE news_articles SET status = %s, story_id = %s WHERE id = %s",
        ("done" if story else "skipped", story, article),
    )


async def snapshot(conn: Connection, story: UUID) -> NewsStorySnapshot:
    row = await fetch_one(
        conn,
        """SELECT headline, category, artist_names, country, published_at, expires_at,
                  ARRAY(SELECT genre_id::text FROM news_story_genres
                        WHERE story_id = s.id ORDER BY genre_id) AS genres
           FROM news_stories s WHERE id = %(id)s""",
        id=story,
    )
    assert row is not None  # noqa: S101 - every caller has just used it
    links = await fetch_all(
        conn,
        """SELECT name, url FROM (
               SELECT DISTINCT ON (a.source_id) s.name, a.url, a.published_at, a.id
               FROM news_articles a JOIN news_sources s ON s.id = a.source_id
               WHERE a.story_id = %(id)s
               ORDER BY a.source_id, a.published_at, a.id) first
           ORDER BY published_at, id""",
        id=story,
    )
    found = NewsStorySnapshot(
        id=str(story),
        headline=row["headline"],
        category=NewsCategory.Value(f"NEWS_CATEGORY_{row['category'].upper()}"),
        artist_names=row["artist_names"],
        country=row["country"] or "",
        genre_ids=row["genres"],
        sources=[NewsSourceLink(name=link["name"], url=link["url"]) for link in links],
    )
    found.published_at.FromDatetime(row["published_at"])
    found.expires_at.FromDatetime(row["expires_at"])
    return found


async def _next_version(conn: Connection, story: UUID) -> int:
    row = await fetch_one(
        conn,
        "UPDATE news_stories SET version = version + 1 WHERE id = %(id)s RETURNING version",
        id=story,
    )
    assert row is not None  # noqa: S101
    return int(row["version"])


async def _publish(conn: Connection, story: UUID, version: int, event: NewsEvent) -> None:
    await announce(conn, "news.events", event, aggregate_id=str(story), aggregate_version=version)
