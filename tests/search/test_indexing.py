"""What gets into the index, what leaves it, and what may never replace what."""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
import yaml
from frikkinwave.common.v1.types_pb2 import PublicLocation
from frikkinwave.events.v1.concert_pb2 import ConcertCancelled, ConcertEvent
from frikkinwave.events.v1.news_pb2 import (
    NewsEvent,
    NewsSourceLink,
    NewsStoryPublished,
    NewsStoryRemoved,
    NewsStorySnapshot,
    NewsStoryUpdated,
)
from frikkinwave.events.v1.opportunity_pb2 import (
    OpportunityClosed,
    OpportunityEvent,
    OpportunityPosted,
    OpportunitySnapshot,
    OpportunityType,
)
from frikkinwave.jobs.v1.search_reindex_pb2 import SearchReindexJob
from frikkinwave_service.consumer import JobConsumer
from frikkinwave_service.errors import Unavailable
from frikkinwave_service.kafka import Publisher, Record
from frikkinwave_service.models import DIMENSIONS
from qdrant_client import AsyncQdrantClient, models
from search_service.documents import Place
from search_service.index import ALIAS, FORGET_AFTER, INDEXED, Index, these
from search_service.meaning import Meaning
from search_service.searching import Asked, filters, find
from search_service.understanding import Understood

from tests.conftest import CONTRACTS
from tests.fake_profile import status_changed
from tests.search.conftest import (
    World,
    a_post,
    concert,
    copy_of,
    created,
    deleted,
    published,
    stamped,
    updated,
)
from tests.service.conftest import Kafka, until

pytestmark = pytest.mark.anyio


async def test_the_index_is_the_one_in_the_contract(world: World) -> None:
    wanted = yaml.safe_load((CONTRACTS / "qdrant/search.yaml").read_text())
    async with AsyncQdrantClientFor(world) as client:
        found = await client.get_collection(world.index.collection)
    dense = found.config.params.vectors["dense"]  # type: ignore[index]
    assert (dense.size, dense.distance) == (
        wanted["vectors"]["dense"]["size"],
        wanted["vectors"]["dense"]["distance"],
    )
    assert dense.size == DIMENSIONS
    assert dense.on_disk is wanted["vectors"]["dense"]["on_disk"]
    assert found.config.quantization_config.scalar.type == "int8"  # type: ignore[union-attr]
    sparse = found.config.params.sparse_vectors
    assert sparse
    assert sparse["keywords"].modifier == wanted["sparse_vectors"]["keywords"]["modifier"]
    indexed = {name for name, rule in wanted["payload"].items() if rule["index"]}
    assert set(INDEXED) == indexed == set(found.payload_schema)
    # Nothing is stored that the contract does not name.
    who = await world.joins()
    await world.learn()
    assert set(await world.payload(who.id)) <= set(wanted["payload"])


class AsyncQdrantClientFor:
    def __init__(self, world: World) -> None:
        self._client = AsyncQdrantClient(url=f"http://127.0.0.1:{world.qdrant.port}")

    async def __aenter__(self) -> AsyncQdrantClient:
        return self._client

    async def __aexit__(self, *_: object) -> None:
        await self._client.close()


async def test_preparing_twice_and_at_once_is_harmless(world: World) -> None:
    address = f"http://127.0.0.1:{world.qdrant.port}"
    async with Index(address, f"search_{uuid.uuid4().hex}") as new:
        await asyncio.gather(*(new.prepare(shards=1, copies=1) for _ in range(3)))
        await new.prepare(shards=1, copies=1)
        await new.switch()
        async with AsyncQdrantClientFor(world) as client:
            aliases = (await client.get_aliases()).aliases
        assert {a.alias_name: a.collection_name for a in aliases}[ALIAS] == new.collection


