"""Who may write to whom, and what each side sees."""

import asyncio
import logging
import uuid

import pytest
from chat_service import api
from chat_service.access import Access
from chat_service.messages import CLEAN
from chat_service.sockets import Sockets
from frikkinwave_service.database import Database
from frikkinwave_service.live import Publisher
from frikkinwave_service.rpc import channel

from tests.chat.conftest import CONTRACT, WEB, World
from tests.conftest import Database as TestDatabase
from tests.fake_profile import status_changed
from tests.service.conftest import ask, until
from tests.service.test_tokens import Auth, token, verifier

pytestmark = pytest.mark.anyio


async def test_every_documented_endpoint_exists(db: TestDatabase) -> None:
    nowhere = "redis://127.0.0.1:1/0"
    async with (
        Database(db.dsn) as database,
        channel("127.0.0.1:1") as profile,
        Publisher(nowhere) as live,
    ):
        app = api.create(
            database, verifier(Auth()), Access(profile), live, Sockets(nowhere), web_url=WEB
        )
        # The framework lists a socket separately. test_sockets opens it.
        assert CONTRACT.missing_or_extra(app) == {("GET", "/v1/chat/socket")}


# --- First messages ---


async def test_a_first_message_waits_for_an_answer(world: World) -> None:
    fan, star = world.person(), world.person()
    first = await fan.write(star, "please listen")
    assert (first.status, first.body["seq"], first.body["sent_by_me"]) == (201, 1, True)
    again = await fan.write(star, "hello?")
    assert (again.status, again.body["code"]) == (409, "awaiting_reply")
    talk = first.body["conversation_id"]

    assert await star.box() == []
    (request,) = await star.box("requests")
    assert (request["id"], request["status"], request["unread_count"]) == (talk, "requested", 1)
    assert request["other_profile"]["id"] == fan.id
    assert request["last_message"]["body"] == "please listen"
    assert not request["last_message"]["sent_by_me"]
    (waiting,) = await fan.box()
    assert (waiting["status"], waiting["unread_count"]) == ("requested", 0)
    assert await fan.box("requests") == []

    assert (await star.ask("POST", f"/v1/conversations/{talk}/accept")).body["status"] == "accepted"
    repeat = await star.ask("POST", f"/v1/conversations/{talk}/accept")
    assert (repeat.status, repeat.body["code"]) == (409, "not_requested")
    assert (await fan.write(star, "thanks")).body["seq"] == 2
    kinds = [event.WhichOneof("payload") for event in world.events(talk)]
    assert kinds == ["message_sent", "conversation_accepted", "message_sent"]
    assert [e.message_sent.is_request for e in world.events(talk)[::2]] == [True, False]


async def test_answering_accepts(world: World) -> None:
    one, two, talk = await world.friends()
    for person in (one, two):
        ((shown),) = await person.box()
        assert shown["status"] == "accepted"
    assert (await one.write(two)).status == 201
    last = world.sent(talk)[-1]
    assert (last.recipient_profile_id, list(last.recipient_user_ids)) == (two.id, [two.user])


async def test_a_decline_is_not_revealed(world: World) -> None:
    fan, star = world.person(), world.person()
    talk = (await fan.write(star)).body["conversation_id"]
    before = await fan.box()
    asked = await fan.ask("POST", f"/v1/conversations/{talk}/decline")
    assert asked.status == 409, "only the other side answers"
    declined = await star.ask("POST", f"/v1/conversations/{talk}/decline")
    assert declined.body["status"] == "declined"
    assert await fan.box() == before
    refused = await fan.write(star)
    assert (refused.status, refused.body["code"]) == (409, "awaiting_reply")
    assert await star.box() == await star.box("requests") == []
    assert len(world.events(talk)) == 1
    # Not even after a month. But the other side may change its mind.
    world.db.run("UPDATE conversations SET requested_at = now() - interval '31 days'")
    assert (await fan.write(star)).status == 409
    assert (await star.write(fan)).body["seq"] == 2
    assert (await fan.write(star)).body["seq"] == 3


