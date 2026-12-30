"""The list of alerts, and the live stream."""

import asyncio
import contextlib
import http.client
import json
import uuid
from datetime import timedelta

import pytest
from frikkinwave.events.v1.opportunity_pb2 import JamInviteSent, OpportunityEvent
from frikkinwave_service.database import Database
from frikkinwave_service.http import HttpServer
from notification_service import api
from notification_service.streams import MOST_PER_PERSON, Streams

from tests.conftest import Database as TestDatabase
from tests.notification.conftest import CONTRACT, World, new_id, stamped
from tests.service.conftest import ask, free_port, until
from tests.service.test_tokens import Auth, token, verifier

pytestmark = pytest.mark.anyio


async def invite(world: World, profile: str, *, hint: bool = True) -> None:
    fact = JamInviteSent(
        invite_id=new_id(), inviter_profile_id=new_id(), invitee_profile_id=profile
    )
    await world.hear(stamped(OpportunityEvent(jam_invite_sent=fact)), hint=hint)


async def test_every_documented_endpoint_exists(db: TestDatabase) -> None:
    async with Database(db.dsn) as database:
        app = api.create(verifier(Auth()), database, Streams(database, "redis://127.0.0.1:1/0"))
        assert not CONTRACT.missing_or_extra(app)


async def test_pages_and_reading(world: World) -> None:
    me, other = await world.profile(), await world.profile()
    user = world.users[me]
    for _ in range(5):
        await invite(world, me)
    await invite(world, other)
    first = (await world.ask(user, path="?limit=2")).body
    assert [item["seq"] for item in first["items"]] == [5, 4]
    assert first["unread_count"] == 5
    await invite(world, me)  # does not move the second page
    second = (await world.ask(user, path=f"?limit=3&cursor={first['next_cursor']}")).body
    assert [item["seq"] for item in second["items"]] == [3, 2, 1]
    assert second["next_cursor"] is None

    assert (await world.ask(user, "POST", "/read", {"seqs": [1, 6, 99]})).status == 204
    after = (await world.ask(user)).body
    assert [item["seq"] for item in after["items"] if item["read"]] == [6, 1]
    assert after["unread_count"] == 4
    for _ in range(2):
        assert (await world.ask(user, "POST", "/read", {"up_to_seq": 4})).status == 204
    assert (await world.ask(user)).body["unread_count"] == 1
    assert (await world.ask(world.users[other])).body["unread_count"] == 1, "only my own"


@pytest.mark.parametrize("path", ["?cursor=x", "?cursor=99999999999999999999", "?limit=0"])
async def test_bad_questions(world: World, path: str) -> None:
    assert (await world.ask(new_id(), path=path)).status == 400


@pytest.mark.parametrize(
    "body", [{}, {"seqs": []}, {"seqs": [0]}, {"seqs": [1], "up_to_seq": 1}, {"up_to_seq": 2**63}]
)
async def test_bad_reading(world: World, body: object) -> None:
    assert (await world.ask(new_id(), "POST", "/read", body)).status == 400


async def test_only_with_a_token(world: World) -> None:
    for path in ("/v1/notifications", "/v1/live"):
        assert (await ask(world.port, path)).status == 401
    cookie = {"Cookie": f"access_token={token()}"}
    reply = await ask(world.port, "/v1/notifications/read", method="POST", headers=cookie)
    assert reply.status == 403


async def test_an_answer_never_misses_what_a_hint_announced(db: TestDatabase, world: World) -> None:
    """The replica here is an empty copy of the tables, so it is always behind."""
    me = await world.profile()
    await invite(world, me)
    db.run("CREATE SCHEMA behind")
    for table in ("recipients", "notifications", "known_profiles"):
        db.conn.execute(f"CREATE TABLE behind.{table} (LIKE {table})".encode())
    port, stop = free_port(), asyncio.Event()
    behind = f"{db.dsn}?options=-csearch_path%3Dbehind"
    async with Database(db.dsn, replica=behind) as database:
        app = api.create(verifier(Auth()), database, Streams(database, "redis://127.0.0.1:1/0"))
        server = HttpServer(app, port=port, host="127.0.0.1")
        running = asyncio.create_task(server.run(stop))
        await server.started.wait()
        headers = {"Cookie": f"access_token={token(sub=world.users[me])}"}
        plain = await ask(port, "/v1/notifications", headers=headers)
        assert json.loads(plain.text)["items"] == [], "otherwise this test proves nothing"
        told = await ask(port, "/v1/notifications?min_seq=1", headers=headers)
        assert [item["seq"] for item in json.loads(told.text)["items"]] == [1]
        stop.set()
        await running


