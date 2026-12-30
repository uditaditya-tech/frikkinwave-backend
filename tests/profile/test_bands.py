"""Membership and requests, including everything two people can do at once."""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from profile_service import members

from tests.profile.conftest import World

pytestmark = pytest.mark.anyio


async def test_leaving_and_removing(world: World) -> None:
    founder, second, third = [await world.musician() for _ in range(3)]
    band = await world.band(founder, second, third)
    path = f"/v1/bands/{band}/members"
    assert (await second.ask("DELETE", f"{path}/{third.musician}")).status == 403
    assert (
        await second.ask("PATCH", f"{path}/{second.musician}", {"is_admin": True})
    ).status == 403
    last = await founder.ask("PATCH", f"{path}/{founder.musician}", {"is_admin": False})
    assert (last.status, last.code) == (409, "last_admin")

    assert (await founder.ask("DELETE", f"{path}/{third.musician}")).status == 204
    assert (await founder.ask("DELETE", f"{path}/{third.musician}")).status == 404
    assert (await founder.ask("DELETE", f"{path}/{founder.musician}")).status == 204
    # The longest-serving member takes over.
    assert await world.members(band) == [(second.musician, True)]
    facts = [e for e in world.events(band) if e.WhichOneof("payload") == "member_left"]
    assert [e.member_left.reason for e in facts] == [2, 1]  # removed, then left

    waiting = (await second.request(band, "invite", third.musician)).body["id"]
    assert (await second.ask("DELETE", f"{path}/{second.musician}")).status == 204
    assert (await world.visitor.get(f"/v1/profiles/{band}"))["status"] == "inactive"
    # Nobody is left to join, so the invite is gone too.
    assert (await third.answer(third.musician, waiting)).code == "not_pending"
    assert (
        await third.request(third.musician, "join_request", band)
    ).code == "join_requests_closed"
    assert world.facts(band)[-3:] == [
        "member_left",
        "profile_status_changed",
        "membership_request_closed",
    ]


async def test_what_a_member_plays(world: World) -> None:
    founder, player = await world.musician(), await world.musician()
    band = await world.band(founder, player)
    ids = [item["id"] for item in (await world.visitor.get("/v1/instruments"))["items"][:2]]
    path = f"/v1/bands/{band}/members/{player.musician}"
    changed = await player.ask("PATCH", path, {"instrument_ids": ids})
    assert {item["id"] for item in changed.body["instruments"]} == set(ids)
    assert (await founder.ask("PATCH", path, {"instrument_ids": []})).body["instruments"] == []
    assert (await player.ask("PATCH", path, {"instrument_ids": [band]})).status == 400


async def test_every_admin_leaving_at_once_leaves_a_band_in_order(world: World) -> None:
    for _ in range(8):
        people = [await world.musician() for _ in range(4)]
        band = await world.band(*people, admins=3)
        leavers = people[:3]
        replies = await asyncio.gather(
            *(p.ask("DELETE", f"/v1/bands/{band}/members/{p.musician}") for p in leavers)
        )
        assert [reply.status for reply in replies] == [204] * 3
        assert await world.members(band) == [(people[3].musician, True)]
        world.events(band)  # checks that no version is missing or repeated

        pair = [await world.musician() for _ in range(2)]
        band = await world.band(*pair, admins=2)
        await asyncio.gather(
            *(p.ask("DELETE", f"/v1/bands/{band}/members/{p.musician}") for p in pair)
        )
        assert (await world.visitor.get(f"/v1/profiles/{band}"))["status"] == "inactive"


async def test_demoting_each_other_at_once_keeps_one_admin(world: World) -> None:
    for _ in range(10):
        one, two = await world.musician(), await world.musician()
        band = await world.band(one, two, admins=2)
        path = f"/v1/bands/{band}/members"
        await asyncio.gather(
            one.ask("PATCH", f"{path}/{two.musician}", {"is_admin": False}),
            two.ask("PATCH", f"{path}/{one.musician}", {"is_admin": False}),
        )
        assert sum(is_admin for _, is_admin in await world.members(band)) == 1


async def test_a_removed_admin_changes_nothing_more(world: World) -> None:
    """Whatever an admin sends while being removed either happened before, or is refused."""
    for _ in range(8):
        boss, removed, friend = [await world.musician() for _ in range(3)]
        band = await world.band(boss, removed, admins=2)
        version = (await world.visitor.get(f"/v1/profiles/{band}"))["version"]
        replies = await asyncio.gather(
            boss.ask("DELETE", f"/v1/bands/{band}/members/{removed.musician}"),
            removed.ask("PATCH", f"/v1/profiles/{band}", {"version": version, "bio": "hacked"}),
            removed.request(band, "invite", friend.musician),
        )
        assert replies[0].status == 204
        events = world.events(band)
        gone = [e.WhichOneof("payload") for e in events].index("member_left")
        late = [e for e in events[gone + 1 :] if e.metadata.actor_user_id == str(removed.user)]
        assert late == []


