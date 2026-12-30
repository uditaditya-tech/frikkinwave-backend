import asyncio
import random
from datetime import timedelta
from typing import Any

import pytest
from feed_service.filling import Filler
from frikkinwave.common.v1.types_pb2 import PublicLocation
from frikkinwave.events.v1.news_pb2 import (
    NewsEvent,
    NewsStoryPublished,
    NewsStoryRemoved,
    NewsStoryUpdated,
)
from frikkinwave.events.v1.opportunity_pb2 import (
    OpportunityClosed,
    OpportunityEvent,
    OpportunityPosted,
    OpportunitySnapshot,
    OpportunityType,
    OpportunityUpdated,
)
from frikkinwave.events.v1.profile_pb2 import (
    MemberJoined,
    MemberLeft,
    PerformanceVideoAdded,
    PerformanceVideoRemoved,
    ProfileCreated,
    ProfileEvent,
    ProfileSnapshot,
    ProfileUnblocked,
    ProfileUpdated,
)
from frikkinwave.events.v1.social_pb2 import PostDeleted, SocialEvent
from frikkinwave_service.errors import Unavailable

from tests.fake_profile import blocked, status_changed
from tests.feed.conftest import NOW, Concert, World, new_id, post, stamped

pytestmark = pytest.mark.anyio
DELETED = "deleted"


def created(profile: str, *, city: str = "Noida", shared: bool = True) -> ProfileEvent:
    snapshot = ProfileSnapshot(id=profile, location=PublicLocation(city=city, country="IN"))
    fact = ProfileCreated(profile=snapshot, share_to_feed=shared)
    return stamped(ProfileEvent(profile_created=fact))


def joined(band: str, musician: str, *, shared: bool = True) -> ProfileEvent:
    fact = MemberJoined(band_id=band, musician_id=musician, share_to_feed=shared)
    return stamped(ProfileEvent(member_joined=fact))


async def test_a_post_reaches_followers_and_nobody_else(world: World) -> None:
    band, fan, other = world.person(), world.person(), world.person()
    await world.follow(fan, band)
    event = post(band)
    await world.hear(event)
    wanted = event.post_published.post_id
    assert (world.feed(fan), world.feed(other)) == ([wanted], [])
    # Its text stays in Social, so a deleted post is never shown from a copy.
    assert world.items(wanted) == [("post", {}, 0)]
    await world.hear(stamped(SocialEvent(post_deleted=PostDeleted(post_id=wanted))))
    assert world.feed(fan) == []


async def test_a_repeated_event_adds_nothing(world: World) -> None:
    band = world.person()
    event = post(band)
    await world.hear(event, event)
    assert len(world.items(event.post_published.post_id)) == 1


async def test_only_what_is_shared(world: World) -> None:
    band, musician, video = world.person(), world.person("musician"), new_id()
    quiet = PerformanceVideoAdded(video_id=video, profile_id=band, title="Live")
    concert = Concert(world.person("venue"), band)
    opportunity = OpportunitySnapshot(id=new_id(), type=OpportunityType.OPPORTUNITY_TYPE_JAM)
    opportunity.author_profile_id = musician
    await world.hear(
        created(band, shared=False),
        joined(band, musician, shared=False),
        stamped(ProfileEvent(performance_video_added=quiet)),
        concert.created(shared=False),
        concert.updated(),
        concert.reminder(),
        stamped(OpportunityEvent(opportunity_posted=OpportunityPosted(opportunity=opportunity))),
    )
    for subject in (band, musician, video, concert.id, opportunity.id):
        assert world.items(subject) == []


async def test_joining_a_band(world: World) -> None:
    band, musician = world.person(), world.person("musician")
    band_fan, both, friend = [world.person("musician") for _ in range(3)]
    for person, found in ((band_fan, band), (both, band), (both, musician), (friend, musician)):
        await world.follow(person, found)
    await world.hear(joined(band, musician))
    for person in (band_fan, both, friend):
        assert world.feed(person) == [musician]
    left = MemberLeft(band_id=band, musician_id=musician)
    await world.hear(stamped(ProfileEvent(member_left=left)))
    assert world.feed(both) == []


