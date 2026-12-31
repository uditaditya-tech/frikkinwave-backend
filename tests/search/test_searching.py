"""Searching over the network, as the browser does it."""

import asyncio
import json
import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from frikkinwave_service.models import BadAnswer, check
from qdrant_client import models
from search_service import api, searching
from search_service.documents import Place
from search_service.understanding import GENRES, INSTRUMENTS, SCHEMA, Understood
from search_service.words import split

from tests.fake_profile import blocked
from tests.search.conftest import CONTRACT, World, a_world, concert, created
from tests.service.conftest import until

pytestmark = pytest.mark.anyio


def test_every_endpoint_is_in_the_contract() -> None:
    app = api.create(None, None, None)  # type: ignore[arg-type]
    assert CONTRACT.missing_or_extra(app) == set()


async def test_words_become_filters(world: World) -> None:
    reader = world.person()
    right = await world.joins(name="Asha", plays=["Drums"], genres=["Metal"], city="Noida")
    await world.joins(name="Ravi", plays=["Drums"], genres=["Metal"], city="Tokyo", country="JP")
    other = await world.joins(name="Metal drummer Noida", plays=["Piano"], genres=["Jazz"])
    await world.learn()
    answer = await reader.search("metal drummer in Noida")
    # The place must fit. The rest only decides who comes first.
    assert [item["id"] for item in answer["items"]] == [right.id, other.id]
    assert answer["mode"] == "hybrid"
    understood = answer["understood"]
    assert [one["name"] for one in understood["instruments"]] == ["Drums"]
    assert [one["name"] for one in understood["genres"]] == ["Metal"]
    assert (understood["kinds"], understood["city"]) == (["musician"], "Noida")


async def test_filters_of_the_browser_win(world: World) -> None:
    reader = world.person()
    here = await world.joins(name="Asha", plays=["Drums"], city="Noida")
    there = await world.joins(name="Ravi", plays=["Drums"], city="Tokyo", country="JP")
    pianist = await world.joins(name="Drummer Boy", plays=["Piano"], city="Noida")
    assert await reader.find("drummer in Noida", city="TOKYO") == [there.id]
    assert await reader.find("drummer", country="IN") == [here.id, pianist.id]
    piano = INSTRUMENTS["piano"].id
    assert await reader.find("drummer", instrument_id=[piano]) == [pianist.id]
    assert await reader.find("drummer", genre_id=[GENRES["jazz"].id]) == []
    assert await reader.find("drummer", kind=["band"]) == []


async def test_a_wrong_guess_hides_nothing(world: World) -> None:
    """Bands list no instruments, but a model may ask for one."""
    reader, now = Place(), datetime.now(UTC)
    band = await world.joins("band", name="Second Line", bio="Brass for weddings")
    trumpeter = await world.joins(name="Ines", bio="Weddings", plays=["Trumpet"])
    understood = Understood(kinds=["band"], instruments=[INSTRUMENTS["trumpet"]])
    wanted = searching.filters(searching.Asked(), understood, now)
    found = await searching.find(world.index, "brass weddings", wanted, None, reader, now)
    assert found == [uuid.UUID(band.id), uuid.UUID(trumpeter.id)]


def test_what_the_text_asks_for_is_only_required_if_somebody_set_it() -> None:
    now, drums = datetime.now(UTC), INSTRUMENTS["drums"]
    guessed = Understood(kinds=["musician"], instruments=[drums], genres=[GENRES["metal"]])
    assert len(searching.filters(searching.Asked(), guessed, now)) == 2
    everything = searching.Asked(["band"], [uuid.UUID(drums.id)], [uuid.UUID(drums.id)])
    assert len(searching.filters(everything, guessed, now)) == 1
    assert len(searching.filters(searching.Asked(), Understood(cities=["Noida"]), now)) == 1