async def test_an_invite_and_a_request_that_cross_make_one_membership(world: World) -> None:
    for _ in range(10):
        admin, player = await world.musician(), await world.musician()
        band = await world.band(admin)
        replies = await asyncio.gather(
            admin.request(band, "invite", player.musician),
            player.request(player.musician, "join_request", band),
        )
        assert sorted(reply.status for reply in replies) == [200, 201]
        assert (await world.members(band))[1:] == [(player.musician, False)]
        assert world.facts(band).count("member_joined") == 2  # the founder and the player


async def test_one_request_answered_twice_at_once_counts_once(world: World) -> None:
    for _ in range(8):
        one, two, player = [await world.musician() for _ in range(3)]
        band = await world.band(one, two, admins=2)
        asked = (await player.request(player.musician, "join_request", band)).body["id"]
        replies = await asyncio.gather(
            one.answer(band, asked, "accept"),
            two.answer(band, asked, "reject"),
            player.answer(player.musician, asked, "withdraw"),
        )
        assert sorted(reply.status for reply in replies) == [200, 409, 409]
        assert world.facts(band).count("membership_request_closed") == 2  # one was for `two`


async def test_who_may_ask_and_answer(world: World) -> None:
    admin, member, player, stranger = [await world.musician() for _ in range(4)]
    band = await world.band(admin, member)
    assert (await member.request(band, "invite", player.musician)).status == 403
    assert (await admin.request(admin.musician, "invite", player.musician)).status == 400
    assert (await admin.request(band, "invite", band)).status == 400
    venue = (await stranger.create("venue"))["id"]
    assert (await admin.request(band, "invite", venue)).status == 404
    assert (await admin.request(band, "invite", member.musician)).code == "already_member"

    invite = (await admin.request(band, "invite", player.musician)).body["id"]
    assert (await admin.request(band, "invite", player.musician)).code == "already_pending"
    # Requests are private: anyone else is told there is nothing here.
    assert (await stranger.answer(stranger.musician, invite)).status == 404
    assert (await stranger.answer(player.musician, invite)).status == 404
    assert (await admin.answer(band, invite)).status == 404  # cannot accept their own invite
    assert (await player.answer(player.musician, invite, "withdraw")).status == 404

    box = await player.get("/v1/membership-requests?box=incoming", acting=player.musician)
    assert [item["id"] for item in box["items"]] == [invite]
    sent = await admin.get("/v1/membership-requests?box=outgoing&status=pending", acting=band)
    assert [item["id"] for item in sent["items"]] == [invite]
    hidden = await stranger.ask("GET", "/v1/membership-requests?box=incoming", acting=band)
    assert hidden.status == 403
    assert (await player.ask("GET", "/v1/membership-requests?box=incoming")).status == 400

    assert (await admin.answer(band, invite, "withdraw")).body["status"] == "withdrawn"
    assert (await player.answer(player.musician, invite)).code == "not_pending"


async def test_a_rejected_musician_waits_but_may_still_be_invited(world: World) -> None:
    admin, player = await world.musician(), await world.musician()
    band = await world.band(admin)
    asked = (await player.request(player.musician, "join_request", band)).body["id"]
    assert (await admin.answer(band, asked, "reject")).body["status"] == "rejected"
    assert (await player.request(player.musician, "join_request", band)).code == "rejected_recently"
    assert (await admin.request(band, "invite", player.musician)).status == 201
    # Asking now accepts that invite, although the wait is not over.
    assert (await player.request(player.musician, "join_request", band)).status == 200


async def test_a_band_can_stop_taking_requests(world: World) -> None:
    admin, player = await world.musician(), await world.musician()
    band = await world.band(admin)
    version = (await admin.get(f"/v1/profiles/{band}"))["version"]
    closed = {"version": version, "band": {"accepts_join_requests": False}}
    assert (await admin.ask("PATCH", f"/v1/profiles/{band}", closed)).status == 200
    refused = await player.request(player.musician, "join_request", band)
    assert (refused.status, refused.code) == (409, "join_requests_closed")


async def test_a_request_expires_after_30_days(world: World) -> None:
    admin, player = await world.musician(), await world.musician()
    band = await world.band(admin)
    invite = (await admin.request(band, "invite", player.musician)).body["id"]
    world.db.run("UPDATE membership_requests SET expires_at = now() WHERE id = %s", invite)
    path = "/v1/membership-requests?box=incoming"
    shown = await player.get(path, acting=player.musician)
    assert shown["items"][0]["status"] == "expired"
    pending = await player.get(f"{path}&status=pending", acting=player.musician)
    assert pending["items"] == []
    assert (await player.answer(player.musician, invite)).code == "not_pending"
    # That attempt also closed the row, although it was refused.
    closed = world.events(band)[-1].membership_request_closed
    assert (closed.request_id, closed.status) == (invite, 5)

    again = (await admin.request(band, "invite", player.musician)).body["id"]
    world.db.run("UPDATE membership_requests SET expires_at = now() WHERE id = %s", again)
    # An old one does not block a new one.
    assert (await player.request(player.musician, "join_request", band)).status == 201


