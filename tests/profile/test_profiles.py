import asyncio
import json
import uuid
from typing import Any
from urllib.parse import quote

import psycopg
import pytest
from frikkinwave_service.database import Database
from frikkinwave_service.http import HttpServer
from frikkinwave_service.links import youtube_video_id
from frikkinwave_service.migrations import upgrade
from profile_service import api
from profile_service.__main__ import MIGRATIONS

from tests import conftest
from tests.profile.conftest import CONTRACT, HOME, Person, World
from tests.service.conftest import ask, free_port
from tests.service.test_tokens import Auth, verifier

pytestmark = pytest.mark.anyio


def test_every_endpoint_in_the_contract_exists(db: conftest.Database) -> None:
    app = api.create(Database(db.dsn), verifier(Auth()), None)
    assert CONTRACT.missing_or_extra(app) == set()


async def catalog(world: World, name: str) -> list[str]:
    return [item["id"] for item in (await world.visitor.get(f"/v1/{name}"))["items"]]


async def test_creating_each_type(world: World) -> None:
    person = world.person()
    refused = await person.ask(
        "POST",
        "/v1/profiles",
        {
            "type": "band",
            "handle": "too_early",
            "display_name": "B",
            "city": "Noida",
            "country": "IN",
            "share_to_feed": True,
        },
    )
    assert (refused.status, refused.code) == (409, "musician_required")

    guitar, drums, *_ = await catalog(world, "instruments")
    rock, *_ = await catalog(world, "genres")
    musician = await person.create(
        "musician",
        genre_ids=[rock],
        musician={
            "experience_years": 7,
            "instruments": [
                {"instrument_id": guitar, "skill_level": "advanced"},
                {"instrument_id": drums, "skill_level": "beginner"},
            ],
        },
    )
    assert musician["can_edit"]
    assert len(musician["musician"]["instruments"]) == 2
    band = await person.create("band", band={"formed_on": "2019-04-01"})
    assert band["band"] == {
        "formed_on": "2019-04-01",
        "show_past_members": False,
        "accepts_join_requests": True,
    }
    venue = await person.create("venue", venue=HOME | {"capacity": 300})
    assert venue["venue"]["address"] == HOME["address"]  # venues are public places
    pad = await person.create("jampad")

    mine = (await person.get("/v1/me/profiles"))["items"]
    assert mine[0]["id"] == musician["id"]
    assert {item["id"] for item in mine} == {x["id"] for x in (musician, band, venue, pad)}
    assert (await world.visitor.get(f"/v1/profiles/by-handle/{band['handle']}"))["id"] == band["id"]

    assert world.facts(band["id"]) == ["profile_created", "member_joined", "band_admin_changed"]
    (created,) = world.events(musician["id"])
    assert created.profile_created.share_to_feed
    assert len(created.profile_created.profile.instruments) == 2
    assert created.metadata.actor_user_id == str(person.user)


async def test_one_musician_each_and_unique_handles(world: World) -> None:
    person = await world.musician(handle="first_come")
    body = {
        "type": "musician",
        "handle": "second",
        "display_name": "x",
        "city": "x",
        "country": "IN",
        "share_to_feed": False,
    }
    assert (await person.ask("POST", "/v1/profiles", body)).code == "musician_exists"
    taken = await world.person().ask("POST", "/v1/profiles", body | {"handle": "first_come"})
    assert (taken.status, taken.code) == (409, "handle_taken")


BASE: dict[str, Any] = {
    "type": "musician",
    "handle": "fine",
    "display_name": "x",
    "city": "x",
    "country": "IN",
    "share_to_feed": False,
}


@pytest.mark.parametrize(
    "change",
    [
        {"handle": "Not Allowed"},
        {"handle": "abc\n"},
        {"display_name": "   "},
        {"display_name": "a\0b"},
        {"bio": "\ud800"},
        {"country": "in"},
        {"owner_user_id": "x"},  # nothing unexpected is accepted
        {"venue": HOME},
        {"type": "venue"},
        {"type": "jampad", "jampad": HOME},  # no area
        {"type": "venue", "venue": HOME | {"lat": 91}},
        {"type": "venue", "venue": HOME | {"lat": float("nan")}},
        {"type": "venue", "venue": HOME | {"capacity": 10**12}},
        {"genre_ids": ["0b0e7d3e-6a55-4b0e-9f0e-1f2f3a4b5c6d"]},  # unknown
        {"genre_ids": ["cbce8ea6-df7e-5352-80f3-c0fa12e182db"] * 2},
        {"musician": {"experience_years": 101}},
    ],
)
async def test_invalid_profiles_are_refused(world: World, change: dict[str, Any]) -> None:
    refused = await world.person().ask("POST", "/v1/profiles", BASE | change)
    assert (refused.status, refused.code) == (400, "invalid")