async def test_videos(world: World) -> None:
    band, fan, video = world.person(), world.person(), new_id()
    await world.follow(fan, band)
    fact = PerformanceVideoAdded(
        video_id=video,
        profile_id=band,
        youtube_video_id="dQw4w9WgXcQ",
        title="Live",
        share_to_feed=True,
    )
    await world.hear(stamped(ProfileEvent(performance_video_added=fact)))
    ((kind, payload, _),) = world.items(video)
    assert (kind, payload) == ("video", {"youtube_video_id": "dQw4w9WgXcQ", "title": "Live"})
    gone = PerformanceVideoRemoved(video_id=video, profile_id=band)
    await world.hear(stamped(ProfileEvent(performance_video_removed=gone)))
    assert world.feed(fan) == []


async def test_a_new_jam_pad_is_put_in_its_city(world: World) -> None:
    pad = world.person("jampad")
    await world.hear(created(pad, city="  NEW   Delhi "))
    where = "SELECT city_key, country::text FROM feed_items WHERE actor_profile_id = %s"
    assert world.db.rows(where, pad) == [("new delhi", "IN")]
    snapshot = ProfileSnapshot(id=pad, location=PublicLocation(city="Noida", country="IN"))
    await world.hear(stamped(ProfileEvent(profile_updated=ProfileUpdated(profile=snapshot))))
    assert world.db.rows(where, pad) == [("noida", "IN")]
    await world.hear(post(pad))
    assert set(world.db.rows(where, pad)) == {("noida", "IN")}
    # A hidden profile has no place, which must not stop the others.
    await world.hear(post(new_id()))


# --- Concerts ---


async def test_a_concert_appears_once_however_many_of_its_bands_are_followed(
    world: World,
) -> None:
    venue, bands, fan = world.person("venue"), [world.person() for _ in range(3)], world.person()
    concert = Concert(venue, *bands)
    for followed in (venue, *bands):
        await world.follow(fan, followed)
    await world.follow(fan, concert.id, "concert")
    await world.hear(concert.created())
    assert world.feed(fan) == [concert.id]
    ((kind, payload, _),) = world.items(concert.id)
    assert (kind, payload["status"], payload["performer_band_ids"]) == (
        "concert",
        "scheduled",
        bands,
    )


async def test_changing_a_concert_changes_its_item(world: World) -> None:
    venue, first, second = world.person("venue"), world.person(), world.person()
    fan, old_fan = world.person(), world.person()
    await world.follow(fan, second)
    await world.follow(old_fan, first)
    concert = Concert(venue, first)
    await world.hear(concert.created())
    old = concert.updated()
    concert.bands = [second]
    change = concert.updated()
    await world.hear(change, old)  # the older one must not win
    assert set(world.audiences(concert.id)) == {concert.id, venue, second}
    assert world.feed(fan) == [concert.id]
    ((_, payload, version),) = world.items(concert.id)
    assert (payload["performer_band_ids"], version) == ([second], 3)
    await world.hear(concert.cancelled())
    ((_, payload, _),) = world.items(concert.id)
    assert payload["status"] == "cancelled"
    assert world.feed(fan) == [concert.id], "people should see that it is cancelled"


async def test_a_reminder_takes_the_place_of_the_concert(world: World) -> None:
    band, fan = world.person(), world.person()
    await world.follow(fan, band)
    concert = Concert(world.person("venue"), band)
    await world.hear(concert.created(), concert.reminder())
    assert world.feed(fan) == [concert.id]
    assert [kind for kind, _, _ in world.items(concert.id)] == ["concert_reminder"]
    place = "SELECT DISTINCT city_key FROM feed_items WHERE subject_id = %s"
    assert world.db.rows(place, concert.id) == [("noida",)]
    # Moved to next month: it is no longer about to start.
    await world.hear(concert.moved(NOW + timedelta(days=40)))
    ((kind, payload, _),) = world.items(concert.id)
    assert (kind, payload["starts_at"]) == ("concert", concert.starts_at.isoformat())
    await world.hear(concert.reminder())
    assert world.feed(fan) == [concert.id]