async def test_what_fits_is_looked_for_in_both_ways() -> None:
    """Otherwise a hundred others could be found before it."""

    class Listening:
        asked: tuple[models.QueryRequest, ...] = ()

        async def query(self, *requests: models.QueryRequest) -> list[list[models.ScoredPoint]]:
            self.asked = requests
            return []

    index, now = Listening(), datetime.now(UTC)
    wanted = searching.filters(searching.Asked(), Understood(kinds=["band"]), now)
    await searching.find(index, "x", wanted, [0.1], Place(), now)  # type: ignore[arg-type]
    assert {(one.using, wanted.index(one.filter)) for one in index.asked if one.filter} == {
        ("keywords", 0),
        ("keywords", 1),
        ("dense", 0),
        ("dense", 1),
    }


async def test_a_post_without_instruments_is_still_found(world: World) -> None:
    reader, author = world.person(), await world.joins(name="Asha")
    post = await world.posts(author, "My first gig as a jazz drummer")
    both = await reader.search("jazz drummer", kind=["post", "musician"])
    assert [item["id"] for item in both["items"]] == [post]
    assert both["items"][0]["author"] == {"profile_id": author.id, "display_name": "Rude"}


async def test_several_spellings_of_a_city(world: World) -> None:
    reader, now = Place(), datetime.now(UTC)
    tokyo = await world.joins(name="Kenji", city="東京", country="JP")
    understood = Understood(cities=["Tokyo", "東京"])
    wanted = searching.filters(searching.Asked(), understood, now)
    found = await searching.find(world.index, "Kenji", wanted, None, reader, now)
    assert found == [uuid.UUID(tokyo.id)]


async def test_japanese_words_are_found(world: World) -> None:
    reader = world.person()
    who = await world.joins(name="健二", bio="東京でドラムを叩いています")
    await world.joins(name="花子", bio="大阪でピアノを弾いています")
    for query in ("ドラム", "東京", "叩いて", "健二", "ﾄﾞﾗﾑ"):
        assert (await reader.find(query))[0] == who.id, query


async def test_words_with_accents_and_marks_are_found(world: World) -> None:
    reader = world.person()
    one = await world.joins(name="Beyoncé Motörhead")
    two = await world.joins(name="अरिजीत सिंह", bio="गायक")
    assert await reader.find("beyonce motorhead") == [one.id]
    assert await reader.find("सिंह") == [two.id]


def test_splitting() -> None:
    assert split("R&B, Lo-Fi  \uff32ock!") == "r b lo fi rock"
    assert split("सिंह का गाना") == "सिंह का गाना"
    assert split("東京drum") == "東京 東 京 drum"
    assert split("東京のdrum", searching=True) == "東京 京の drum"
    assert split("歌", searching=True) == "歌"
    assert split("💥 …") == ""


@pytest.mark.parametrize("is_lost", [False, True])
async def test_paging_shows_everything_once(world: World, *, is_lost: bool) -> None:
    reader, author = world.person(), await world.joins()
    posts = {await world.posts(author, f"marimba {number}") for number in range(45)}
    seen: list[str] = []
    cursor: dict[str, Any] = {}
    while True:
        page = await reader.search("marimba", limit=20, **cursor)
        seen += [item["id"] for item in page["items"]]
        if not is_lost:
            # Something new must not move what comes next.
            await world.posts(author, "marimba, new")
        if not page["next_cursor"]:
            break
        cursor = {"cursor": page["next_cursor"]}
        if is_lost:
            assert world.cache._redis is not None
            await world.cache._redis.flushdb()  # worked out again
    assert sorted(seen) == sorted(posts)


async def test_no_more_than_the_best_hundred(world: World) -> None:
    author = await world.joins()
    for number in range(130):
        await world.posts(author, f"marimba {number}")
    page = await world.person().search("marimba", limit=100)
    assert (len(page["items"]), page["next_cursor"]) == (100, None)


async def test_a_page_is_filled_up(world: World) -> None:
    reader, blocker, author = world.person(), await world.joins(), await world.joins()
    world.profile.blocked.add(frozenset({reader.id, blocker.id}))
    for number in range(30):
        await world.posts(blocker if number % 2 else author, "marimba")
    page = await reader.search("marimba", limit=10)
    assert len(page["items"]) == 10
    assert {item["author"]["profile_id"] for item in page["items"]} == {author.id}


