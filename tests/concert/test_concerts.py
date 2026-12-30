import asyncio
import uuid
from typing import Any

import pytest
from concert_service import api, concerts
from concert_service.access import enter
from concert_service.models import CreateConcert
from frikkinwave.common.v1.types_pb2 import ProfileStatus
from frikkinwave.events.v1.concert_pb2 import PerformerRemovedBy
from frikkinwave_service.http import Problem

from tests.concert.conftest import CONTRACT, Person, World, in_hours
from tests.fake_profile import status_changed
from tests.service.test_tokens import Auth, verifier

pytestmark = pytest.mark.anyio
BY = PerformerRemovedBy


async def test_every_endpoint_in_the_contract_exists(world: World) -> None:
    app = api.create(world.database, verifier(Auth()), None)  # type: ignore[arg-type]
    assert CONTRACT.missing_or_extra(app) == set()


async def test_announcing_a_concert(world: World) -> None:
    venue, one, two = world.venue(), world.band(), world.band()
    concert = await venue.concert(two, one, description=" Doors at six ", share_to_feed=False)
    assert concert["performer_band_ids"] == [two.id, one.id]
    assert (concert["status"], concert["description"]) == ("scheduled", "Doors at six")
    assert await world.visitor.get(f"/v1/concerts/{concert['id']}") == concert
    (event,) = world.events(concert)
    assert event.metadata.actor_user_id == str(venue.user)
    told = event.concert_created
    assert (told.share_to_feed, told.concert.time_zone) == (False, "Asia/Kolkata")
    assert list(told.concert.performer_band_ids) == [two.id, one.id]


async def test_a_retry_announces_it_once(world: World) -> None:
    venue, band = world.venue(), world.band()
    request = str(uuid.uuid4())
    answers = await asyncio.gather(
        *(venue.announce(band, client_request_id=request) for _ in range(5))
    )
    assert {answer.status for answer in answers} == {201}
    assert len({answer.body["id"] for answer in answers}) == 1
    assert world.facts(answers[0].body) == ["concert_created"]
    # A band that has blocked the venue since then does not turn a retry into an error.
    world.profile.blocked.add(frozenset({venue.id, band.id}))
    again = await venue.announce(band, client_request_id=request)
    assert (again.status, again.body["id"]) == (201, answers[0].body["id"])


async def test_only_the_venues_creator_announces(world: World) -> None:
    venue, band = world.venue(), world.band()
    assert (await band.announce()).status == 403  # not a venue
    assert (await Person(world, band.user, venue.id).announce()).status == 403
    assert (await world.visitor.announce()).status == 401
    concert = await venue.concert(band)
    for other in (world.venue(), band):
        assert (await other.change(concert, title="Mine")).status == 403
        assert (await other.cancel(concert)).status == 403
    world.profile.is_down = True
    assert (await venue.announce()).status == 503
    assert (await venue.change(concert, title="Later")).status == 503
    assert (await band.withdraw(concert)) == 503


@pytest.mark.parametrize(
    "wrong",
    [
        {"starts_at": in_hours(-1)},
        {"starts_at": in_hours(24 * 365 * 6)},
        {"starts_at": "2027-06-01T19:00:00"},  # which 7pm?
        {"starts_at": 1900000000},
        {"starts_at": "1900000000"},
        {"time_zone": "Asia/Atlantis"},
        {"time_zone": "../../etc/passwd"},
        {"title": "  "},
        {"title": "a\0b"},
        {"performer_band_ids": ["00000000-0000-4000-8000-000000000001"] * 2},
        {"performer_band_ids": [str(uuid.UUID(int=n)) for n in range(51)]},
        {"status": "cancelled"},
    ],
)
async def test_what_is_refused(world: World, wrong: dict[str, object]) -> None:
    venue = world.venue()
    assert (await venue.announce(**wrong)).status == 400
    concert = await venue.concert()
    assert (await venue.change(concert, **wrong)).status == 400
    assert (await venue.change(concert)).status == 400