async def test_asking_again_after_a_month(world: World) -> None:
    fan, star = world.person(), world.person()
    talk = (await fan.write(star)).body["conversation_id"]
    world.db.run(
        "UPDATE conversations SET requested_at = now() - interval '31 days' WHERE id = %s", talk
    )
    assert (await fan.write(star)).body["seq"] == 2
    assert (await fan.write(star)).status == 409


async def test_two_people_write_first_at_the_same_moment(world: World) -> None:
    for _ in range(10):
        one, two = world.person(), world.person()
        answers = await asyncio.gather(one.write(two), two.write(one))
        assert {answer.status for answer in answers} == {201}
        assert {answer.body["seq"] for answer in answers} == {1, 2}
        assert len({answer.body["conversation_id"] for answer in answers}) == 1


# --- Sending ---


async def test_a_retry_sends_nothing_twice(world: World) -> None:
    one, two, talk = await world.friends()
    client = str(uuid.uuid4())
    answers = await asyncio.gather(*(one.write(two, "once", client) for _ in range(5)))
    assert {(answer.status, answer.body["seq"]) for answer in answers} == {(201, 3)}
    assert len(world.sent(talk)) == 3
    # Also when it was the first message, which may not be followed by another.
    three, client = world.person(), str(uuid.uuid4())
    assert (await one.write(three, "hi", client)).body == (
        await one.write(three, "hi", client)
    ).body


async def test_many_at_once_are_numbered_without_gaps(world: World) -> None:
    one, two, talk = await world.friends()
    answers = await asyncio.gather(*(p.write(q) for p, q in [(one, two), (two, one)] * 20))
    assert {answer.status for answer in answers} == {201}
    found = await one.messages(talk, "?limit=100")
    assert [message["seq"] for message in found] == list(range(1, 43))


async def test_who_cannot_be_written_to(world: World) -> None:
    one, two, talk = await world.friends()
    stranger = world.person()
    assert (await one.write(one)).body["code"] == "not_allowed"
    world.profile.blocked.add(frozenset({one.id, two.id}))
    for person, other in ((one, two), (two, one)):
        refused = await person.write(other)
        assert (refused.status, refused.body["code"]) == (409, "not_allowed")
    world.profile.hidden.add(stranger.id)
    assert (await one.write(stranger)).status == 404
    unknown = world.person()
    del world.profile.owners[unknown.id]
    assert (await one.write(unknown)).status == 404
    two.id = one.id  # somebody else's profile
    assert (await two.write(stranger)).status == 403
    assert len(world.sent(talk)) == 2


async def test_nothing_happens_while_profile_is_down(world: World) -> None:
    one, two, talk = await world.friends()
    world.profile.is_down = True
    assert (await one.write(two)).status == 503
    for path in ("/v1/conversations", f"/v1/conversations/{talk}/messages"):
        assert (await one.ask("GET", path)).status == 503
    world.profile.is_down = False
    assert len(await one.messages(talk)) == 2


@pytest.mark.parametrize("body", ["", " \n ", "x" * 4001, "a\0b"])
async def test_bad_text(world: World, body: str) -> None:
    assert (await world.person().write(world.person(), body)).status == 400


async def test_any_other_text(world: World) -> None:
    one, two, talk = await world.friends()
    body = "<script>alert(1)</script> 🥁 ドラム \u202e'; DROP TABLE messages; --"
    await one.write(two, body)
    assert (await two.messages(talk))[-1]["body"] == body
    assert (await one.write(two, "🥁" * 4000)).status == 201


async def test_outsiders_and_visitors(world: World) -> None:
    _, _, talk = await world.friends()
    stranger = world.person()
    path = f"/v1/conversations/{talk}"
    assert (await stranger.ask("GET", f"{path}/messages")).status == 404
    assert (await stranger.ask("PUT", f"{path}/read", {"seq": 1})).status == 404
    assert (await stranger.ask("DELETE", f"{path}/messages/1")).status == 404
    assert (await stranger.ask("POST", f"{path}/accept")).status == 404
    assert (await ask(world.port, "/v1/conversations")).status == 401
    cookie = {"Cookie": f"access_token={token()}", "X-Acting-Profile-Id": stranger.id}
    assert (await ask(world.port, "/v1/messages", method="POST", headers=cookie)).status == 403