# --- Auditions and news ---


async def test_auditions(world: World) -> None:
    band, fan = world.person(), world.person()
    await world.follow(fan, band)
    snapshot = OpportunitySnapshot(
        id=new_id(),
        type=OpportunityType.OPPORTUNITY_TYPE_AUDITION,
        author_profile_id=band,
        title="Drummer",
    )
    snapshot.closes_at.FromDatetime(NOW + timedelta(days=5))
    posted = OpportunityPosted(opportunity=snapshot, share_to_feed=True)
    await world.hear(stamped(OpportunityEvent(opportunity_posted=posted)))
    snapshot.title = "Drummer or bassist"
    changed = OpportunityEvent(opportunity_updated=OpportunityUpdated(opportunity=snapshot))
    await world.hear(stamped(changed, version=2))
    ((kind, payload, _),) = world.items(snapshot.id)
    assert (kind, payload["title"]) == ("audition", "Drummer or bassist")
    assert world.feed(fan) == [snapshot.id]
    closed = OpportunityClosed(opportunity_id=snapshot.id)
    await world.hear(stamped(OpportunityEvent(opportunity_closed=closed), version=3))
    assert world.feed(fan) == []


async def test_news(world: World) -> None:
    genre, other = new_id(), new_id()
    fact = NewsStoryPublished()
    story = fact.story
    story.id, story.headline, story.country = new_id(), "Rude tours Japan", "JP"
    story.genre_ids.append(genre)
    story.sources.add(name="Wave", url="https://example.com/1")
    story.published_at.FromDatetime(NOW)
    story.expires_at.FromDatetime(NOW + timedelta(days=3))
    await world.hear(stamped(NewsEvent(news_story_published=fact)))
    ((_, payload, _),) = world.items(story.id)
    assert payload["sources"] == [{"name": "Wave", "url": "https://example.com/1"}]
    story.genre_ids[:] = [other]
    story.country = ""
    change = NewsEvent(news_story_updated=NewsStoryUpdated(story=story))
    await world.hear(stamped(change, version=2))
    row = "SELECT genre_ids::text[], country FROM feed_items WHERE subject_id = %s"
    assert world.db.rows(row, story.id) == [([other], None)]
    gone = NewsEvent(news_story_removed=NewsStoryRemoved(story_id=story.id))
    await world.hear(stamped(gone, version=3))
    assert world.items(story.id) == []


# --- Following ---


async def test_a_new_follower_gets_the_newest_items(world: World) -> None:
    band, fan = world.person(), world.person()
    posts = [post(band, at=NOW - timedelta(minutes=n)) for n in range(25)]
    await world.hear(*posts)
    removed = posts[0].post_published.post_id
    await world.hear(stamped(SocialEvent(post_deleted=PostDeleted(post_id=removed))))
    await world.follow(fan, band)
    assert world.feed(fan) == [event.post_published.post_id for event in posts[1:21]]


async def test_unfollowing_keeps_what_another_follow_brings(world: World) -> None:
    first, second, fan = world.person(), world.person(), world.person()
    await world.follow(fan, first)
    await world.follow(fan, second)
    shared, alone = Concert(world.person("venue"), first, second), post(first)
    await world.hear(shared.created(), alone)
    assert len(world.feed(fan)) == 2
    await world.unfollow(fan, first)
    assert world.feed(fan) == [shared.id]
    await world.unfollow(fan, second)
    assert world.feed(fan) == []
    await world.follow(fan, first)
    assert len(world.feed(fan)) == 2


async def test_following_while_a_post_is_being_added(world: World) -> None:
    """Whichever comes first, the post arrives."""
    for _ in range(15):
        band, fan = world.person(), world.person()
        event = post(band)
        await asyncio.gather(world.follow(fan, band), world.hear(event))
        await world.copy()
        assert world.feed(fan) == [event.post_published.post_id]


# --- Large audiences ---


