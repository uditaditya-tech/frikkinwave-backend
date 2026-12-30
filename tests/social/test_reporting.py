"""Reports, and the moderators who decide about them (decision 0018)."""

import asyncio
import uuid
from typing import Any

import psycopg
import pytest
from social_service import reports
from social_service.models import Report

from tests.fake_profile import Answer, status_changed
from tests.social.conftest import MODERATORS, Person, World

pytestmark = pytest.mark.anyio


async def report(who: Person, kind: str, target: str, reason: str = "spam", note: str = "") -> int:
    body = {"target_type": kind, "target_id": target, "reason": reason, "note": note}
    return (await who.ask("POST", "/v1/reports", body)).status


async def case_about(world: World, target: str) -> dict[str, Any]:
    found = world.db.value(
        "SELECT id::text FROM report_cases WHERE target_id = %s ORDER BY created_at DESC LIMIT 1",
        target,
    )
    case: dict[str, Any] = await world.moderator().get(f"/v1/moderation/cases/{found}")
    return case


async def decide(who: Person, case: dict[str, Any], action: str, **more: object) -> Answer:
    path = f"/v1/moderation/cases/{case['id']}/decide"
    return await who.ask("POST", path, {"action": action} | more)


async def undo(who: Person, action: str) -> Answer:
    return await who.ask("POST", f"/v1/moderation/actions/{action}/undo", {"note": "a mistake"})


async def test_reports_become_one_case_without_names(world: World) -> None:
    author, one, two = [world.person() for _ in range(3)]
    post = await author.post(2, "Buy followers")
    assert await report(one, "post", post, "spam", "This is an ad") == 204
    assert await report(one, "post", post, "hate") == 204  # counts once
    assert await report(two, "post", post, "illegal") == 204
    case = await case_about(world, post)
    assert (case["report_count"], case["reasons"]) == (2, {"spam": 1, "illegal": 1})
    assert case["evidence"]["text"] == "Buy followers"
    assert len(case["evidence"]["image_urls"]) == 2
    assert case["evidence"]["image_urls"][0].endswith("/640.webp")
    assert (case["notes"], case["decision"]) == (["This is an ad"], None)
    assert case["controllers"] == [str(author.user)]
    listed = await world.moderator().get("/v1/moderation/cases?limit=100")
    assert case["id"] in [item["id"] for item in listed["items"]]
    for reporter in (one, two):
        assert str(reporter.user) not in str(case) + str(listed)
        assert reporter.id not in str(case) + str(listed)
    # However many people report it, it stays until somebody decides.
    assert (await one.ask("GET", f"/v1/posts/{post}")).status == 200


async def test_what_can_be_reported(world: World) -> None:
    author, fan = world.person(), world.person()
    post = await author.post()
    comment = (await author.comment(post, "rude words")).body["id"]
    assert await report(fan, "comment", comment) == 204
    assert (await case_about(world, comment))["evidence"] == {
        "text": "rude words",
        "image_urls": [],
    }
    assert await report(fan, "profile", author.id) == 204
    assert (await case_about(world, author.id))["evidence"]["text"] == "Rude (@rude)"
    draft, _ = await author.start_post()
    for kind in ("post", "comment", "profile"):
        assert await report(fan, kind, str(uuid.uuid4())) == 404
    assert await report(fan, "post", draft) == 404
    assert await report(fan, "concert", post) == 400
    assert await report(world.visitor, "post", post) == 401
    await author.ask("DELETE", f"/v1/comments/{comment}")
    assert await report(world.person(), "comment", comment) == 404


async def test_twenty_reports_a_day(world: World) -> None:
    author, busy = world.person(), world.person()
    posts = [await author.post() for _ in range(23)]
    for post in posts[:17]:
        assert await report(busy, "post", post) == 204
    # The last ones at the same moment must not slip past the limit together.
    answers = await asyncio.gather(*(report(busy, "post", post) for post in posts[17:]))
    assert sorted(answers) == [204] * 3 + [429] * 3
    assert await report(busy, "post", posts[0]) == 204  # a repeat costs nothing
    cases = "SELECT count(*) FROM report_cases WHERE owner_profile_id = %s"
    assert world.db.value(cases, author.id) == 20
    world.db.run(
        "UPDATE reports SET created_at = now() - interval '25 hours' WHERE reporter_user_id = %s",
        busy.user,
    )
    refused = posts[17 + answers.index(429)]
    assert await report(busy, "post", refused) == 204


async def test_the_limit_holds_for_reports_at_the_same_moment(world: World) -> None:
    author, busy = world.person(), world.person()
    *earlier, first, second = [await author.post() for _ in range(21)]
    for post in earlier:
        assert await report(busy, "post", post) == 204
    assert busy.user
    async with world.database.transaction() as conn:
        body = Report(target_type="post", target_id=uuid.UUID(first), reason="spam")
        await reports.add(conn, busy.user, body, None)
        other = asyncio.create_task(report(busy, "post", second))
        await asyncio.wait([other], timeout=0.5)
    assert await other == 429