async def test_only_real_and_willing_bands_are_added(world: World) -> None:
    venue, good = world.venue(), world.band()
    blocked, inactive, unknown = world.band(), world.band(), Person(world, None, str(uuid.uuid4()))
    world.profile.blocked.add(frozenset({blocked.id, venue.id}))
    world.profile.statuses[inactive.id] = ProfileStatus.PROFILE_STATUS_INACTIVE
    concert = await venue.concert(good)
    for bad in (blocked, inactive, unknown, world.person("musician"), world.venue()):
        answer = await venue.announce(good, bad)
        assert (answer.status, answer.body["code"]) == (409, "band_not_allowed")
        answer = await venue.change(concert, performer_band_ids=[good.id, bad.id])
        assert (answer.status, answer.body["code"]) == (409, "band_not_allowed")
        assert bad.id not in str(answer.body)
    # A block after the announcement changes nothing. The band can withdraw.
    world.profile.blocked.add(frozenset({good.id, venue.id}))
    assert (await venue.change(concert, title="Still on")).status == 200
    assert (
        await venue.change(concert | {"version": 2}, performer_band_ids=[good.id])
    ).status == 200


async def test_changing_a_concert(world: World) -> None:
    venue, stays, goes, comes = world.venue(), world.band(), world.band(), world.band()
    concert = await venue.concert(stays, goes)
    later = in_hours(96)
    answer = await venue.change(
        concert, starts_at=later, performer_band_ids=[comes.id, stays.id], title="Moved"
    )
    assert (answer.status, answer.body["version"]) == (200, 2)
    assert answer.body["performer_band_ids"] == [comes.id, stays.id]
    event = world.events(concert)[-1].concert_updated
    assert event.previous_starts_at.ToJsonString()[:19] == concert["starts_at"][:19]
    assert event.previous_title == concert["title"]
    assert list(event.added_band_ids) == [comes.id]
    assert [(r.band_id, r.removed_by) for r in event.removed_performers] == [
        (goes.id, BY.PERFORMER_REMOVED_BY_VENUE)
    ]
    # Only an old copy: refused. Nothing new: no event.
    old = await venue.change(concert, title="Old copy")
    assert (old.status, old.body["code"]) == (409, "version_conflict")
    same = await venue.change(
        answer.body, title="Moved", starts_at=later, performer_band_ids=[comes.id, stays.id]
    )
    assert same.body == answer.body
    assert len(world.events(concert)) == 2
    text = await venue.change(answer.body, description="New")
    assert not world.events(concert)[-1].concert_updated.HasField("previous_starts_at")
    assert not world.events(concert)[-1].concert_updated.previous_title
    # Only the order. And the venue may change its mind about a band it removed.
    turned = await venue.change(text.body, performer_band_ids=[stays.id, comes.id, goes.id])
    assert turned.body["performer_band_ids"] == [stays.id, comes.id, goes.id]
    assert list(world.events(concert)[-1].concert_updated.added_band_ids) == [goes.id]


async def test_a_band_withdraws_for_good(world: World) -> None:
    venue, band, other = world.venue(), world.band(), world.band()
    concert = await venue.concert(band, other)
    assert [await band.withdraw(concert) for _ in range(2)] == [204, 204]
    assert await world.band().withdraw(concert) == 404
    assert await venue.withdraw(concert) == 403
    now = await venue.get(f"/v1/concerts/{concert['id']}")
    assert (now["performer_band_ids"], now["version"]) == ([other.id], 2)
    (removal,) = world.events(concert)[-1].concert_updated.removed_performers
    assert (removal.band_id, removal.removed_by) == (band.id, BY.PERFORMER_REMOVED_BY_BAND)
    answer = await venue.change(now, performer_band_ids=[other.id, band.id])
    assert (answer.status, answer.body["code"]) == (409, "band_withdrew")
    # The same for a band the venue had just removed itself.
    now = (await venue.change(now, performer_band_ids=[])).body
    assert await other.withdraw(concert) == 204
    assert (await venue.change(now, performer_band_ids=[other.id])).status == 409


async def test_withdrawing_while_the_venue_saves_an_old_line_up(world: World) -> None:
    for _ in range(10):
        venue, band, other = world.venue(), world.band(), world.band()
        concert = await venue.concert(band)
        saved, withdrawn = await asyncio.gather(
            venue.change(concert, performer_band_ids=[band.id, other.id]), band.withdraw(concert)
        )
        assert withdrawn == 204
        assert saved.status in {200, 409}
        now = await venue.get(f"/v1/concerts/{concert['id']}")
        assert band.id not in now["performer_band_ids"]
        assert len(world.events(concert)) == now["version"]