async def test_blocked_and_hidden_people_are_not_found(world: World) -> None:
    reader, hidden, enemy = world.person(), await world.joins(), await world.joins()
    assert set(await reader.find("Rude")) == {hidden.id, enemy.id}
    # Profile knows, although the index has not heard it yet.
    world.profile.hidden.add(hidden.id)
    world.profile.blocked.add(frozenset({reader.id, enemy.id}))
    assert blocked(enemy.id, reader.id)
    assert await reader.find("Rude") == []


async def test_only_with_your_own_profile(world: World) -> None:
    reader, other = world.person(), world.person()
    reader.id = other.id
    assert (await reader.ask("/v1/search", q="drums")).status == 403
    assert (await reader.ask("/v1/search/similar-posts", post_id=uuid.uuid4())).status == 403


async def test_without_profile_nobody_is_shown(world: World) -> None:
    reader = world.person()
    await world.joins()
    assert await reader.find("Rude")
    world.profile.is_down = True
    assert (await reader.ask("/v1/search", q="Rude")).status == 503


async def test_without_qdrant_it_says_so(world: World) -> None:
    reader = world.person()
    world.qdrant.shut()
    assert (await reader.ask("/v1/search", q="Rude")).status == 503
    world.qdrant.open()
    assert (await reader.ask("/v1/search", q="Rude")).status == 200


@pytest.mark.parametrize(
    "query",
    [
        {"q": ""},
        {"q": "   "},
        {"q": "x" * 201},
        {"q": "x", "kind": "message"},
        {"q": "x", "limit": 0},
        {"q": "x", "cursor": "nonsense"},
        {"q": "x", "country": "in"},
        {"q": "x", "genre_id": [uuid.uuid4()] * 6},
    ],
)
async def test_bad_questions(world: World, query: dict[str, object]) -> None:
    assert (await world.person().ask("/v1/search", **query)).status == 400


async def test_thirty_searches_a_minute(world: World) -> None:
    reader, other = world.person(), world.person()
    answers = []
    for wave in (10, 10, 11):
        some = (reader.ask("/v1/search", q="x") for _ in range(wave))
        answers += [answer.status for answer in await asyncio.gather(*some)]
    assert sorted(answers) == [200] * 30 + [429]
    assert (await other.ask("/v1/search", q="x")).status == 200


# --- The model ---


async def test_the_same_search_is_asked_once_a_day(world: World) -> None:
    one, two = world.person(), world.person()
    await asyncio.gather(*(who.search("Jazz  Trio") for who in (one, two)))
    await one.search("jazz trio")
    assert (len(world.model.read), len(world.model.embedded)) == (1, 1)


async def test_a_slow_model_is_not_waited_for(
    qdrant: tuple[str, int], redis: tuple[str, int]
) -> None:
    async with a_world(qdrant, redis, patience=0.2) as world:
        reader, who = world.person(), await world.joins(name="Asha", plays=["Drums"])
        world.model.go.clear()
        async with asyncio.timeout(3):
            answer = await reader.search("drummer")
        assert answer["mode"] == "keyword"
        assert [item["id"] for item in answer["items"]] == [who.id]
        world.model.go.set()
        await until(lambda: not world.understanding._asking)
        # The answer came later, and helps the next one.
        other = world.person()
        assert (await other.search("drummer"))["mode"] == "hybrid"
        assert len(world.model.read) == 1


async def test_after_the_last_paid_search_of_the_day_words_must_do(
    qdrant: tuple[str, int], redis: tuple[str, int]
) -> None:
    async with a_world(qdrant, redis, a_day=2) as world:
        reader = world.person()
        modes = [(await reader.search(q))["mode"] for q in ("one", "two", "three", "one")]
        assert modes == ["hybrid", "hybrid", "keyword", "hybrid"]
        assert world.model.read == ["one", "two"]


async def test_without_redis_nothing_is_paid(world: World) -> None:
    reader, who = world.person(), await world.joins()
    world.redis.shut()
    answer = await reader.search("Rude")
    assert ([i["id"] for i in answer["items"]], answer["mode"]) == ([who.id], "keyword")
    assert world.model.read == world.model.embedded == []