async def test_only_moderators_see_that_the_page_exists(world: World) -> None:
    stranger, some = world.person(), str(uuid.uuid4())
    for method, path, body in (
        ("GET", "/v1/moderation/cases", None),
        ("GET", "/v1/moderation/cases?status=nonsense", None),
        ("GET", f"/v1/moderation/cases/{some}", None),
        ("POST", f"/v1/moderation/cases/{some}/decide", {"action": "nonsense"}),
        ("GET", "/v1/moderation/actions", None),
        ("POST", f"/v1/moderation/actions/{some}/undo", {}),
    ):
        assert (await stranger.ask(method, path, body)).status == 404
        assert (await world.visitor.ask(method, path, body)).status == 401
    assert (await world.moderator().ask("GET", f"/v1/moderation/cases/{some}")).status == 404


async def test_two_moderators_decide_at_once(world: World) -> None:
    for _ in range(8):
        author = world.person()
        post = await author.post()
        await report(world.person(), "post", post)
        case = await case_about(world, post)
        answers = await asyncio.gather(
            decide(world.moderator(0), case, "dismiss"),
            decide(world.moderator(1), case, "hide_profile"),
        )
        assert sorted(answer.status for answer in answers) == [200, 409]
        kept = next(answer.body for answer in answers if answer.status == 200)
        decision = (await case_about(world, post))["decision"]
        assert decision["id"] == kept["id"]
        hidden = kept["action"] == "hide_profile"
        assert world.decided(author.id) == (["profile_hide_decided"] if hidden else [])


async def test_dismissing_clears_what_was_kept(world: World) -> None:
    author, fan = world.person(), world.person()
    post = await author.post(caption="harmless")
    await report(fan, "post", post)
    case = await case_about(world, post)
    assert (await decide(world.moderator(), case, "dismiss")).status == 200
    after = await case_about(world, post)
    assert (after["status"], after["evidence"]) == ("closed", None)
    assert (await fan.ask("GET", f"/v1/posts/{post}")).status == 200
    assert await report(fan, "post", post) == 204  # a new case
    assert (await case_about(world, post))["id"] != case["id"]


async def test_removing_content(world: World) -> None:
    author, fan = world.person(), world.person()
    post = await author.post()
    comment = (await fan.comment(post, "rude")).body["id"]
    for kind, target in (("comment", comment), ("post", post), ("profile", author.id)):
        await report(fan, kind, target)
        answer = await decide(world.moderator(), await case_about(world, target), "remove_content")
        assert answer.status == (400 if kind == "profile" else 200)
    assert world.facts(post) == [
        "post_published",
        "comment_added",
        "comment_deleted",
        "post_deleted",
    ]
    assert (await fan.ask("GET", f"/v1/posts/{post}")).status == 404
    assert len(world.deleted_images(post)) == 1
    # Kept for the record, but the pictures are gone.
    assert (await case_about(world, post))["evidence"] == {"text": "", "image_urls": []}
    for event in world.events(post):
        assert event.metadata.actor_user_id not in {str(one) for one in MODERATORS}


async def test_images_of_a_reported_post_wait_for_the_decision(world: World) -> None:
    for action in ("dismiss", "remove_content", "hide_profile"):
        author = world.person()
        post = await author.post(2, "evidence")
        await report(world.person(), "post", post)
        assert (await author.ask("DELETE", f"/v1/posts/{post}")).status == 204
        assert (await author.ask("GET", f"/v1/posts/{post}")).status == 404
        case = await case_about(world, post)
        assert case["evidence"]["text"] == "evidence"
        assert len(case["evidence"]["image_urls"]) == 2
        assert world.deleted_images(post) == []
        assert (await decide(world.moderator(), case, action)).status == 200
        assert len(world.deleted_images(post)) == 2


async def test_a_deletion_waits_for_a_report_that_is_being_saved(world: World) -> None:
    author, fan = world.person(), world.person()
    post = await author.post()
    assert fan.user
    async with world.database.transaction() as conn:
        body = Report(target_type="post", target_id=uuid.UUID(post), reason="spam")
        await reports.add(conn, fan.user, body, None)
        deletion = asyncio.create_task(author.ask("DELETE", f"/v1/posts/{post}"))
        await asyncio.wait([deletion], timeout=0.5)
        assert not deletion.done()
    assert (await deletion).status == 204
    assert world.deleted_images(post) == []