async def test_a_new_band_is_found_by_words_at_once_and_then_by_meaning(world: World) -> None:
    reader = world.person()
    band = await world.joins("band", "Monsoon Riot", bio="Loud songs about rain")
    assert await reader.find("monsoon") == [band.id]
    assert (await world.payload(band.id))["waiting"] is True
    await world.learn()
    assert (await world.payload(band.id))["waiting"] is False
    # "monsoonal" is no word of theirs, only similar to one.
    assert await reader.find("monsoonal") == [band.id]


async def test_an_old_copy_never_replaces_a_newer_one(world: World) -> None:
    who = world.person()
    await world.hear(updated(world.snapshot(who, "New name"), 5))
    old = world.snapshot(who, "Old name")
    await world.hear(copy_of(old, 4), copy_of(old, 5), created(old, version=1))
    payload = await world.payload(who.id)
    assert (payload["card"]["title"], payload["version"]) == ("New name", 5)


async def test_an_old_copy_loses_even_if_it_was_read_first(world: World) -> None:
    """Between reading the index and writing to it, a newer one can arrive."""
    who = world.person()
    load = world.index.load

    async def load_then_wait(ids: list[uuid.UUID]) -> object:
        before = await load(ids)
        world.index.load = load  # type: ignore[method-assign]
        await world.hear(updated(world.snapshot(who, "New name"), 5))
        return before

    world.index.load = load_then_wait  # type: ignore[method-assign,assignment]
    await world.hear(copy_of(world.snapshot(who, "Old name"), 4))
    assert (await world.payload(who.id))["card"]["title"] == "New name"


async def test_a_deleted_thing_stays_away(world: World) -> None:
    reader, who = world.person(), await world.joins(name="Gone Soon")
    post = await world.posts(who, "gone tomorrow")
    show = concert(who, "Gone Festival")
    await world.hear(show, status_changed(who.id, "deleted", 9))
    assert await reader.find("gone") == []
    # A rebuild that read the row before it was deleted.
    await world.hear(copy_of(world.snapshot(who, "Gone Soon"), 8))
    assert await reader.find("gone") == []
    assert await world.payload(post) == {}


async def test_a_post_can_be_deleted_and_brought_back(world: World) -> None:
    reader, who = world.person(), await world.joins()
    post = await world.posts(who, "cymbals")
    now = datetime.now(UTC)
    await world.hear(deleted(post, who, at=now))
    assert await reader.find("cymbals") == []
    # A copy read just before the deletion.
    copy = SearchReindexJob(post=a_post(post, who, "cymbals"))
    await world.hear(stamped(copy, at=now - timedelta(seconds=5)))
    assert await reader.find("cymbals") == []
    # A moderator undoes it. The clock of that pod is behind.
    await world.hear(published(post, who, "cymbals", at=now - timedelta(seconds=1)))
    assert await reader.find("cymbals") == [post]


async def test_a_hidden_profile_takes_everything_along_and_brings_it_back(world: World) -> None:
    reader, venue = world.person(), await world.joins("venue", "Blue Frog")
    show = concert(venue, "Blue Night")
    await world.hear(show)
    both = {venue.id, show.concert_created.concert.id}
    assert set(await reader.find("blue")) == both
    await world.hear(status_changed(venue.id, "hidden", 2))
    assert (await world.payload(venue.id))["hidden"] is True
    # Not even among the hundred that are looked at, where they would take up room.
    now = datetime.now(UTC)
    wanted = filters(Asked(), Understood(), now)
    assert await find(world.index, "blue", wanted, None, Place(), now) == []
    assert await reader.find("blue") == []
    await world.hear(status_changed(venue.id, "active", 3))
    assert set(await reader.find("blue")) == both


async def test_a_profile_that_moves_takes_its_things_along(world: World) -> None:
    who = world.person()
    await world.hear(created(world.snapshot(who, city="Noida")))
    post = await world.posts(who, "hello")
    assert (await world.payload(post))["city_key"] == "noida"
    await world.hear(updated(world.snapshot(who, city="  New   Delhi "), 2))
    moved = await world.payload(post)
    assert (moved["city"], moved["city_key"]) == ("New Delhi", "new delhi")


