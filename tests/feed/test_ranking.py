import random
import uuid
from datetime import timedelta

from feed_service.ranking import MOST, Candidate, Reader, rank

from tests.feed.conftest import NOW

BOOST = timedelta(hours=12)
ROCK, JAZZ = uuid.uuid4(), uuid.uuid4()
READER = Reader("noida", "IN", frozenset({ROCK}))


def item(hours_ago: float, country: str | None = "US", *genres: uuid.UUID) -> Candidate:
    at = NOW - timedelta(hours=hours_ago)
    return Candidate(uuid.uuid4(), at, country, frozenset(genres))


def test_newest_first_with_a_head_start_for_the_same_country() -> None:
    new, close, old, far = item(1), item(12, "IN"), item(14, "IN"), item(3)
    order = rank([old, far, close, new], [], [], READER, BOOST)
    assert [found for found, _ in order] == [close.id, new.id, old.id, far.id]
    # Someone without a country gets plain newest first.
    order = rank([old, far, close, new], [], [], Reader(), BOOST)
    assert [found for found, _ in order] == [new.id, far.id, close.id, old.id]


def test_news_of_a_liked_genre_comes_first() -> None:
    liked, other = item(10, None, ROCK), item(1, None, JAZZ)
    order = rank([], [item(n) for n in range(20, 30)], [other, liked], READER, BOOST)
    assert [found for found, reason in order if reason == "news"] == [liked.id, other.id]


def test_news_and_nearby_never_push_out_what_is_followed() -> None:
    followed = [item(100 + n) for n in range(40)]
    nearby = [item(n / 100, "IN") for n in range(100)]
    news = [item(n / 100, "IN") for n in range(100)]
    reasons = [reason for _, reason in rank(followed, nearby, news, READER, BOOST)]
    until_followed_ends = reasons[: len(reasons) - reasons[::-1].index("following")]
    for start in range(len(until_followed_ends) - 2):
        assert until_followed_ends[start : start + 3].count("nearby") <= 1
    for start in range(len(reasons) - 7):
        assert reasons[start : start + 8].count("news") <= 1
    assert reasons.count("following") == 40
    assert reasons.count("nearby") == 100, "they fill the rest"


def test_an_item_appears_once_and_as_followed() -> None:
    both = item(1, "IN")
    assert rank([both, both], [both], [], READER, BOOST) == [(both.id, "following")]


def test_the_order_does_not_depend_on_how_items_were_found() -> None:
    chooser = random.Random(3)
    lists = [[item(chooser.randint(0, 5), "IN") for _ in range(300)] for _ in range(3)]
    first = rank(lists[0], lists[1], lists[2], READER, BOOST)
    for found in lists:
        chooser.shuffle(found)
    assert rank(lists[0], lists[1], lists[2], READER, BOOST) == first
    assert len(first) == MOST


def test_an_empty_feed() -> None:
    assert rank([], [], [], READER, BOOST) == []
