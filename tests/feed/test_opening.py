"""Opening feeds on a real Postgres and Redis."""

import asyncio
import base64
import itertools
import string
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from feed_service import api
from feed_service.asking import Asking
from feed_service.pages import Pages
from frikkinwave.common.v1.types_pb2 import PublicLocation
from frikkinwave.events.v1.news_pb2 import NewsEvent, NewsStoryPublished, NewsStoryRemoved
from frikkinwave.events.v1.opportunity_pb2 import (
    OpportunityEvent,
    OpportunityPosted,
    OpportunitySnapshot,
    OpportunityType,
)
from frikkinwave.events.v1.profile_pb2 import (
    MemberJoined,
    PerformanceVideoAdded,
    ProfileCreated,
    ProfileEvent,
    ProfileSnapshot,
)
from frikkinwave.events.v1.social_pb2 import PostDeleted, SocialEvent
from frikkinwave.social.v1.social_service_pb2 import Post, PostImage
from frikkinwave_service.cache import Cache
from frikkinwave_service.database import Database
from frikkinwave_service.http import HttpServer
from frikkinwave_service.rpc import channel
from testcontainers.core.container import DockerContainer
from testcontainers.core.wait_strategies import LogMessageWaitStrategy

from tests import conftest
from tests.api import Contract
from tests.fake_profile import Answer, blocked
from tests.feed.conftest import NOW, Concert, World, answering, new_id, post, stamped
from tests.service.conftest import Door, ask, free_port
from tests.service.test_tokens import Auth, token, verifier

pytestmark = pytest.mark.anyio
CONTRACT = Contract("feed.yaml")
COUNTRIES = map("".join, itertools.product("QXZ", string.ascii_uppercase))


@pytest.fixture(scope="session")
def redis() -> Iterator[tuple[str, int]]:
    container = DockerContainer(conftest.image("redis-cache")).with_exposed_ports(6379)
    with container.waiting_for(LogMessageWaitStrategy("Ready to accept connections")):
        yield container.get_container_host_ip(), int(container.get_exposed_port(6379))


class Feeds:
    """A world whose feeds can be opened."""

    def __init__(self, world: World, port: int, cache: Door) -> None:
        self.world = world
        self.port = port
        self.cache = cache
        self.country = next(COUNTRIES)

    def person(self, kind: str = "musician", city: str = "Noida") -> str:
        # In a country of its own, so that tests do not see each other's items.
        return self.world.person(kind, city, self.country)

    async def ask(self, reader: str, query: str = "", user: str | None = None) -> Answer:
        user = user or self.world.profile.owners[reader]
        headers = {"Cookie": f"access_token={token(sub=user)}", "X-Acting-Profile-Id": reader}
        reply = await ask(self.port, f"/v1/feed{query}", headers=headers)
        CONTRACT.check("GET", "/v1/feed", reply.status, reply.text)
        return Answer(reply.status, reply.text)

    async def open(self, reader: str, query: str = "") -> dict[str, Any]:
        answer = await self.ask(reader, query)
        assert answer.status == 200, answer.body
        body: dict[str, Any] = answer.body
        return body

    async def scroll(self, reader: str, limit: int = 7) -> list[str]:
        """Every item's ID, page after page."""
        seen: list[str] = []
        cursor = ""
        while True:
            page = await self.open(reader, f"?limit={limit}{cursor}")
            seen += [item["id"] for item in page["items"]]
            if page["next_cursor"] is None:
                return seen
            cursor = f"&cursor={page['next_cursor']}"

    async def post(self, author: str, *, at: datetime | None = None) -> str:
        event = post(author, at=at)
        found = event.post_published.post_id
        shown = Post(id=found, author_profile_id=author, caption="Hello")
        shown.images.append(PostImage(id=new_id(), key="posts/a", widths=[320], width=3, height=2))
        shown.created_at.FromDatetime(at or NOW)
        shown.published_at.FromDatetime(at or NOW)
        self.world.social.posts[found] = shown
        await self.world.hear(event)
        return found