async def test_reports_deletions_and_decisions_at_once(world: World) -> None:
    """No deadlock, and the images always go in the end."""
    for _ in range(8):
        author = world.person()
        post = await author.post()
        await report(world.person(), "post", post)
        case = await case_about(world, post)
        answers = await asyncio.gather(
            decide(world.moderator(), case, "dismiss"),
            author.ask("DELETE", f"/v1/posts/{post}"),
            *(
                world.person().ask("POST", "/v1/reports", body)
                for body in [{"target_type": "post", "target_id": post, "reason": "spam"}] * 3
            ),
        )
        assert [answer.status for answer in answers[:2]] == [200, 204]
        assert {answer.status for answer in answers[2:]} <= {204, 404}
        again = await case_about(world, post)
        if again["status"] == "open":
            assert (await decide(world.moderator(), again, "dismiss")).status == 200
        assert set(world.deleted_images(post)) != set()


async def test_erasing_deletes_reported_images_at_once(world: World) -> None:
    author = world.person()
    shown, deleted = await author.post(caption="one"), await author.post(caption="two")
    for post in (shown, deleted):
        await report(world.person(), "post", post)
    await author.ask("DELETE", f"/v1/posts/{deleted}")
    await world.react(status_changed(author.id, "deleted", 9))
    for post in (shown, deleted):
        assert world.deleted_images(post) != []
        assert (await case_about(world, post))["evidence"] is None


async def test_hiding_and_showing_again(world: World) -> None:
    author, moderator = world.person(), world.moderator()
    made = []
    for post in (await author.post(), await author.post()):
        await report(world.person(), "post", post)
        answer = await decide(moderator, await case_about(world, post), "hide_profile")
        assert answer.body["subject_id"] == author.id
        made.append(answer.body["id"])
    first = await undo(moderator, made[0])
    assert (first.status, first.body["action"]) == (200, "lift_hide")
    assert "profile_hide_lifted" not in world.decided(author.id)  # the other one stands
    assert (await undo(moderator, made[1])).status == 200
    assert world.decided(author.id)[-1] == "profile_hide_lifted"
    for wrong in (made[0], first.body["id"]):
        assert (await undo(moderator, wrong)).status == 409
    assert (await undo(moderator, str(uuid.uuid4()))).status == 404


async def test_banning(world: World) -> None:
    author, moderator = world.person(), world.moderator()
    await report(world.person(), "profile", author.id)
    case = await case_about(world, author.id)
    someone = str(world.person().user)
    for body, status in (
        ({}, 400),
        ({"user_id": str(author.user)}, 400),  # without saying why
        ({"user_id": someone, "note": "why"}, 409),  # does not run this profile
        ({"user_id": str(MODERATORS[1]), "note": "why"}, 409),
    ):
        assert (await decide(moderator, case, "ban_user", **body)).status == status
    misplaced = await decide(moderator, case, "dismiss", user_id=str(author.user))
    assert misplaced.status == 400
    world.profile.is_down = True
    good = {"user_id": str(author.user), "note": "Threats"}
    assert (await decide(moderator, case, "ban_user", **good)).status == 503
    assert world.decided(author.user) == []
    world.profile.is_down = False
    banned = await decide(moderator, case, "ban_user", **good)
    assert banned.body["subject_id"] == str(author.user)
    answers = await asyncio.gather(*(undo(moderator, banned.body["id"]) for _ in range(4)))
    assert sorted(answer.status for answer in answers) == [200, 409, 409, 409]
    assert world.decided(author.user) == ["user_ban_decided", "user_ban_lifted"]


async def test_the_record_is_permanent_and_complete(world: World) -> None:
    moderator, made = world.moderator(), []
    for _ in range(3):
        author = world.person()
        await report(world.person(), "profile", author.id)
        answer = await decide(moderator, await case_about(world, author.id), "dismiss", note="ok")
        made.append(answer.body)
    page = await moderator.get("/v1/moderation/actions?limit=2")
    more = await moderator.get(f"/v1/moderation/actions?limit=1&cursor={page['next_cursor']}")
    assert page["items"] + more["items"] == made[::-1]
    for change in (
        "UPDATE moderation_actions SET note = ''",
        "DELETE FROM moderation_actions",
        "TRUNCATE moderation_actions",
    ):
        with pytest.raises(psycopg.errors.RestrictViolation):
            world.db.run(change)


async def test_cases_are_listed_oldest_first(world: World) -> None:
    moderator, seen, cursor = world.moderator(), [], ""
    targets = [world.person().id for _ in range(3)]
    for target in targets:
        await report(world.person(), "profile", target)
    while True:
        page = await moderator.get(f"/v1/moderation/cases?limit=2{cursor}")
        seen += [item["target_id"] for item in page["items"]]
        if page["next_cursor"] is None:
            break
        cursor = f"&cursor={page['next_cursor']}"
    assert seen[-3:] == targets
    assert len(seen) == len(set(seen))