async def test_past_members_agree_before_they_are_shown(world: World) -> None:
    admin, veteran = await world.musician(), await world.musician()
    band = await world.band(admin)
    stay = {"past_joined_on": "2015-01-01", "past_left_on": "2018-06-30"}
    for wrong in (
        {},
        {"past_joined_on": "2015-01-01"},
        {"past_joined_on": "2018-06-30", "past_left_on": "2015-01-01"},
        stay | {"past_left_on": (datetime.now(UTC) + timedelta(days=2)).date().isoformat()},
    ):
        assert (await admin.request(band, "past_member", veteran.musician, **wrong)).status == 400
    asked = (await admin.request(band, "past_member", veteran.musician, **stay)).body["id"]
    assert await world.members(band, "past") == []
    done = await veteran.answer(veteran.musician, asked)
    assert done.body["past_left_on"] == "2018-06-30"

    path = f"/v1/bands/{band}/members?state=past"
    assert (await world.visitor.get(path))["items"] == []  # the band has not chosen to show them
    assert len((await admin.get(path))["items"]) == 1
    version = (await admin.get(f"/v1/profiles/{band}"))["version"]
    show = {"version": version, "band": {"show_past_members": True}}
    await admin.ask("PATCH", f"/v1/profiles/{band}", show)
    (past,) = (await world.visitor.get(path))["items"]
    assert (past["joined_at"][:10], past["left_at"][:10]) == ("2015-01-01", "2018-06-30")
    assert "past_member_listed" in world.facts(band)
    assert await world.members(band) == [(admin.musician, True)]  # not a member now


async def test_member_pages(world: World) -> None:
    people = [await world.musician() for _ in range(5)]
    band = await world.band(*people)
    found, cursor = [], ""
    while True:
        page = await world.visitor.get(f"/v1/bands/{band}/members?limit=2{cursor}")
        found += [item["musician"]["id"] for item in page["items"]]
        if page["next_cursor"] is None:
            break
        cursor = f"&cursor={page['next_cursor']}"
    assert found == [person.musician for person in people]


async def test_blocking(world: World) -> None:
    admin, player = await world.musician(), await world.musician()
    band = await world.band(admin)
    invite = (await admin.request(band, "invite", player.musician)).body["id"]
    for _ in range(2):  # repeating is harmless
        blocked = await player.ask("PUT", f"/v1/blocks/{band}", acting=player.musician)
        assert blocked.status == 204
    assert world.facts(player.musician) == ["profile_created", "profile_blocked"]
    assert (await player.answer(player.musician, invite)).code == "not_pending"
    # Neither side can ask, and the answer does not mention a block.
    refused = await admin.request(band, "invite", player.musician)
    assert (refused.status, refused.code) == (409, "not_allowed")
    assert "block" not in str(refused.body).lower()
    assert (await player.request(player.musician, "join_request", band)).code == "not_allowed"

    listed = await player.get("/v1/blocks", acting=player.musician)
    assert [item["id"] for item in listed["items"]] == [band]
    assert (await admin.ask("GET", "/v1/blocks", acting=player.musician)).status == 403
    itself = await player.ask("PUT", f"/v1/blocks/{player.musician}", acting=player.musician)
    assert itself.status == 400
    for _ in range(2):
        path = f"/v1/blocks/{band}"
        assert (await player.ask("DELETE", path, acting=player.musician)).status == 204
    assert (await admin.request(band, "invite", player.musician)).status == 201


async def test_a_block_and_an_invite_at_once_leave_nothing_pending(world: World) -> None:
    for _ in range(10):
        admin, player = await world.musician(), await world.musician()
        band = await world.band(admin)
        await asyncio.gather(
            admin.request(band, "invite", player.musician),
            player.ask("PUT", f"/v1/blocks/{band}", acting=player.musician),
        )
        pending = (
            "SELECT count(*) FROM membership_requests WHERE band_id = %s AND status = 'pending'"
        )
        assert world.db.value(pending, band) == 0


async def test_nothing_an_admin_sends_during_their_removal_succeeds(world: World) -> None:
    """The removal is not saved yet when they send it, so they still look like an admin."""
    boss, removed, friend, asker = [await world.musician() for _ in range(4)]
    band = await world.band(boss, removed, friend, admins=2)
    asked = (await asker.request(asker.musician, "join_request", band)).body["id"]
    version = (await world.visitor.get(f"/v1/profiles/{band}"))["version"]
    members_path = f"/v1/bands/{band}/members/{friend.musician}"
    async with world.database.transaction() as conn:
        await members.end_by_user(conn, boss.user, UUID(band), UUID(removed.musician))
        sent = [
            asyncio.create_task(action)
            for action in (
                removed.ask("PATCH", f"/v1/profiles/{band}", {"version": version, "bio": "x"}),
                removed.ask("PATCH", members_path, {"is_admin": True}),
                removed.ask("DELETE", members_path),
                removed.request(band, "invite", asker.musician),
                removed.answer(band, asked),
                removed.ask("PUT", f"/v1/blocks/{asker.musician}", acting=band),
            )
        ]
        await asyncio.wait(sent, timeout=0.5)
        assert not any(task.done() for task in sent)  # each waits for the removal
    assert [(await task).status for task in sent] == [403, 403, 403, 403, 404, 403]