# --- The live stream ---


async def test_a_hint_arrives_at_every_tab_of_the_right_person(world: World) -> None:
    me, other = await world.profile(), await world.profile()
    async with world.browser(me) as one, world.browser(me) as two, world.browser(other) as third:
        await until(lambda: len(world.streams._streams) == 2)
        await asyncio.sleep(0.3)
        await invite(world, me)
        await until(lambda: one.hints == two.hints == [1], within=3)
        assert "id: 1" in one.lines
        assert "event: notification" in one.lines
        assert third.hints == []
    await until(lambda: not world.streams._streams, within=5)
    # Otherwise Redis would keep sending for nobody.
    await until(lambda: not world.streams._subscriber._confirmed, within=5)


async def test_coming_back_after_missing_some(world: World) -> None:
    me = await world.profile()
    for _ in range(3):
        await invite(world, me)
    async with world.browser(me, seen=1) as behind, world.browser(me, seen=3) as current:
        await until(lambda: behind.hints == [3], within=3)
        await asyncio.sleep(0.3)
        assert current.hints == []
    async with world.browser(me) as new:
        await until(lambda: new.hints == [3], within=3)


async def test_a_crowd_coming_back_shares_its_queries(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    crowd = [await world.profile() for _ in range(40)]
    for person in crowd:
        await invite(world, person)
    asked: list[int] = []
    look = world.streams._look

    async def counted(users: list[uuid.UUID]) -> None:
        asked.append(len(users))
        await asyncio.sleep(0.1)  # a slow database
        await look(users)

    monkeypatch.setattr(world.streams, "_look", counted)
    async with contextlib.AsyncExitStack() as stack:
        browsers = await asyncio.gather(
            *(stack.enter_async_context(world.browser(person)) for person in crowd)
        )
        await until(lambda: all(browser.hints == [1] for browser in browsers), within=10)
    assert sum(asked) == 40
    assert len(asked) < 20


async def test_redis_goes_away_and_comes_back(world: World) -> None:
    me = await world.profile()
    async with world.browser(me) as browser:
        await until(lambda: "" in browser.lines)
        await asyncio.sleep(0.3)
        world.redis.shut()
        await invite(world, me)  # saved, but its hint is lost
        assert len(await world.alerts(me)) == 1
        await asyncio.sleep(0.5)
        assert browser.hints == []
        world.redis.open()
        await until(lambda: browser.hints == [1], within=15)
        await invite(world, me)
        await until(lambda: browser.hints == [1, 2], within=5)


async def test_a_lost_hint_is_noticed_without_any_failure(world: World) -> None:
    """As if notify-worker had stopped between saving and announcing."""
    me = await world.profile()
    world.streams._look_every = 0.5
    world.streams._look_at_everyone()
    async with world.browser(me) as browser:
        await asyncio.sleep(0.5)
        await invite(world, me, hint=False)
        await until(lambda: browser.hints == [1], within=5)


async def test_the_stream_ends_with_the_token(world: World) -> None:
    me = await world.profile()
    async with world.browser(me, lasts=timedelta(seconds=2)) as browser:
        assert not browser.ended
        await until(lambda: browser.ended, within=5)


async def test_a_restart_spreads_people_out(world: World) -> None:
    me = await world.profile()
    streams = world.streams
    async with world.browser(me) as browser:
        await until(lambda: "" in browser.lines)
        streams._stopping = True
        for stream in next(iter(streams._streams.values())):
            stream.wake.set()
        await until(lambda: browser.ended, within=3)
        (retry,) = [line for line in browser.lines if line.startswith("retry: ")]
        assert 0 <= int(retry[7:]) <= 30_000


async def test_one_person_cannot_use_up_a_pod(world: World) -> None:
    me = await world.profile()
    headers = {"Cookie": f"access_token={token(sub=world.users[me])}"}
    lines = []

    def connect() -> int:
        line = http.client.HTTPConnection("127.0.0.1", world.port, timeout=10)
        line.request("GET", "/v1/live", headers=headers)
        lines.append(line)
        return line.getresponse().status

    statuses = [await asyncio.to_thread(connect) for _ in range(MOST_PER_PERSON + 1)]
    assert statuses == [200] * MOST_PER_PERSON + [429]
    for line in lines:
        line.close()
