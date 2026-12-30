"""The order of a feed: newest first, and things from the reader's country count as newer.

Two rules keep a busy city or a busy news day from pushing out what somebody follows:
at most one item in eight is news, and at most one in three is nearby, as long as there
is something followed to show.
"""

from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

MOST = 500
OTHERS_PER_NEWS = 7
OTHERS_PER_NEARBY = 2


@dataclass(frozen=True, slots=True)
class Candidate:
    id: UUID
    occurred_at: datetime
    country: str | None
    genre_ids: frozenset[UUID] = frozenset()


@dataclass(frozen=True, slots=True)
class Reader:
    city: str | None = None
    country: str | None = None
    genre_ids: frozenset[UUID] = frozenset()


def rank(
    followed: Iterable[Candidate],
    nearby: Iterable[Candidate],
    news: Iterable[Candidate],
    reader: Reader,
    boost: timedelta,
) -> list[tuple[UUID, str]]:
    """IDs and the reason for each, such as nearby."""

    def score(item: Candidate) -> tuple[datetime, UUID]:
        is_close = item.country is not None and item.country == reader.country
        is_liked = not reader.genre_ids.isdisjoint(item.genre_ids)
        # The ID only decides ties, so that ranking again gives the same order.
        return item.occurred_at + (boost if is_close or is_liked else timedelta()), item.id

    taken: set[UUID] = set()
    waiting: dict[str, deque[Candidate]] = {}
    for reason, items in (("following", followed), ("nearby", nearby), ("news", news)):
        fresh = {item.id: item for item in items if item.id not in taken}
        taken |= set(fresh)
        waiting[reason] = deque(sorted(fresh.values(), key=score, reverse=True))

    ranked: list[tuple[UUID, str]] = []
    since_news, since_nearby = OTHERS_PER_NEWS, OTHERS_PER_NEARBY
    while len(ranked) < MOST:
        allowed = [
            reason
            for reason, items in waiting.items()
            if items
            and not (reason == "news" and since_news < OTHERS_PER_NEWS)
            and not (
                reason == "nearby" and since_nearby < OTHERS_PER_NEARBY and waiting["following"]
            )
        ]
        if not allowed:
            break
        best = max(allowed, key=lambda reason: score(waiting[reason][0]))
        ranked.append((waiting[best].popleft().id, best))
        since_news = 0 if best == "news" else since_news + 1
        since_nearby = 0 if best == "nearby" else since_nearby + 1
    return ranked