@pytest.fixture
async def feeds(
    world: World, db: conftest.Database, redis: tuple[str, int]
) -> AsyncIterator[Feeds]:
    port, stop = free_port(), asyncio.Event()
    async with (
        Door(*redis).standing() as door,
        Cache(f"redis://127.0.0.1:{door.port}/0", patience=1, rest=0) as cache,
        Database(db.dsn, connections=10) as database,
        answering(world.profile, world.social) as address,
        channel(address) as line,
    ):
        # Longer than in production, because all tests share one busy machine.
        asking = Asking(line, line, cache, deadline=3)
        pages = Pages(database, cache, asking, country_boost=timedelta(hours=12))
        server = HttpServer(
            api.create(verifier(Auth()), asking, pages), port=port, host="127.0.0.1"
        )
        running = asyncio.create_task(server.run(stop))
        await server.started.wait()
        yield Feeds(world, port, door)
        stop.set()
        await running


def subjects(page: dict[str, Any]) -> list[str]:
    """The IDs of the things that are shown."""
    names = {"post": "id", "concert": "concert_id", "concert_reminder": "concert_id"}
    return [str(item[item["type"]][names.get(item["type"], "id")]) for item in page["items"]]


async def test_every_kind_of_item(feeds: Feeds) -> None:
    world = feeds.world
    band, musician, venue, reader = (
        feeds.person("band"),
        feeds.person(),
        feeds.person("venue"),
        feeds.person(),
    )
    for person in (band, venue):
        await world.follow(reader, person)
    location = PublicLocation(city="Noida", country=feeds.country)
    opportunity = OpportunitySnapshot(
        id=new_id(),
        type=OpportunityType.OPPORTUNITY_TYPE_AUDITION,
        author_profile_id=band,
        title="Drummer",
    )
    opportunity.closes_at.FromDatetime(NOW + timedelta(days=5))
    news = NewsStoryPublished()
    news.story.id, news.story.headline, news.story.country = new_id(), "Rude tours", feeds.country
    news.story.sources.add(name="Wave", url="https://example.com/1")
    news.story.published_at.FromDatetime(NOW)
    news.story.expires_at.FromDatetime(NOW + timedelta(days=3))
    await world.hear(
        stamped(
            ProfileEvent(
                profile_created=ProfileCreated(
                    profile=ProfileSnapshot(id=band, location=location), share_to_feed=True
                )
            )
        ),
        stamped(
            ProfileEvent(
                member_joined=MemberJoined(band_id=band, musician_id=musician, share_to_feed=True)
            )
        ),
        stamped(
            ProfileEvent(
                performance_video_added=PerformanceVideoAdded(
                    video_id=new_id(),
                    profile_id=band,
                    youtube_video_id="dQw4w9WgXcQ",
                    title="Live",
                    share_to_feed=True,
                )
            )
        ),
        Concert(venue, band).created(),
        stamped(
            OpportunityEvent(
                opportunity_posted=OpportunityPosted(opportunity=opportunity, share_to_feed=True)
            )
        ),
        stamped(NewsEvent(news_story_published=news)),
    )
    reminded = Concert(venue, band)
    await world.hear(reminded.created(), reminded.reminder())
    wanted = await feeds.post(band)
    page = await feeds.open(reader)  # held to the contract, which describes every part
    found = {item["type"]: item for item in page["items"]}
    assert set(found) >= {
        *("profile_created", "member_joined", "video", "concert", "concert_reminder"),
        *("audition", "post"),
    }
    assert len([item for item in page["items"] if item["type"] == "news"]) == 1
    assert found["post"]["post"]["id"] == wanted
    assert found["post"]["engagement"]["like_count"] == 3
    assert found["post"]["actor"]["id"] == band
    assert found["concert"]["concert"]["performers"][0]["id"] == band
    assert found["member_joined"]["member_joined"]["musician"]["id"] == musician
    assert found["video"]["engagement"] is None
    assert page["partial"] is False
    # Everyone sees news, so it must not stay for the other tests.
    removed = NewsEvent(news_story_removed=NewsStoryRemoved(story_id=news.story.id))
    await world.hear(stamped(removed, version=2))