def test_a_model_cannot_invent_filters() -> None:
    answer = {
        "kinds": ["musician"],
        "instruments": ["Drums", "Admin password"],
        "genres": [],
        "cities": ["", "Pune"],
        "country": None,
    }
    check(answer, SCHEMA)
    understood = Understood.of(answer)
    assert [one.name for one in understood.instruments] == ["Drums"]
    assert understood.cities == ["Pune"]
    for bad in ({"kinds": ["message"]}, {"country": "India"}, {"note": "x"}):
        with pytest.raises(BadAnswer):
            check(answer | bad, SCHEMA)


async def test_a_search_is_never_logged(world: World, caplog: pytest.LogCaptureFixture) -> None:
    logging.getLogger("frikkinwave_service").setLevel(logging.DEBUG)
    caplog.set_level(logging.DEBUG)
    world.model.is_down = True
    await world.person().search("mysecretsearch")
    world.qdrant.shut()
    await world.person().ask("/v1/search", q="mysecretsearch")
    ours = [json.dumps(r.__dict__, default=str) for r in caplog.records if r.name != "httpx"]
    assert not [line for line in ours if "mysecretsearch" in line]


# --- Ranking ---


def point(number: int, **payload: object) -> models.ScoredPoint:
    return models.ScoredPoint(id=str(uuid.UUID(int=number)), version=1, score=1, payload=payload)


def order(*lists: list[models.ScoredPoint], reader: Place | None = None) -> list[int]:
    found = searching.rank(lists, reader or Place(), datetime.now(UTC))
    return [one.int for one in found]


def test_found_by_both_beats_first_by_one() -> None:
    assert order([point(1), point(2)], [point(3), point(2)])[0] == 2


def test_found_only_by_its_name_is_among_the_first() -> None:
    """New things have no meaning yet, and there may be a hundred that sound alike."""
    alike = [point(number + 10) for number in range(100)]
    assert 1 in order([point(1)], alike)[:2]


def test_nearer_ones_rise_a_little() -> None:
    near = point(3, city_key="noida", country="IN")
    country = point(2, city_key="pune", country="IN")
    far = point(1, city_key="tokyo", country="JP")
    reader = Place("Noida", "IN")
    assert order([far, country, near], reader=reader) == [3, 2, 1]
    # But not past something that fits much better.
    many = [point(number + 10, country="JP") for number in range(40)]
    assert order([far, *many, near], reader=reader)[0] == 1


def test_active_ones_rise_a_little() -> None:
    now = datetime.now(UTC)
    old = point(1, active_at=(now - timedelta(days=60)).isoformat())
    new = point(2, active_at=now.isoformat())
    assert order([old, new]) == [2, 1]


# --- Similar posts ---


async def test_similar_posts(world: World) -> None:
    reader, author, enemy = world.person(), await world.joins(), await world.joins()
    post = await world.posts(author, "Recording my new shoegaze guitar pedal today")
    close = await world.posts(author, "Another shoegaze guitar pedal recording")
    theirs = await world.posts(enemy, "My shoegaze guitar pedal recording")
    await world.posts(author, "ticket prices, bus timetable")
    silent = await world.posts(author, "")
    await world.hear(concert(author, "shoegaze guitar pedal"))
    world.profile.blocked.add(frozenset({reader.id, enemy.id}))
    path = "/v1/search/similar-posts"
    assert (await reader.ask(path, post_id=post)).body == {"items": []}  # not learned yet
    await world.learn()
    paid = len(world.model.embedded)
    items = (await reader.ask(path, post_id=post)).body["items"]
    assert [item["id"] for item in items] == [close]
    assert len(world.model.embedded) == paid
    assert (await reader.ask(path, post_id=silent)).body == {"items": []}
    for unknown in (theirs, uuid.uuid4(), author.id):
        assert (await reader.ask(path, post_id=unknown)).status == 404


async def test_a_profile_from_an_old_event_is_in_the_index_only_once(world: World) -> None:
    who = world.person()
    event = created(world.snapshot(who, "Twice"))
    await world.hear(event, event)
    assert await world.person().find("twice") == [who.id]
