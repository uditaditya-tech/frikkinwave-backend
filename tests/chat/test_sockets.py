"""Open sockets, on two pods, through outages, restarts and lost access."""

import asyncio
import json
import uuid
from collections.abc import Iterable
from datetime import timedelta

import pytest
import websockets
from chat_service.sockets import MOST_PER_PERSON
from frikkinwave.events.v1.profile_pb2 import BandAdminChanged, ProfileEvent

from tests.chat.conftest import WEB, World
from tests.service.conftest import until
from tests.service.test_tokens import token

pytestmark = pytest.mark.anyio


async def test_a_message_reaches_every_tab_of_both_sides(world: World) -> None:
    one, two, talk = await world.friends()
    outsider = world.person()
    async with (
        one.tab() as mine,
        one.tab(port=world.other_port) as my_other,
        two.tab(port=world.other_port) as theirs,
        outsider.tab() as nobody,
    ):
        client = await mine.say(talk, "hi there")
        ack = await mine.wait("ack")
        assert ack["client_message_id"] == client
        assert (ack["message"]["seq"], ack["message"]["sent_by_me"]) == (3, True)
        for tab, profile, by_me in ((my_other, one.id, True), (theirs, two.id, False)):
            got = await tab.wait("message")
            assert (got["profile_id"], got["message"]["sent_by_me"]) == (profile, by_me)
            assert (got["message"]["seq"], got["message"]["body"]) == (3, "hi there")
        # The tab that wrote it has its ack.
        assert mine.of("message") == nobody.frames == []

        await one.write(two, "by request")
        assert (await mine.wait("message"))["message"]["seq"] == 4
        await one.ask("DELETE", f"/v1/conversations/{talk}/messages/3")
        gone = {"type": "deleted", "conversation_id": talk, "seq": 3}
        assert await theirs.wait("deleted") == await mine.wait("deleted") == gone


async def test_many_messages_arrive_in_order(world: World) -> None:
    one, two, talk = await world.friends()
    async with one.tab() as mine, two.tab(port=world.other_port) as theirs:
        for number in range(25):
            await mine.say(talk, str(number))
        await theirs.wait("message", 25)
        assert [f["message"]["body"] for f in theirs.of("message")] == [str(n) for n in range(25)]
        assert [f["message"]["seq"] for f in mine.of("ack")] == list(range(3, 28))


async def test_all_admins_of_a_band_see_it(world: World) -> None:
    fan, band = world.person(), world.person("band")
    second = world.admin_of(band)
    talk = (await fan.write(band)).body["conversation_id"]
    async with band.tab() as first, second.tab() as other, fan.tab() as theirs:
        await first.say(talk, "from the band")
        await first.wait("ack")
        assert (await other.wait("message"))["message"]["sent_by_me"] is False
        assert (await theirs.wait("message"))["message"]["sender_profile_id"] == band.id


async def test_reading_through_the_socket(world: World) -> None:
    one, two, talk = await world.friends()
    await one.write(two)
    async with two.tab() as tab:
        frame = {
            "type": "read",
            "acting_profile_id": two.id,
            "conversation_id": talk,
            "seq": 3,
        }
        await tab.line.send(json.dumps(frame))
        await until(lambda: world.events(talk)[-1].HasField("conversation_read"), within=5)
        assert tab.frames == []


async def test_refusals_keep_the_socket_open(world: World) -> None:
    one, two, talk = await world.friends()
    stranger = world.person()
    async with one.tab() as tab:

        async def refused(count: int) -> tuple[object, object]:
            error = await tab.wait("error", count)
            return error["client_message_id"], error["code"]

        assert await refused_after(tab, "no JSON") == (None, "invalid")
        assert await refused_after(tab, "[1]") == (None, "invalid")
        blank = await tab.say(talk, "  ")
        assert await refused(3) == (blank, "invalid")
        unknown = await tab.say(str(uuid.uuid4()))
        assert await refused(4) == (unknown, "not_found")
        foreign = await tab.say(talk, acting_profile_id=stranger.id)
        assert (await refused(5))[0] == foreign
        world.profile.is_down = True
        down = await tab.say(talk)
        assert await refused(6) == (down, "try_again")
        world.profile.is_down = False
        world.profile.blocked.add(frozenset({one.id, two.id}))
        blocked = await tab.say(talk)
        assert await refused(7) == (blocked, "not_allowed")
        world.profile.blocked.clear()
        world.db.run("UPDATE sending SET messages = 30 WHERE user_id = %s", one.user)
        many = await tab.say(talk)
        assert await refused(8) == (many, "rate_limited")
        world.db.run("DELETE FROM sending WHERE user_id = %s", one.user)
        await tab.say(talk)
        assert (await tab.wait("ack"))["message"]["seq"] == 3


async def refused_after(tab: object, text: str) -> tuple[object, object]:
    count = len(tab.of("error"))  # type: ignore[attr-defined]
    await tab.line.send(text)  # type: ignore[attr-defined]
    error = await tab.wait("error", count + 1)  # type: ignore[attr-defined]
    return error["client_message_id"], error["code"]


async def test_a_huge_frame_ends_the_socket(world: World) -> None:
    async with world.person().tab() as tab:
        await tab.line.send("x" * 70_000)
        assert await tab.closed() == 1009


# --- Opening ---