# --- Limits ---


async def test_thirty_messages_a_minute(world: World) -> None:
    one, two, _ = await world.friends()
    answers = await asyncio.gather(*(one.write(two) for _ in range(35)))
    assert sum(answer.status == 201 for answer in answers) == 29  # one was sent before
    assert {answer.body["code"] for answer in answers if answer.status != 201} == {"rate_limited"}
    assert (await two.write(one)).status == 201, "the other side is not affected"
    world.db.run(
        "UPDATE sending SET minute_at = now() - interval '61 seconds' WHERE user_id = %s", one.user
    )
    assert (await one.write(two)).status == 201


async def test_twenty_new_people_a_day(world: World) -> None:
    one, friend, _ = await world.friends()  # the first of the twenty
    for _ in range(19):
        assert (await one.write(world.person())).status == 201
    world.db.run("UPDATE sending SET messages = 0 WHERE user_id = %s", one.user)
    other = world.person()
    assert (await one.write(other)).status == 429
    assert await other.box("requests") == []
    assert (await one.write(friend)).status == 201
    world.db.run("UPDATE sending SET day_at = now() - interval '25 hours'")
    assert (await one.write(other)).status == 201


async def test_old_counts_are_deleted(world: World) -> None:
    one, two, _ = await world.friends()
    world.db.run(
        """UPDATE sending SET minute_at = now() - interval '2 days',
                              day_at = now() - interval '2 days' WHERE user_id = %s""",
        one.user,
    )
    world.db.run(CLEAN)
    left = world.db.rows(
        "SELECT user_id::text FROM sending WHERE user_id::text = ANY(%s)", [one.user, two.user]
    )
    assert left == [(two.user,)]


# --- Reading ---


async def test_scrolling_back_and_catching_up(world: World) -> None:
    one, two, talk = await world.friends()
    for _ in range(5):
        await one.write(two)

    async def seqs(query: str) -> tuple[list[int], bool]:
        body = (await two.ask("GET", f"/v1/conversations/{talk}/messages{query}")).body
        return [message["seq"] for message in body["items"]], body["has_more"]

    assert await seqs("") == ([1, 2, 3, 4, 5, 6, 7], False)
    assert await seqs("?limit=3") == ([5, 6, 7], True)
    assert await seqs("?limit=3&before_seq=5") == ([2, 3, 4], True)
    assert await seqs("?limit=3&before_seq=2") == ([1], False)
    assert await seqs("?after_seq=4&limit=2") == ([5, 6], True)
    assert await seqs("?after_seq=7") == ([], False)
    both = await two.ask("GET", f"/v1/conversations/{talk}/messages?after_seq=1&before_seq=3")
    assert both.status == 400


async def test_pages_of_the_inbox(world: World) -> None:
    me = world.person()
    others = [world.person() for _ in range(5)]
    for other in others:
        await me.write(other)
    found, cursor = [], ""
    while True:
        page = (await me.ask("GET", f"/v1/conversations?limit=2{cursor}")).body
        found += [item["other_profile"]["id"] for item in page["items"]]
        if not page["next_cursor"]:
            break
        cursor = f"&cursor={page['next_cursor']}"
    assert found == [other.id for other in reversed(others)]
    assert (await me.ask("GET", "/v1/conversations?cursor=x")).status == 400