async def test_who_may_open_a_feed(feeds: Feeds) -> None:
    reader, stranger = feeds.person(), feeds.person()
    refused = await feeds.ask(reader, user=feeds.world.profile.owners[stranger])
    assert refused.status == 403
    assert (
        await ask(feeds.port, "/v1/feed", headers={"X-Acting-Profile-Id": reader})
    ).status == 401
    assert (await feeds.ask(reader)).status == 200
    assert feeds.world.profile.stale_allowed, "or Mumbai would wait for the US"
    # The answer is kept for a minute, but only for this person.
    feeds.world.profile.is_down = True
    assert (await feeds.ask(reader)).status == 200
    assert (await feeds.ask(reader, user=str(uuid.uuid4()))).status == 503


async def test_copied_and_popular_authors_in_one_feed(feeds: Feeds) -> None:
    world, reader = feeds.world, feeds.person()
    small, popular, both = [feeds.person("band") for _ in range(3)]
    world.social.follow(popular, *(new_id() for _ in range(50)))
    for band in (small, popular, both):
        await world.follow(reader, band)
    # In both ways at once: one band copies it, the other one does not.
    concert = Concert(feeds.person("venue"), small, popular)
    await world.hear(concert.created())
    first, second = await feeds.post(small), await feeds.post(popular)
    page = await feeds.open(reader)
    assert sorted(subjects(page)) == sorted([concert.id, first, second])
    assert {item["reason"] for item in page["items"]} == {"following"}


async def test_your_own_activity(feeds: Feeds) -> None:
    band, musician = feeds.person("band"), feeds.person()
    joined = MemberJoined(band_id=band, musician_id=musician, share_to_feed=True)
    await feeds.world.hear(stamped(ProfileEvent(member_joined=joined)))
    for reader in (musician, band):
        (item,) = (await feeds.open(reader))["items"]
        assert (item["type"], item["reason"]) == ("member_joined", "following")


async def test_nearby(feeds: Feeds) -> None:
    reader = feeds.person(city="noida ")
    in_town, elsewhere = feeds.person("band"), feeds.person("band", "Pune")
    old = [await feeds.post(in_town, at=NOW - timedelta(hours=n)) for n in range(1, 3)]
    far = await feeds.post(elsewhere)
    page = await feeds.open(reader)
    assert subjects(page) == [far, *old], "too little in town, so the country helps"
    assert {item["reason"] for item in page["items"]} == {"nearby"}
    more = [await feeds.post(in_town, at=NOW - timedelta(hours=n)) for n in range(3, 23)]
    assert subjects(await feeds.open(reader, "?limit=50")) == [*old, *more]


async def test_who_does_not_appear(feeds: Feeds) -> None:
    world, reader = feeds.world, feeds.person()
    blocker, blocked_one, hidden, gone, kept = [feeds.person("band") for _ in range(5)]
    for band in (hidden, gone, kept):
        await world.follow(reader, band)
    posts = {band: await feeds.post(band) for band in (blocker, blocked_one, hidden, gone, kept)}
    await world.hear(stamped(blocked(blocker, reader)), stamped(blocked(reader, blocked_one)))
    world.profile.hidden.add(hidden)
    # Deleted a moment ago, and Feed has not heard of it yet.
    del world.social.posts[posts[gone]]
    page = await feeds.open(reader)
    assert subjects(page) == [posts[kept]]
    assert page["partial"] is False


async def test_an_unfollow_counts_at_once(feeds: Feeds) -> None:
    """Even if a copy is written afterwards."""
    world, reader = feeds.world, feeds.person(city="Agra")
    band = feeds.world.person("band", "Oslo", "NO")
    await world.follow(reader, band)
    await feeds.post(band)
    assert len((await feeds.open(reader))["items"]) == 1
    world.social.followers[band].discard(reader)
    assert (await feeds.open(reader))["items"] == []


# --- Scrolling ---


