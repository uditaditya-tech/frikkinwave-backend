import asyncio
import uuid

import pytest
from opportunity_service import jams

from tests.fake_profile import blocked, status_changed
from tests.opportunity.conftest import World

pytestmark = pytest.mark.anyio


async def test_inviting_and_accepting(world: World) -> None:
    one, two, pad = world.musician(), world.musician(), world.person("jampad")
    sent = await one.invite(two, jampad_id=pad.id)
    assert (sent.status, sent.body["status"], sent.body["jampad_id"]) == (201, "pending", pad.id)
    assert await two.box("incoming") == await one.box("outgoing") == [sent.body]
    assert await one.box("incoming") == await two.box("outgoing") == []
    invite = sent.body["id"]
    for who, choice in ((one, "accept"), (two, "withdraw"), (world.musician(), "accept")):
        assert (await who.answer(invite, choice)).status == 404
    answers = await asyncio.gather(*(two.answer(invite, "accept") for _ in range(4)))
    assert sorted(answer.status for answer in answers) == [200, 409, 409, 409]
    assert (await one.box("outgoing"))[0]["status"] == "accepted"
    assert world.facts(invite) == ["jam_invite_sent", "jam_invite_accepted"]
    assert "Sunday" not in str(world.events(invite))
    assert (await one.invite(two)).status == 201


async def test_who_can_be_invited(world: World) -> None:
    one, two = world.musician(), world.musician()
    assert (await one.invite(one)).status == 400
    assert (await one.invite(world.band())).status == 404
    assert (await world.band().invite(two)).status == 403
    assert (await one.invite(two, invitee_profile_id=str(uuid.uuid4()))).status == 404
    assert (await one.invite(two, jampad_id=two.id)).status == 400
    world.profile.blocked.add(frozenset({one.id, two.id}))
    assert (await one.invite(two)).body["code"] == "not_allowed"


async def test_inviting_each_other_at_once(world: World) -> None:
    for _ in range(10):
        one, two = world.musician(), world.musician()
        answers = await asyncio.gather(one.invite(two), two.invite(one), one.invite(two))
        assert sorted(answer.status for answer in answers) == [201, 409, 409]


async def test_a_decline_stays_silent(world: World) -> None:
    """In every way the inviter could look: the two invites must stay the same."""
    one, declines, silent = world.musician(), world.musician(), world.musician()
    no, open_ = await one.invited(declines), await one.invited(silent)
    assert (await declines.answer(no, "reject")).body["status"] == "rejected"

    async def seen() -> list[tuple[str, str]]:
        looks = {item["id"]: item for item in await one.box("outgoing")}
        again = [await one.invite(other) for other in (declines, silent)]
        return [
            (str(looks[invite]["status"]), str(answer.body.get("code", "sent")))
            for invite, answer in zip((no, open_), again, strict=True)
        ]

    assert await seen() == [("pending", "already_pending")] * 2
    world.db.run(
        "UPDATE jam_invites SET expires_at = now() - interval '1 hour' WHERE inviter_id = %s",
        one.id,
    )
    for invite in (no, open_):
        assert (await one.answer(invite, "withdraw")).body["code"] == "not_pending"
    assert await seen() == [("expired", "sent")] * 2
    # The one who declined is free to ask in turn.
    three = world.musician()
    await three.answer(await one.invited(three), "reject")
    assert (await three.invite(one)).status == 201


async def test_taking_back_a_declined_invite(world: World) -> None:
    one, two = world.musician(), world.musician()
    invite = await one.invited(two)
    await two.answer(invite, "reject")
    for _ in range(2):
        assert (await one.answer(invite, "withdraw")).body["status"] == "withdrawn"
    assert (await one.box("outgoing"))[0]["status"] == "withdrawn"
    assert (await two.answer(invite, "accept")).status == 409


async def test_blocks_hiding_and_erasing(world: World) -> None:
    one, other, third = [world.musician() for _ in range(3)]
    cut, kept = await one.invited(other), await one.invited(third)
    await world.react(blocked(other.id, one.id))
    assert (await one.box("outgoing"))[1]["status"] == "cancelled"
    assert world.facts(cut) == ["jam_invite_sent", "jam_invite_ended"]
    assert (await other.invite(one)).body["code"] == "not_allowed"
    await world.react(status_changed(one.id, "hidden", 2))
    assert await third.box("incoming") == []
    assert (await third.answer(kept, "accept")).status == 404
    await world.react(status_changed(one.id, "active", 3))
    assert [item["status"] for item in await third.box("incoming")] == ["pending"]
    await world.react(status_changed(one.id, "deleted", 4))
    assert world.facts(kept)[-1] == "jam_invite_ended"
    left = "SELECT count(*) FROM jam_invites WHERE inviter_id = %s AND message <> ''"
    assert world.db.value(left, one.id) == 0


async def test_blocks_and_invites_at_once(world: World) -> None:
    """Whatever comes first, no open invite is left."""
    for _ in range(10):
        one, two = world.musician(), world.musician()
        sent, _ = await asyncio.gather(one.invite(two), world.react(blocked(two.id, one.id)))
        assert sent.status in {201, 409}
        left = "SELECT count(*) FROM jam_invites WHERE inviter_id = %s AND status = 'pending'"
        assert world.db.value(left, one.id) == 0


async def test_accepting_waits_for_an_invite_that_is_being_taken_back(world: World) -> None:
    one, two = world.musician(), world.musician()
    invite = await one.invited(two)
    assert one.user
    async with world.database.transaction() as conn:
        await jams.answer(conn, one.user, uuid.UUID(one.id), uuid.UUID(invite), "withdraw")
        accept = asyncio.create_task(two.answer(invite, "accept"))
        await asyncio.wait([accept], timeout=0.5)
        assert not accept.done()
    assert (await accept).body["code"] == "not_pending"
    assert world.facts(invite) == ["jam_invite_sent", "jam_invite_ended"]