async def test_each_admin_has_their_own_place(world: World) -> None:
    fan, band = world.person(), world.person("band")
    second = world.admin_of(band)
    talk = (await fan.write(band)).body["conversation_id"]
    await band.write(fan, "hi from one of us")
    await fan.write(band)
    path = f"/v1/conversations/{talk}/read"
    unread = [(await admin.box())[0]["unread_count"] for admin in (band, second)]
    assert unread == [1, 3]
    assert [m["sent_by_me"] for m in await second.messages(talk)] == [False] * 3
    assert [m["sent_by_me"] for m in await band.messages(talk)] == [False, True, False]

    def announced() -> list[str]:
        return [
            event.conversation_read.user_id
            for event in world.events(talk)
            if event.HasField("conversation_read")
        ]

    read = [band.user, fan.user]
    assert announced() == read, "answering is reading"
    # Only part of it: the alert must stay.
    assert (await second.ask("PUT", path, {"seq": 2})).status == 204
    assert announced() == read
    assert (await second.ask("PUT", path, {"seq": 99})).status == 204
    assert (await second.ask("PUT", path, {"seq": 1})).status == 204  # never backwards
    assert (await second.box())[0]["unread_count"] == 0
    assert announced() == [*read, second.user]
    assert (await band.box())[0]["unread_count"] == 1


# --- Deleting ---


async def test_deleting_a_message(world: World) -> None:
    fan, band = world.person(), world.person("band")
    second = world.admin_of(band)
    talk = (await fan.write(band)).body["conversation_id"]
    await band.write(fan, "a mistake")
    path = f"/v1/conversations/{talk}/messages/2"
    assert (await fan.ask("DELETE", path)).status == 403
    for _ in range(2):
        assert (await second.ask("DELETE", path)).status == 204
    shown = (await fan.messages(talk))[-1]
    assert (shown["seq"], shown["body"], shown["deleted"]) == (2, "", True)
    assert (await fan.ask("DELETE", f"/v1/conversations/{talk}/messages/9")).status == 404


async def test_a_deleted_profile_leaves_no_text(world: World) -> None:
    one, two, talk = await world.friends()
    await one.write(two, "my secret")
    for _ in range(2):  # the event may come twice
        await world.hear(status_changed(one.id, "deleted", 5))
    world.profile.hidden.add(one.id)
    bodies = [message["body"] for message in await two.messages(talk)]
    assert bodies == ["", "hello", ""]
    (shown,) = await two.box()
    assert shown["other_profile"] is None
    # Even if Profile's permission was given a moment before.
    world.profile.hidden.clear()
    assert (await one.write(two)).status == 403
    assert (await two.write(one)).status == 404


async def test_hiding_a_profile_deletes_nothing(world: World) -> None:
    one, two, talk = await world.friends()
    await world.hear(status_changed(one.id, "hidden", 5))
    assert [message["body"] for message in await two.messages(talk)] == ["hello", "hello"]


async def test_the_text_goes_nowhere_else(world: World, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    logging.getLogger("frikkinwave_service").setLevel(logging.DEBUG)
    one, two, talk = await world.friends()
    private = "do not tell anyone"
    async with one.tab() as mine, two.tab(port=world.other_port) as theirs:
        await mine.say(talk, private)
        await theirs.wait("message")
        world.profile.is_down = True
        await mine.say(talk, private)
        await mine.wait("error")
        world.profile.is_down = False
        await mine.say(talk, private, surplus=private)  # refused
        await mine.wait("error", 2)
    await one.write(two, private + "\0")
    # The test's own client writes down its frames.
    ours = [record for record in caplog.records if record.name != "websockets.client"]
    assert private not in str([(record.getMessage(), record.__dict__) for record in ours])
    payloads = world.db.rows("SELECT payload FROM outbox_events")
    assert not any(private.encode() in bytes(row[0]) for row in payloads)


async def test_whether_somebody_is_online(world: World) -> None:
    one, two, _ = await world.friends()
    fan = world.person()
    await fan.write(two)

    async def seen(person: object) -> bool:
        (shown,) = await person.box()  # type: ignore[attr-defined]
        return bool(shown["other_is_online"])

    assert not await seen(one)
    async with two.tab(port=world.other_port):
        assert await seen(one)
        assert not await seen(fan), "two has not answered them"

    async def is_gone() -> bool:
        return not await seen(one)

    await until(is_gone, within=5)
    world.redis.shut()
    assert not await seen(one)