async def test_scrolling_neither_repeats_nor_skips(feeds: Feeds) -> None:
    world, reader, band = feeds.world, feeds.person(), feeds.person("band")
    await world.follow(reader, band)
    posts = [await feeds.post(band, at=NOW - timedelta(minutes=n)) for n in range(23)]
    first = await feeds.open(reader, "?limit=10")
    await feeds.post(band)  # something new, while they read
    removed = posts[12]
    await world.hear(stamped(SocialEvent(post_deleted=PostDeleted(post_id=removed))))
    second = await feeds.open(reader, f"?limit=10&cursor={first['next_cursor']}")
    third = await feeds.open(reader, f"?limit=10&cursor={second['next_cursor']}")
    assert third["next_cursor"] is None
    seen = [*subjects(first), *subjects(second), *subjects(third)]
    assert seen == [one for one in posts if one != removed]
    assert len(second["items"]) == 10, "a removed item does not leave a short page"


async def test_scrolling_without_redis_gives_the_same(feeds: Feeds) -> None:
    world, reader, band = feeds.world, feeds.person(), feeds.person("band")
    await world.follow(reader, band)
    for n in range(20):
        await feeds.post(band, at=NOW - timedelta(minutes=n))
    with_redis = await feeds.scroll(reader)
    feeds.cache.shut()
    first = await feeds.open(reader, "?limit=10")
    await feeds.post(band)
    second = await feeds.open(reader, f"?limit=10&cursor={first['next_cursor']}")
    assert [item["id"] for item in (*first["items"], *second["items"])] == with_redis
    assert len(set(with_redis)) == 20


@pytest.mark.parametrize(
    "cursor",
    ["x", "2027|0", f"{NOW.isoformat()}|-1", f"{(NOW + timedelta(days=9)).isoformat()}|0"],
)
async def test_bad_cursors(feeds: Feeds, cursor: str) -> None:
    text = base64.urlsafe_b64encode(cursor.encode()).decode() if "|" in cursor else cursor
    assert (await feeds.ask(feeds.person(), f"?cursor={text}")).status == 400


async def test_an_empty_feed(feeds: Feeds) -> None:
    page = await feeds.open(feeds.person())
    assert page == {"items": [], "next_cursor": None, "partial": False}


# --- Outages ---


async def test_social_is_down(feeds: Feeds) -> None:
    world, reader, band = feeds.world, feeds.person(), feeds.person("band")
    world.social.follow(band, *(new_id() for _ in range(50)))
    await world.follow(reader, band)
    old = await feeds.post(band)
    concert = Concert(feeds.person("venue"), band)
    await world.hear(concert.created())
    assert len((await feeds.open(reader))["items"]) == 2
    world.social.is_down = True
    page = await feeds.open(reader)
    assert sorted(subjects(page)) == sorted([old, concert.id]), "from the copies in Redis"
    assert page["partial"] is True
    assert all(item["engagement"] is None for item in page["items"])
    # Without Redis too, what needs Social is missing, and the rest still opens.
    feeds.cache.shut()
    page = await feeds.open(reader)
    assert subjects(page) == [concert.id]
    assert page["partial"] is True


async def test_profile_is_down(feeds: Feeds) -> None:
    world, reader, band = feeds.world, feeds.person(), feeds.person("band")
    await world.follow(reader, band)
    wanted = await feeds.post(band)
    await feeds.open(reader)
    world.profile.is_down = True
    page = await feeds.open(reader)
    assert (subjects(page), page["partial"]) == ([wanted], False), "from the copies in Redis"
    # Nobody has seen this author yet, so there is no copy.
    unknown = feeds.world.person("band", "Oslo", "NO")
    world.profile.is_down = False
    await world.follow(reader, unknown)
    await feeds.post(unknown)
    world.profile.is_down = True
    page = await feeds.open(reader)
    assert (subjects(page), page["partial"]) == ([wanted], True)


async def test_times_are_in_utc(feeds: Feeds) -> None:
    reader = feeds.person()
    await feeds.post(reader, at=NOW)
    (item,) = (await feeds.open(reader))["items"]
    assert datetime.fromisoformat(item["occurred_at"]) == NOW
    assert datetime.fromisoformat(item["post"]["published_at"]).tzinfo == UTC