async def test_large_audiences_are_not_copied(world: World) -> None:
    small, large, fan = world.person(), world.person(), world.person()
    world.social.follow(small, *(new_id() for _ in range(9)))
    world.social.follow(large, *(new_id() for _ in range(10)))
    await world.follow(fan, small)  # now 10, which is still within the limit
    await world.follow(fan, large)
    one, two = post(small), post(large)
    await world.hear(one, two)
    assert world.audiences(one.post_published.post_id) == {small: "fanout"}
    assert world.audiences(two.post_published.post_id) == {large: "merge"}
    assert world.feed(fan) == [one.post_published.post_id]


@pytest.mark.parametrize(("limit", "delivery"), [(0, "merge"), (None, "fanout")])
async def test_the_two_extremes(world: World, limit: int | None, delivery: str) -> None:
    world.limit = limit
    popular, unknown = world.person(), world.person()
    world.social.follow(popular, *(new_id() for _ in range(50)))
    for author in (popular, unknown):
        event = post(author)
        await world.hear(event)
        assert world.audiences(event.post_published.post_id) == {author: delivery}


async def test_changing_the_limit_loses_nothing(world: World) -> None:
    """Each item remembers how it was delivered."""
    band = world.person()
    fans = [world.person() for _ in range(5)]
    world.social.follow(band, *fans)
    delivered: dict[str, str] = {}
    for limit in random.Random(1).choices([0, 3, 5, 100, None], k=20):
        world.limit = limit
        event = post(band)
        await world.hear(event)
        delivered |= {
            event.post_published.post_id: world.audiences(event.post_published.post_id)[band]
        }
    copied = {found for found, delivery in delivered.items() if delivery == "fanout"}
    assert 0 < len(copied) < 20
    for fan in fans:
        assert set(world.feed(fan)) == copied


# --- Blocking, hiding, erasing, outages ---


async def test_blocks_are_copied(world: World) -> None:
    one, two = world.person(), world.person()
    rows = "SELECT count(*) FROM viewer_blocks WHERE blocker_profile_id = %s"
    await world.hear(stamped(blocked(one, two)), stamped(blocked(one, two)))
    assert world.db.value(rows, one) == 1
    fact = ProfileUnblocked(blocker_profile_id=one, blocked_profile_id=two)
    await world.hear(stamped(ProfileEvent(profile_unblocked=fact)))
    assert world.db.value(rows, one) == 0


async def test_hiding_changes_nothing_and_erasing_everything(world: World) -> None:
    band, musician, fan = world.person(), world.person("musician"), world.person()
    await world.follow(fan, band)
    await world.follow(musician, band)
    await world.hear(joined(band, musician), post(band), stamped(blocked(musician, new_id())))
    await world.hear(stamped(status_changed(band, "hidden", 2)))
    assert len(world.feed(fan)) == 2
    await world.hear(stamped(status_changed(musician, DELETED, 2)))
    assert len(world.feed(fan)) == 1
    left = """SELECT (SELECT count(*) FROM feed_entries WHERE owner_profile_id = %s)
                     + (SELECT count(*) FROM viewer_blocks WHERE blocker_profile_id = %s)"""
    assert world.db.value(left, musician, musician) == 0
    concert = Concert(band)
    await world.hear(concert.created(), stamped(status_changed(band, DELETED, 3)))
    assert world.feed(fan) == []
    kept = """SELECT count(*) FROM feed_items
              WHERE actor_profile_id = %s AND (status = 'active' OR payload <> '{}')"""
    assert world.db.value(kept, band) == 0


async def test_an_outage_means_wait(world: World) -> None:
    """Never "nobody follows this", which would lose the post for good."""
    band = world.person()
    event = post(band)
    services: tuple[Any, ...] = (world.profile, world.social)
    for service in services:
        service.is_down = True
        with pytest.raises(Unavailable):
            async with world.database.transaction() as conn:
                await Filler(world.others, 10).fill(conn, [event])
        service.is_down = False
        assert world.items(event.post_published.post_id) == []
    await world.hear(event)
    assert len(world.items(event.post_published.post_id)) == 1
