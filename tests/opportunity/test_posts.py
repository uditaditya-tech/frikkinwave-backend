import asyncio
import uuid

import pytest
from opportunity_service import api

from tests.fake_profile import status_changed
from tests.opportunity.conftest import CONTRACT, World, in_days
from tests.service.test_tokens import Auth, verifier

pytestmark = pytest.mark.anyio


async def test_every_endpoint_in_the_contract_exists(world: World) -> None:
    app = api.create(world.database, verifier(Auth()), None, None)  # type: ignore[arg-type]
    assert CONTRACT.missing_or_extra(app) == set()


async def test_bands_post_auditions_and_musicians_post_jams(world: World) -> None:
    band, musician, pad = world.band(), world.musician(), world.person("jampad")
    audition = await band.post(share_to_feed=False)
    jam = await musician.post(jampad_id=pad.id, description="Slow blues")
    shown = await world.visitor.get(f"/v1/opportunities/{jam}")
    assert (shown["type"], shown["jampad_id"], shown["state"]) == ("jam", pad.id, "open")
    (event,) = world.events(audition)
    assert event.opportunity_posted.share_to_feed is False
    assert event.opportunity_posted.opportunity.author_profile_id == band.id
    assert (await band.announce(type="jam")).status == 403
    assert (await musician.announce(type="audition")).status == 403
    assert (await world.person("venue").announce(type="jam")).status == 403
    assert (await world.visitor.announce(type="jam")).status == 401
    for wrong in (musician.id, str(uuid.uuid4())):
        assert (await musician.announce(jampad_id=wrong)).status == 400
    assert (await band.announce(jampad_id=pad.id)).status == 400
    world.profile.is_down = True
    assert (await band.announce()).status == 503


@pytest.mark.parametrize(
    "wrong",
    [
        {"closes_at": in_days(-1)},
        {"closes_at": in_days(91)},
        {"closes_at": "2027-01-31T10:00:00"},
        {"closes_at": 1900000000},
        {"title": ""},
        {"title": "x" * 121},
        {"description": "a\0"},
        {"version": "one"},
        {"type": "wedding"},
    ],
)
async def test_what_is_refused(world: World, wrong: dict[str, object]) -> None:
    band = world.band()
    assert (await band.announce(**wrong)).status == 400
    post = await band.post()
    changed = await band.ask("PATCH", f"/v1/opportunities/{post}", {"version": 1} | wrong)
    assert changed.status == 400


async def test_a_retry_posts_once(world: World) -> None:
    band, request = world.band(), str(uuid.uuid4())
    answers = await asyncio.gather(*(band.announce(client_request_id=request) for _ in range(5)))
    assert {answer.status for answer in answers} == {201}
    (post,) = {answer.body["id"] for answer in answers}
    assert world.facts(post) == ["opportunity_posted"]


async def test_changing_and_closing(world: World) -> None:
    band, stranger = world.band(), world.band()
    post = await band.post()
    path = f"/v1/opportunities/{post}"
    answers = await asyncio.gather(
        *(band.ask("PATCH", path, {"version": 1, "title": f"Number {n}"}) for n in range(5))
    )
    assert sorted(answer.status for answer in answers) == [200] + [409] * 4
    now = await band.get(path)
    same = await band.ask("PATCH", path, {"version": 2, "title": now["title"]})
    assert same.body == now
    assert (await band.ask("PATCH", path, {"version": 2})).status == 400
    assert (await band.ask("PATCH", path, {"version": 2, "jampad_id": None})).status == 400
    assert (await stranger.ask("PATCH", path, {"version": 2, "title": "Mine"})).status == 403
    assert (await stranger.ask("POST", f"{path}/close")).status == 403
    closed = [(await band.ask("POST", f"{path}/close")).body["state"] for _ in range(2)]
    assert closed == ["closed", "closed"]
    late = await band.ask("PATCH", path, {"version": 3, "title": "Late"})
    assert (late.status, late.body["code"]) == (409, "closed")
    assert world.facts(post) == ["opportunity_posted", "opportunity_updated", "opportunity_closed"]
    versions = [event.metadata.aggregate_version for event in world.events(post)]
    assert versions == [1, 2, 3]


async def test_the_time_limit_counts_from_the_first_day(world: World) -> None:
    band = world.band()
    post = await band.post()
    world.db.run(
        "UPDATE opportunities SET created_at = now() - interval '30 days' WHERE id = %s", post
    )
    path = f"/v1/opportunities/{post}"
    assert (await band.ask("PATCH", path, {"version": 1, "closes_at": in_days(61)})).status == 400
    assert (await band.ask("PATCH", path, {"version": 1, "closes_at": in_days(59)})).status == 200


async def test_lists(world: World) -> None:
    band = world.band()
    posts = [await band.post() for _ in range(5)]
    await band.ask("POST", f"/v1/opportunities/{posts[0]}/close")
    world.db.run("UPDATE opportunities SET closes_at = now() WHERE id = %s", posts[1])

    async def read(state: str) -> list[str]:
        seen: list[str] = []
        cursor = ""
        path = f"/v1/opportunities?author_profile_id={band.id}&state={state}&limit=2"
        while True:
            page = await world.visitor.get(path + cursor)
            seen += [item["id"] for item in page["items"]]
            if page["next_cursor"] is None:
                return seen
            cursor = f"&cursor={page['next_cursor']}"

    assert await read("open") == posts[:1:-1]
    assert await read("closed") == [posts[1], posts[0]]


async def test_hiding_an_author_can_be_undone_completely(world: World) -> None:
    band, musician = world.band(), world.musician()
    post = await band.post()
    application = await musician.applied(post)
    await world.react(status_changed(band.id, "hidden", 2))
    assert (await world.visitor.ask("GET", f"/v1/opportunities/{post}")).status == 404
    listed = await world.visitor.get(f"/v1/opportunities?author_profile_id={band.id}")
    assert listed["items"] == []
    assert (await world.musician().apply(post)).status == 404
    assert (await band.announce()).status == 403
    assert await musician.status_of(application) == "applied"
    await world.react(status_changed(band.id, "active", 3))
    assert (await world.visitor.get(f"/v1/opportunities/{post}"))["state"] == "open"
    assert (await band.decide(application, "select")).status == 200


@pytest.mark.parametrize("status", ["inactive", "deleted"])
async def test_an_author_that_is_gone(world: World, status: str) -> None:
    band, one, two = world.band(), world.musician(), world.musician()
    post, over = await band.post(), await band.post()
    await band.ask("POST", f"/v1/opportunities/{over}/close")
    waiting, decided = await one.applied(post, await one.pdf()), await two.applied(post)
    await band.decide(decided, "select")
    await world.react(*[status_changed(band.id, status, 2)] * 2)
    assert world.facts(post).count("opportunity_closed") == 1
    assert world.facts(over).count("opportunity_closed") == 1
    assert await one.status_of(waiting) == "cancelled"
    assert len(world.deleted_pdfs(one)) == 1
    assert await two.status_of(decided) == "selected"
    found = await world.visitor.ask("GET", f"/v1/opportunities/{post}")
    if status == "inactive":
        assert found.body["state"] == "closed"
    else:
        assert found.status == 404
        kept = "SELECT title || description FROM opportunities WHERE id = %s"
        assert world.db.value(kept, post) == "Deleted"