async def test_two_changes_at_once(world: World) -> None:
    venue = world.venue()
    concert = await venue.concert()
    answers = await asyncio.gather(
        *(venue.change(concert, title=f"Number {number}") for number in range(6))
    )
    assert sorted(answer.status for answer in answers) == [200] + [409] * 5
    assert len(world.events(concert)) == 2


async def test_cancelling(world: World) -> None:
    venue, band = world.venue(), world.band()
    concert = await venue.concert(band)
    answers = [await venue.cancel(concert) for _ in range(2)]
    assert [answer.body["status"] for answer in answers] == ["cancelled"] * 2
    assert world.facts(concert) == ["concert_created", "concert_cancelled"]
    refused = await venue.change(answers[1].body, title="Back again")
    assert (refused.status, refused.body["code"]) == (409, "not_editable")
    assert await band.withdraw(concert) == 409
    assert (await world.visitor.get(f"/v1/concerts/{concert['id']}"))["status"] == "cancelled"
    assert (await venue.cancel({"id": str(uuid.uuid4())})).status == 404


async def test_a_concert_that_has_started_is_history(world: World) -> None:
    venue, band = world.venue(), world.band()
    concert = await venue.concert(band)
    world.begin(concert)
    assert (await venue.change(concert, title="Late")).body["code"] == "not_editable"
    assert (await venue.cancel(concert)).status == 409
    assert await band.withdraw(concert) == 409
    assert world.facts(concert) == ["concert_created"]


async def test_lists(world: World) -> None:
    venue, band = world.venue(), world.band()
    made = [await venue.concert(band, starts_at=in_hours(hours)) for hours in (90, 50, 70, 60, 80)]
    await venue.cancel(made[4])
    await world.venue().concert(world.band())
    for past in made[:2]:
        world.begin(past)
    world.db.run(
        "UPDATE concerts SET starts_at = starts_at - interval '1 day' WHERE id = %s", made[0]["id"]
    )

    async def read(when: str, by: str) -> list[str]:
        seen: list[str] = []
        cursor = ""
        while True:
            page = await world.visitor.get(f"/v1/concerts?{by}&when={when}&limit=1{cursor}")
            seen += [item["id"] for item in page["items"]]
            if page["next_cursor"] is None:
                return seen
            cursor = f"&cursor={page['next_cursor']}"

    for by in (f"venue_id={venue.id}", f"band_id={band.id}"):
        assert await read("upcoming", by) == [made[3]["id"], made[2]["id"]]
        assert await read("past", by) == [made[1]["id"], made[0]["id"]]
    await band.withdraw(made[2])
    assert await read("upcoming", f"band_id={band.id}") == [made[3]["id"]]
    for wrong in ("", f"?venue_id={venue.id}&band_id={band.id}", "?venue_id=x"):
        assert (await world.visitor.ask("GET", f"/v1/concerts{wrong}")).status == 400


# --- Hidden, deleted, and bands without members (decision 0024) ---


async def is_shown(world: World, concert: dict[str, Any]) -> bool:
    return (await world.visitor.ask("GET", f"/v1/concerts/{concert['id']}")).status == 200


async def test_hiding_a_venue_can_be_undone_completely(world: World) -> None:
    venue, band = world.venue(), world.band()
    concert = await venue.concert(band)
    await world.react(status_changed(venue.id, "hidden", 2))
    assert not await is_shown(world, concert)
    for by in (f"venue_id={venue.id}", f"band_id={band.id}"):
        assert (await world.visitor.get(f"/v1/concerts?{by}"))["items"] == []
    # Profile may still have said yes a moment ago.
    assert (await venue.announce()).status == 403
    await world.react(status_changed(venue.id, "active", 3))
    assert await venue.get(f"/v1/concerts/{concert['id']}") == concert
    assert world.facts(concert) == ["concert_created"]