async def test_names_for_a_list_of_ids(world: World) -> None:
    first, second = await world.musician(display_name="First"), await world.musician()
    gone = await world.musician()
    hide = "UPDATE profiles SET status = 'hidden', hidden_reasons = '{moderator}' WHERE id = %s"
    world.db.rows(f"{hide} RETURNING 1", gone.musician)

    ids = [second.musician, str(uuid.uuid4()), gone.musician, first.musician, second.musician]
    address = "/v1/profiles?" + "&".join(f"id={one}" for one in ids)
    items = (await world.visitor.get(address))["items"]
    assert [item["id"] for item in items] == [second.musician, first.musician]
    assert items[1]["display_name"] == "First"

    many = "&".join(f"id={uuid.uuid4()}" for _ in range(101))
    for wrong in ("", "?id=x", f"?{many}"):
        assert (await world.visitor.ask("GET", f"/v1/profiles{wrong}")).status == 400


async def test_changing_a_profile(world: World) -> None:
    person = await world.musician(bio="before", musician={"experience_years": 3})
    path = f"/v1/profiles/{person.musician}"
    version = (await person.get(path))["version"]
    changed = await person.ask("PATCH", path, {"version": version, "bio": "after"})
    assert (changed.body["bio"], changed.body["version"]) == ("after", version + 1)
    assert changed.body["musician"]["experience_years"] == 3  # left out, so unchanged

    stale = await person.ask("PATCH", path, {"version": version, "bio": "lost update"})
    assert (stale.status, stale.code) == (409, "version_conflict")
    null = {"version": version + 1, "musician": {"experience_years": None}}
    assert (await person.ask("PATCH", path, null)).body["musician"]["experience_years"] is None
    for wrong in (
        {"version": version + 2},
        {"version": version + 2, "bio": None},
        {"version": version + 2, "band": {"show_past_members": True}},
    ):
        assert (await person.ask("PATCH", path, wrong)).status == 400

    stranger = await world.musician()
    refused = await stranger.ask("PATCH", path, {"version": version + 2, "bio": "mine now"})
    assert refused.status == 403
    visitor = await world.visitor.ask("PATCH", path, {"version": version + 2, "bio": "x"})
    assert visitor.status == 401
    assert not (await stranger.get(path))["can_edit"]
    assert world.facts(person.musician) == ["profile_created", "profile_updated", "profile_updated"]


async def test_a_private_address_never_leaves(
    world: World, capfd: pytest.CaptureFixture[str]
) -> None:
    owner, stranger = world.person(), world.person()
    pad = await owner.create("jampad")
    path = f"/v1/profiles/{pad['id']}"
    assert (await owner.get(path))["jampad"]["address"] == HOME["address"]

    def leaks(text: str) -> bool:
        return any(secret in text for secret in ("Secret Lane", "28.571", "77.324"))

    for viewer in (stranger, world.visitor):
        shown = (await viewer.get(path))["jampad"]
        assert (shown["address"], shown["lat"], shown["lng"]) == (None, 28.57, 77.32)
    await owner.ask("PATCH", path, {"version": 1, "bio": "Come and play"})
    assert not leaks(str(world.events(pad["id"])))
    assert not leaks("".join(capfd.readouterr()))

    # The owner may choose to show it.
    public = {"version": 2, "jampad": {"is_address_public": True}}
    assert (await owner.ask("PATCH", path, public)).status == 200
    assert (await stranger.get(path))["jampad"]["address"] == HOME["address"]
    assert leaks(str(world.events(pad["id"])[-1]))
    hidden_again = {"version": 3, "jampad": {"is_address_public": False}}
    await owner.ask("PATCH", path, hidden_again)
    assert not leaks(json.dumps(await stranger.get(path)))


async def test_prices_keep_their_exact_value(world: World) -> None:
    owner = world.person()
    rate = {"amount": "499.90", "currency": "INR"}
    pad = await owner.create("jampad", jampad=HOME | {"area": "x", "hourly_rate": rate})
    assert pad["jampad"]["hourly_rate"] == rate
    gone = {"version": 1, "jampad": {"hourly_rate": None}}
    path = f"/v1/profiles/{pad['id']}"
    assert (await owner.ask("PATCH", path, gone)).body["jampad"]["hourly_rate"] is None