@pytest.mark.parametrize(
    ("origin", "cookie", "status"),
    [("https://evil.example", True, 403), (None, True, 403), (WEB, False, 401)],
)
async def test_who_cannot_open_one(
    world: World, origin: str | None, *, cookie: bool, status: int
) -> None:
    headers = {"Cookie": f"access_token={token()}"} if cookie else {}
    with pytest.raises(websockets.InvalidStatus) as refused:
        async with websockets.connect(
            f"ws://127.0.0.1:{world.port}/v1/chat/socket",
            origin=websockets.Origin(origin) if origin else None,
            additional_headers=headers,
        ):
            pass
    assert refused.value.response.status_code == status


async def test_one_person_cannot_use_up_a_pod(world: World) -> None:
    person = world.person()
    tabs = [person.tab() for _ in range(MOST_PER_PERSON)]
    for tab in tabs:
        await tab.__aenter__()
    with pytest.raises(websockets.InvalidStatus) as refused:
        await person.tab().__aenter__()
    assert refused.value.response.status_code == 429
    for tab in tabs:
        await tab.__aexit__(None, None, None)
    async with person.tab():
        pass
    await until(lambda: not world.pods[0]._sockets, within=5)
    await until(lambda: not world.pods[0]._subscriber._confirmed, within=5)


# --- Ending ---


async def test_it_ends_with_the_token(world: World) -> None:
    async with world.person().tab(lasts=timedelta(seconds=1)) as tab:
        assert await tab.closed() == 4401


async def test_a_removed_admin_is_out_at_once(world: World) -> None:
    """Even before their socket closes, they get and send nothing."""
    fan, band = world.person(), world.person("band")
    second = world.admin_of(band)
    talk = (await fan.write(band)).body["conversation_id"]
    async with second.tab(port=world.other_port) as tab, band.tab() as stays:
        await asyncio.sleep(0.3)  # the first message may still be on its way
        tab.frames.clear()
        stays.frames.clear()
        world.profile.admins[band.id].remove(second.user)
        await band.write(fan)
        await fan.write(band, "a secret")
        await stays.wait("message", 2)
        assert tab.frames == []
        await tab.say(talk, "let me in")
        assert (await tab.wait("error"))["code"] == "forbidden"
        assert (await second.ask("GET", f"/v1/conversations/{talk}/messages")).status == 403

        fact = BandAdminChanged(band_id=band.id, musician_user_id=second.user, is_admin=False)
        await world.hear(ProfileEvent(band_admin_changed=fact))
        assert await tab.closed() == 4403
        await asyncio.sleep(0.2)
        assert stays.line.close_code is None


async def test_nothing_is_missed_when_redis_fails(world: World) -> None:
    one, two, talk = await world.friends()
    async with two.tab(port=world.other_port) as theirs:
        world.redis.shut()
        async with asyncio.timeout(3):  # saved and answered all the same
            assert (await one.write(two, "while it was down")).status == 201
        await asyncio.sleep(0.3)
        assert theirs.frames == []
        world.redis.open()
        # Told to come back, so that the browser asks for what it missed.
        assert await theirs.closed(within=15) == 1001
    async with two.tab(port=world.other_port) as again:
        missed = await two.messages(talk, "?after_seq=2")
        assert [message["body"] for message in missed] == ["while it was down"]
        await one.write(two, "and now")
        assert (await again.wait("message"))["message"]["seq"] == 4


async def test_a_slow_redis(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """The sender does not wait for it. And once a message is saved, closing the socket
    does not stop its delivery.
    """
    one, two, talk = await world.friends()
    go_on = asyncio.Event()
    publish = world.live.publish

    async def slowly(messages: Iterable[tuple[str, bytes]]) -> None:
        await go_on.wait()
        await publish(messages)

    async with one.tab() as mine, two.tab(port=world.other_port) as theirs:
        monkeypatch.setattr(world.live, "publish", slowly)
        try:
            await mine.say(talk)
            await mine.wait("ack")
            world.pods[0]._everyone_back()
            await asyncio.sleep(0.2)
            assert theirs.frames == []
        finally:
            go_on.set()
        assert (await theirs.wait("message"))["message"]["seq"] == 3
        assert await mine.closed() == 1001


async def test_a_restart_sends_everyone_away_politely(world: World) -> None:
    one, two, talk = await world.friends()
    async with one.tab() as mine, two.tab() as theirs:
        for _ in range(5):
            await mine.say(talk)
        await mine.wait("ack")
        world.pods[0]._is_stopping = True
        world.pods[0]._everyone_back()
        assert await mine.closed() == await theirs.closed() == 1001
        # Whatever was saved has been acknowledged.
        saved = len(await one.messages(talk, "?limit=100")) - 2
        assert len(mine.of("ack")) == saved
        with pytest.raises(websockets.InvalidStatus) as refused:
            await one.tab().__aenter__()
        assert refused.value.response.status_code == 503


async def test_a_browser_that_does_not_read_is_sent_away(world: World) -> None:
    _, two, talk = await world.friends()
    async with two.tab() as tab:
        await until(lambda: len(world.pods[0]._sockets) == 1)
        (socket,) = next(iter(world.pods[0]._sockets.values()))
        for _ in range(500):
            socket.put(json.dumps({"type": "deleted", "conversation_id": talk, "seq": 1}))
        assert await tab.closed() == 1001