async def test_a_hidden_band_keeps_its_place(world: World) -> None:
    venue, hidden, other = world.venue(), world.band(), world.band()
    concert = await venue.concert(hidden, other)
    await world.react(status_changed(hidden.id, "hidden", 2))
    shown = await venue.get(f"/v1/concerts/{concert['id']}")
    assert shown["performer_band_ids"] == [other.id]
    assert (await world.visitor.get(f"/v1/concerts?band_id={hidden.id}"))["items"] == []
    assert (await venue.announce(hidden)).status == 409
    # The venue saves what it sees.
    third = world.band()
    saved = await venue.change(shown, performer_band_ids=[other.id, third.id])
    assert saved.body["performer_band_ids"] == [other.id, third.id]
    assert not world.events(concert)[-1].concert_updated.removed_performers
    await world.react(status_changed(hidden.id, "active", 3))
    again = await venue.get(f"/v1/concerts/{concert['id']}")
    assert set(again["performer_band_ids"]) == {hidden.id, other.id, third.id}


async def test_deleting_a_venue(world: World) -> None:
    venue, band = world.venue(), world.band()
    past, future = [await venue.concert(band, description="Our words") for _ in range(2)]
    world.begin(past)
    await world.react(*[status_changed(venue.id, "deleted", 2)] * 2)
    assert world.facts(past) == ["concert_created"]
    assert world.facts(future) == ["concert_created", "concert_cancelled"]
    assert (await world.visitor.get(f"/v1/concerts/{future['id']}"))["status"] == "cancelled"
    # Part of the band's history, without what the venue wrote.
    (kept,) = (await world.visitor.get(f"/v1/concerts?band_id={band.id}&when=past"))["items"]
    assert (kept["id"], kept["description"]) == (past["id"], "")
    await world.react(status_changed(venue.id, "active", 3))
    assert (await venue.announce()).status == 403


@pytest.mark.parametrize("status", ["inactive", "deleted"])
async def test_a_band_that_is_gone_leaves_future_line_ups(world: World, status: str) -> None:
    venue, band, other = world.venue(), world.band(), world.band()
    past, future = [await venue.concert(band, other) for _ in range(2)]
    world.begin(past)
    await world.react(*[status_changed(band.id, status, 2)] * 2)
    now = await venue.get(f"/v1/concerts/{future['id']}")
    assert now["performer_band_ids"] == [other.id]
    assert world.facts(future) == ["concert_created", "concert_updated"]
    (removal,) = world.events(future)[-1].concert_updated.removed_performers
    assert removal.removed_by == BY.PERFORMER_REMOVED_BY_SYSTEM
    assert world.facts(past) == ["concert_created"]
    assert (await venue.announce(band)).status == 409


async def test_a_deletion_waits_for_a_concert_that_is_being_saved(world: World) -> None:
    """Otherwise it would find nothing to cancel, and the concert would stay forever."""
    venue, band = world.venue(), world.band()
    assert venue.user
    body = CreateConcert.model_validate(
        {
            "client_request_id": str(uuid.uuid4()),
            "title": "Too late",
            "starts_at": in_hours(48),
            "time_zone": "UTC",
            "performer_band_ids": [band.id],
            "share_to_feed": True,
        }
    )
    acting = uuid.UUID(venue.id)
    async with world.database.transaction() as conn:
        await enter(conn, acting, body.performer_band_ids)
        concert = await concerts.create(conn, venue.user, acting, body)
        gone = [
            asyncio.create_task(world.react(status_changed(who.id, "deleted", 2)))
            for who in (venue, band)
        ]
        await asyncio.wait(gone, timeout=0.5)
        assert not any(task.done() for task in gone)
    await asyncio.gather(*gone)
    assert (await world.visitor.get(f"/v1/concerts/{concert['id']}"))["status"] == "cancelled"
    async with world.database.transaction() as conn:
        with pytest.raises(Problem):
            await enter(conn, acting)


async def test_everything_at_once(world: World) -> None:
    """No deadlock, and the band is off every line-up at the end."""
    venue, band = world.venue(), world.band()
    made = [await venue.concert(band) for _ in range(6)]
    await asyncio.gather(
        *(venue.change(concert, title="New") for concert in made),
        *(band.withdraw(concert) for concert in made[:3]),
        *(venue.cancel(concert) for concert in made[4:]),
        world.react(status_changed(band.id, "deleted", 2)),
        world.react(status_changed(venue.id, "deleted", 2)),
    )
    for concert in made:
        now = await world.visitor.get(f"/v1/concerts/{concert['id']}")
        assert (now["status"], now["performer_band_ids"]) == ("cancelled", [])