async def test_what_is_over_is_not_found(world: World) -> None:
    reader, venue = world.person(), await world.joins("venue", "Hall")
    band = await world.joins("band", "Band")
    over, later = concert(venue, "Drumfest one", hours=-1), concert(venue, "Drumfest two")
    dropped = concert(venue, "Drumfest three")
    cancelled = ConcertEvent(
        concert_cancelled=ConcertCancelled(concert=dropped.concert_created.concert)
    )
    await world.hear(over, later, dropped, stamped(cancelled, version=2))
    assert await reader.find("drumfest") == [later.concert_created.concert.id]

    audition = OpportunitySnapshot(
        id=str(uuid.uuid4()),
        type=OpportunityType.OPPORTUNITY_TYPE_AUDITION,
        author_profile_id=band.id,
        title="Keytar wanted",
    )
    audition.closes_at.FromDatetime(datetime.now(UTC) + timedelta(days=1))
    posted = OpportunityEvent(opportunity_posted=OpportunityPosted(opportunity=audition))
    await world.hear(stamped(posted, version=1))
    assert await reader.find("keytar") == [audition.id]
    closed = OpportunityEvent(opportunity_closed=OpportunityClosed(opportunity_id=audition.id))
    await world.hear(stamped(closed, version=2))
    assert await reader.find("keytar") == []


async def test_news_has_no_author(world: World) -> None:
    reader = world.person()
    story = NewsStorySnapshot(
        id=str(uuid.uuid4()),
        headline="Arijit announces a tour",
        country="IN",
        sources=[NewsSourceLink(name="Paper", url="https://example.com/a")],
    )
    story.published_at.FromDatetime(datetime.now(UTC))
    story.expires_at.FromDatetime(datetime.now(UTC) + timedelta(days=1))
    event = NewsEvent(news_story_published=NewsStoryPublished(story=story))
    await world.hear(stamped(event, version=1))
    (item,) = (await reader.search("arijit"))["items"]
    assert (item["kind"], item["author"]) == ("news", None)
    assert item["news_url"] == "https://example.com/a"
    # The same text again: only the other fields are written, and Qdrant drops empty ones.
    story.country = ""
    story.sources.add(name="Other", url="https://example.com/b")
    joined = NewsEvent(news_story_updated=NewsStoryUpdated(story=story))
    await world.hear(stamped(joined, version=2))
    (item,) = (await reader.search("arijit"))["items"]
    assert (item["author"], item["country"], item["snippet"]) == (None, None, "Paper, Other")
    gone = NewsEvent(news_story_removed=NewsStoryRemoved(story_id=story.id))
    await world.hear(stamped(gone, version=3))
    assert await reader.find("arijit") == []


async def test_a_post_or_concert_shows_that_somebody_is_active(world: World) -> None:
    long_ago = datetime.now(UTC) - timedelta(days=90)
    venue, band = world.person("venue"), world.person("band")
    for who in (venue, band):
        await world.hear(created(world.snapshot(who), at=long_ago))
    await world.hear(concert(venue, "Tonight", band))
    for who in (venue, band):
        active_at = datetime.fromisoformat((await world.payload(who.id))["active_at"])
        assert datetime.now(UTC) - active_at < timedelta(minutes=1)


# --- Meaning ---


async def test_only_a_changed_text_is_paid_for_again(world: World) -> None:
    who = world.person()
    await world.hear(created(world.snapshot(who, bio="one")))
    await world.learn()
    # The same again, a picture, a rebuild.
    await world.hear(updated(world.snapshot(who, bio="one"), 2))
    await world.hear(copy_of(world.snapshot(who, bio="one"), 3))
    await world.learn()
    assert len(world.model.embedded) == 1
    await world.hear(updated(world.snapshot(who, bio="two"), 4))
    await world.learn()
    assert len(world.model.embedded) == 2


async def test_two_pods_do_not_pay_twice(world: World) -> None:
    who = await world.joins()
    for number in range(150):
        await world.posts(who, f"post number {number}")
    pods = [Meaning(world.index, world.model) for _ in range(3)]
    while any(await asyncio.gather(*(pod.work() for pod in pods))):
        pass
    assert len(world.model.embedded) == len(set(world.model.embedded)) == 151