@pytest.mark.parametrize(
    ("url", "video"),
    [
        ("https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=3", "dQw4w9WgXcQ"),
        ("https://youtu.be/dQw4w9WgXcQ?si=x", "dQw4w9WgXcQ"),
        ("https://m.youtube.com/shorts/dQw4w9WgXcQ", "dQw4w9WgXcQ"),
        ("https://youtube.com.evil.test/watch?v=dQw4w9WgXcQ", None),
        ("javascript:alert(1)//youtu.be/dQw4w9WgXcQ", None),
        ("https://youtu.be/<script>", None),
        ("https://[broken", None),
        ("", None),
    ],
)
def test_only_youtube_links_are_understood(url: str, video: str | None) -> None:
    assert youtube_video_id(url) == video


async def test_videos(world: World) -> None:
    person, stranger = await world.musician(), await world.musician()
    path = f"/v1/musicians/{person.musician}/videos"
    ids = []
    for number in range(5):
        body = {
            "url": f"https://youtu.be/{number:011}",
            "title": f"Gig {number}",
            "share_to_feed": number == 0,
        }
        ids.append((await person.ask("POST", path, body)).body["id"])
    assert (await person.ask("POST", path, body)).code == "video_exists"
    assert (await stranger.ask("POST", path, body)).status == 403
    assert (await person.ask("POST", path, body | {"url": "https://x.test"})).status == 400

    first = await world.visitor.get(f"{path}?limit=2")
    second = await world.visitor.get(f"{path}?limit=2&cursor={first['next_cursor']}")
    third = await world.visitor.get(f"{path}?limit=2&cursor={second['next_cursor']}")
    pages = [item["id"] for page in (first, second, third) for item in page["items"]]
    assert (pages, third["next_cursor"]) == (ids[::-1], None)
    for wrong in ("nonsense", quote("ü"), "MjAyNg=="):
        assert (await world.visitor.ask("GET", f"{path}?cursor={wrong}")).status == 400

    assert (await stranger.ask("DELETE", f"{path}/{ids[0]}")).status == 403
    assert (await person.ask("DELETE", f"{path}/{ids[0]}")).status == 204
    assert (await person.ask("DELETE", f"{path}/{ids[0]}")).status == 404
    assert world.facts(person.musician).count("performance_video_added") == 5


async def test_an_impossible_id_is_simply_not_found(world: World) -> None:
    for path in (
        "/v1/profiles/nonsense",
        "/v1/profiles/by-handle/No%20Such",
        "/v1/bands/x/members",
    ):
        assert (await world.visitor.ask("GET", path)).status == 404


async def test_people_see_their_own_changes_although_the_replica_lags(
    db: conftest.Database, postgres: str
) -> None:
    """The replica here is an empty database: one that has received nothing yet."""
    with psycopg.connect(postgres, autocommit=True) as admin:
        admin.execute("DROP DATABASE IF EXISTS lagging_replica")
        admin.execute("CREATE DATABASE lagging_replica")
    replica, port = postgres.rsplit("/", 1)[0] + "/lagging_replica", free_port()
    upgrade(replica, MIGRATIONS)
    async with Database(db.dsn, replica=replica) as database:
        stop = asyncio.Event()
        app = api.create(database, verifier(Auth()), None)
        server = HttpServer(app, port=port, host="127.0.0.1")
        running = asyncio.create_task(server.run(stop))
        await server.started.wait()
        writer = Person(World(port, 0, db, database), uuid.uuid4())
        made = await writer.create("musician")
        path = f"/v1/profiles/{made['id']}"
        reply = await ask(port, "/v1/profiles", method="POST")
        assert reply.set_cookies == ()  # only a successful write counts
        assert (await writer.ask("GET", path)).status == 404
        assert (await writer.ask("GET", path, cookies="recent_write=1")).status == 200
        stop.set()
        await running


async def test_a_migration_may_add_a_column_while_profile_runs(world: World) -> None:
    person = await world.musician()
    pages = [f"/v1/profiles/{person.musician}", f"/v1/musicians/{person.musician}/videos"]
    for _ in range(12):  # often enough for every connection to prepare its queries
        for page in pages:
            await person.get(page)
    for table in ("profiles", "musicians", "profile_videos"):
        world.db.run(f"ALTER TABLE {table} ADD COLUMN later integer")
    try:
        for _ in range(12):
            for page in pages:
                await person.get(page)
    finally:
        for table in ("profiles", "musicians", "profile_videos"):
            world.db.run(f"ALTER TABLE {table} DROP COLUMN later")