async def test_a_text_that_changes_meanwhile_gets_its_own_meaning(world: World) -> None:
    who = world.person()
    await world.hear(created(world.snapshot(who, bio="the old text")))
    world.model.go.clear()
    learning = asyncio.create_task(world.meaning.work())
    await until(lambda: len(world.model.embedded) == 1)
    await world.hear(updated(world.snapshot(who, bio="the new text"), 2))
    world.model.go.set()
    await learning
    # The answer for the old text was thrown away.
    assert (await world.payload(who.id))["waiting"] is True
    await world.learn()
    assert "the new text" in world.model.embedded[-1]
    assert (await world.payload(who.id))["waiting"] is False


async def test_while_the_model_is_down_things_are_found_by_words(world: World) -> None:
    reader, who = world.person(), await world.joins(name="Zebra Crossing")
    world.model.is_down = True
    with pytest.raises(Unavailable):
        await world.meaning.work()
    answer = await reader.search("zebra")
    assert ([i["id"] for i in answer["items"]], answer["mode"]) == ([who.id], "keyword")
    world.model.is_down = False
    await world.learn()  # and it does not wait for the minute to pass
    assert (await world.payload(who.id))["waiting"] is False


async def test_what_a_crashed_pod_took_is_taken_over(world: World) -> None:
    who = await world.joins()
    world.model.go.clear()
    crashing = asyncio.create_task(world.meaning.work())
    await until(lambda: len(world.model.embedded) == 1)
    crashing.cancel()
    await asyncio.wait([crashing])
    world.model.go.set()
    assert await world.meaning.work() == 0  # somebody has it
    payload = await world.payload(who.id)
    late = (datetime.fromisoformat(payload["taken_at"]) - timedelta(minutes=2)).isoformat()

    await world.index.change({"taken_at": late}, models.Filter())
    assert await world.meaning.work() == 1
    assert (await world.payload(who.id))["waiting"] is False


# --- The whole way ---


async def test_cleaning_forgets_only_what_is_long_gone(world: World) -> None:

    who = await world.joins()
    new, old = await world.posts(who, "new"), await world.posts(who, "old")
    await world.hear(deleted(new, who), deleted(old, who))
    long_ago = (datetime.now(UTC) - FORGET_AFTER - timedelta(hours=1)).isoformat()
    await world.index.change({"gone_at": long_ago}, models.Filter(must=[these([uuid.UUID(old)])]))
    await world.index.clean()
    assert await world.payload(old) == {}
    assert "gone_at" in await world.payload(new)
    assert "kind" in await world.payload(who.id)


async def test_nothing_is_lost_while_qdrant_or_profile_is_down(world: World, kafka: Kafka) -> None:
    jobs = kafka.topic()
    who = world.person()
    world.profile.places[who.id] = PublicLocation(city="Pune", country="IN")
    posts = [str(uuid.uuid4()) for _ in range(20)]
    await Publisher(kafka.bootstrap).publish(
        [
            Record(
                jobs,
                post.encode(),
                stamped(SearchReindexJob(post=a_post(post, who, "tuba"))).SerializeToString(),
            )
            for post in posts
        ]
    )
    stop = asyncio.Event()
    consumer = JobConsumer(
        f"index-{jobs}", {jobs: SearchReindexJob}, world.indexer.handle, bootstrap=kafka.bootstrap
    )
    world.qdrant.shut()
    world.profile.is_down = True
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(consumer.run(stop))
        await asyncio.sleep(1)
        world.qdrant.open()
        await asyncio.sleep(1)
        world.profile.is_down = False
        await until(lambda: kafka.unread(jobs, f"index-{jobs}") == 0)
        stop.set()
    found = await world.index.load([uuid.UUID(post) for post in posts])
    assert {payload["city_key"] for payload in found.values()} == {"pune"}
    assert len(found) == 20
