import asyncio
import uuid

import pytest
from frikkinwave.events.v1.opportunity_pb2 import OpportunityType
from opportunity_service import applications, pdfs
from opportunity_service.models import Apply, StartPdfUpload

from tests.fake_profile import blocked, status_changed
from tests.media.memory import MemoryStorage
from tests.opportunity.conftest import Person, World, approved, rejected

pytestmark = pytest.mark.anyio
LINK = {"kind": "link", "url": "https://example.com/songs?a=1"}
VIDEO = {"kind": "youtube", "url": "https://youtu.be/dQw4w9WgXcQ?si=tracking"}


async def test_applying_and_being_selected(world: World) -> None:
    band, musician = world.band(), world.musician()
    post = await band.post()
    sent = await musician.apply(post, LINK, await musician.pdf(), VIDEO, message=" Hello ")
    assert sent.status == 201
    assert sent.body["message"] == "Hello"
    link, pdf, video = sent.body["attachments"]
    assert (link["url"], pdf["file_name"]) == (LINK["url"], "My songs.pdf")
    assert (video["youtube_video_id"], "url" in video) == ("dQw4w9WgXcQ", False)
    listed = await band.get(f"/v1/opportunities/{post}/applications")
    assert listed["items"] == [sent.body]
    chosen = await band.decide(sent.body["id"], "select")
    assert chosen.body["status"] == "selected"
    received, selected = world.events(post)[1:]
    assert received.application_received.applicant_profile_id == musician.id
    told = selected.application_selected
    assert (told.application_id, told.author_profile_id) == (sent.body["id"], band.id)
    assert (told.applicant_profile_id, told.selected_by_user_id) == (musician.id, str(band.user))
    assert told.type == OpportunityType.OPPORTUNITY_TYPE_AUDITION
    # Events reach many services. What people wrote or uploaded does not.
    for event in (received, selected):
        for private in ("Hello", "example.com", "My songs", "dQw4", "pdfs/"):
            assert private not in str(event)


async def test_who_may_apply(world: World) -> None:
    band, musician, blocker = world.band(), world.musician(), world.musician()
    post, jam = await band.post(), await musician.post()
    assert (await world.band().apply(post)).status == 403
    assert (await Person(world, band.user, musician.id).apply(post)).status == 403
    assert (await world.visitor.apply(post)).status == 401
    assert (await musician.apply(str(uuid.uuid4()))).status == 404
    # Somebody who runs the band, acting as a musician.
    admin = world.musician()
    world.profile.owners[band.id] = str(admin.user)
    for own in (await admin.apply(post), await musician.apply(jam)):
        assert (own.status, own.body["code"]) == (409, "own_opportunity")
    world.profile.blocked.add(frozenset({blocker.id, band.id}))
    refused = await blocker.apply(post)
    assert (refused.status, refused.body["code"]) == (409, "not_allowed")
    world.profile.is_down = True
    assert (await world.musician().apply(post)).status == 503


async def test_one_application_for_good(world: World) -> None:
    band, musician = world.band(), world.musician()
    post = await band.post()
    answers = await asyncio.gather(*(musician.apply(post) for _ in range(5)))
    assert sorted(answer.status for answer in answers) == [201] + [409] * 4
    assert world.facts(post).count("application_received") == 1
    application = next(answer.body["id"] for answer in answers if answer.status == 201)
    for _ in range(2):
        assert (await musician.decide(application, "withdraw")).body["status"] == "withdrawn"
    again = await musician.apply(post)
    assert (again.status, again.body["code"]) == (409, "already_applied")
    assert world.facts(post).count("application_ended") == 1


@pytest.mark.parametrize(
    "bad",
    [
        {"kind": "link", "url": "http://example.com"},
        {"kind": "link", "url": "javascript:alert(1)"},
        {"kind": "link", "url": "https://"},
        {"kind": "link", "url": "HTTPS://example.com"},
        {"kind": "link", "url": "https://example.com/\nX"},
        {"kind": "link", "url": "https://example.com/" + "x" * 2000},
        {"kind": "youtube", "url": "https://youtube.com.evil.test/watch?v=dQw4w9WgXcQ"},
        {"kind": "pdf", "url": "https://example.com"},
        {"kind": "script", "url": "https://example.com"},
    ],
)
async def test_bad_attachments(world: World, bad: dict[str, str]) -> None:
    post = await world.band().post()
    assert (await world.musician().apply(post, bad)).status == 400
    assert (await world.musician().apply(post, *[LINK] * 11)).status == 400


async def test_applying_while_it_closes(world: World) -> None:
    """Accepted in time or refused, never half."""
    for _ in range(8):
        band, people = world.band(), [world.musician() for _ in range(4)]
        post = await band.post()
        *answers, closed = await asyncio.gather(
            *(person.apply(post) for person in people),
            band.ask("POST", f"/v1/opportunities/{post}/close"),
        )
        assert closed.status == 200
        assert {answer.status for answer in answers} <= {201, 409}
        facts = world.facts(post)
        accepted = [answer for answer in answers if answer.status == 201]
        assert facts.count("application_received") == len(accepted)
        assert facts[-1] == "opportunity_closed", "nobody got in after it closed"
        assert (await world.musician().apply(post)).body["code"] == "closed"
        if accepted:  # those that came in time can still be decided
            assert (await band.decide(accepted[0].body["id"], "select")).status == 200


async def test_two_admins_decide_at_once(world: World) -> None:
    band = world.band()
    post = await band.post()
    for _ in range(10):
        musician = world.musician()
        application = await musician.applied(post)
        answers = await asyncio.gather(
            band.decide(application, "select"),
            band.decide(application, "reject"),
            musician.decide(application, "withdraw"),
        )
        assert sorted(answer.status for answer in answers) == [200, 409, 409]
        about = [event for event in world.events(post) if application in str(event)]
        assert len(about) == 2  # received, and one outcome
        assert (await band.decide(application, "shortlist")).status == 409


async def test_strangers_learn_nothing(world: World) -> None:
    band, musician, stranger = world.band(), world.musician(), world.musician()
    post = await band.post()
    application = await musician.applied(post, await musician.pdf())
    (pdf,) = (await musician.get(f"/v1/applications/{application}"))["attachments"]
    for who in (stranger, world.band(), Person(world, stranger.user, musician.id)):
        assert (await who.ask("GET", f"/v1/applications/{application}")).status == 404
        assert (await who.ask("GET", f"/v1/attachments/{pdf['id']}/download")).status == 404
        for decision in ("select", "reject", "shortlist", "withdraw"):
            assert (await who.decide(application, decision)).status == 404
    received = f"/v1/opportunities/{post}/applications"
    assert (await stranger.ask("GET", received)).status == 403
    # Each side only has its own decisions.
    assert (await musician.decide(application, "select")).status == 404
    assert (await band.decide(application, "withdraw")).status == 404
    for who in (musician, band):
        link = await who.get(f"/v1/attachments/{pdf['id']}/download")
        assert link["url"].endswith("?name=My%20songs.pdf")


async def test_what_the_applicant_is_not_told(world: World) -> None:
    band, author = world.band(), world.musician()
    audition, jam = await band.post(), await author.post()
    musician = world.musician()
    tried, asked = await musician.applied(audition), await musician.applied(jam)
    await band.decide(tried, "shortlist")
    assert await musician.status_of(tried) == "applied"
    assert (await band.decide(tried, "shortlist")).body["status"] == "shortlisted"
    await author.decide(asked, "reject")
    listed = (await musician.get("/v1/applications"))["items"]
    assert [item["status"] for item in listed] == ["applied", "applied"]
    assert await author.status_of(asked) == "rejected"
    # Taking back a declined one works, and stays that way.
    assert (await musician.decide(asked, "withdraw")).body["status"] == "withdrawn"
    assert await musician.status_of(asked) == "withdrawn"
    # An audition's answer is told.
    await band.decide(tried, "reject")
    assert await musician.status_of(tried) == "rejected"
    assert (await musician.decide(tried, "withdraw")).status == 409
    only = await band.get(f"/v1/opportunities/{audition}/applications?status=rejected")
    assert len(only["items"]) == 1
    assert (await band.get(f"/v1/opportunities/{audition}/applications?status=applied"))[
        "items"
    ] == []


async def test_a_block_ends_what_is_undecided(world: World) -> None:
    author, one = world.musician(), world.musician()
    first, second, third = [await author.post() for _ in range(3)]
    waiting, declined, taken = [await one.applied(post) for post in (first, second, third)]
    back = await author.applied(await one.post())
    await author.decide(declined, "reject")
    await author.decide(taken, "select")
    await world.react(*[blocked(author.id, one.id)] * 2)
    # The declined one too. Otherwise the two would now look different.
    assert await one.status_of(waiting) == await one.status_of(declined) == "cancelled"
    assert await one.status_of(taken) == "selected"
    assert await author.status_of(back) == "cancelled"
    assert world.facts(first).count("application_ended") == 1
    assert (await author.decide(waiting, "select")).status == 409
    # Profile may still have said yes a moment ago.
    late = await one.apply(await author.post())
    assert (late.status, late.body["code"]) == (409, "not_allowed")


async def test_a_block_waits_for_an_application_that_is_being_saved(world: World) -> None:
    band, musician = world.band(), world.musician()
    post = await band.post()
    assert musician.user
    me, author = uuid.UUID(musician.id), uuid.UUID(band.id)
    async with world.database.transaction() as conn:
        made = await applications.apply(conn, musician.user, me, author, uuid.UUID(post), Apply())
        block = asyncio.create_task(world.react(blocked(band.id, musician.id)))
        await asyncio.wait([block], timeout=0.5)
        assert not block.done()
    await block
    assert await musician.status_of(made["id"]) == "cancelled"


async def test_a_hidden_musician(world: World) -> None:
    band, musician = world.band(), world.musician()
    post = await band.post()
    application = await musician.applied(post)
    received = f"/v1/opportunities/{post}/applications"
    await world.react(status_changed(musician.id, "hidden", 2))
    assert (await band.get(received))["items"] == []
    assert (await band.decide(application, "select")).status == 404
    await world.react(status_changed(musician.id, "active", 3))
    assert [item["status"] for item in (await band.get(received))["items"]] == ["applied"]


async def test_erasing_a_musician(world: World) -> None:
    band, musician = world.band(), world.musician()
    waiting, taken = [
        await musician.applied(await band.post(), await musician.pdf(), LINK) for _ in range(2)
    ]
    unused = (await musician.pdf())["upload_id"]
    checking = (await musician.start_pdf()).body["upload_id"]
    await musician.ask("POST", f"/v1/pdf-uploads/{checking}/complete")
    await band.decide(taken, "select")
    await world.react(*[status_changed(musician.id, "deleted", 2)] * 2)
    assert len(world.deleted_pdfs(musician)) == 3
    assert f"pdfs/{unused}.pdf" in world.deleted_pdfs(musician)
    left = """SELECT (SELECT count(*) FROM application_attachments WHERE application_id = ANY(%s))
                     + (SELECT count(*) FROM pdf_uploads WHERE owner_id = %s)"""
    assert world.db.value(left, [waiting, taken], musician.id) == 0
    rows = world.db.rows(
        "SELECT message, status FROM applications WHERE applicant_id = %s ORDER BY status",
        musician.id,
    )
    assert rows == [("", "cancelled"), ("", "selected")]
    # A file whose check ends only now goes as well.
    await world.react(approved(musician.id, checking))
    assert len(world.deleted_pdfs(musician)) == 4


# --- PDFs ---


async def test_uploading_a_pdf(world: World) -> None:
    band, musician, stranger = world.band(), world.musician(), world.musician()
    assert (await band.start_pdf()).status == 403
    for name in ("", "a\nb.pdf", "x" * 201):
        assert (await musician.start_pdf(name)).status == 400
    start = await musician.start_pdf()
    assert start.body["headers"] == {"Content-Type": "application/pdf"}
    upload = start.body["upload_id"]
    path = f"/v1/pdf-uploads/{upload}"
    attachment = {"kind": "pdf", "upload_id": upload}
    post = await band.post()
    for _ in range(2):
        assert (await musician.ask("POST", f"{path}/complete")).body["status"] == "checking"
    (job,) = world.upload_jobs(upload)
    assert (job.source_key, job.owner_id) == (f"uploads/{upload}", musician.id)
    early = await musician.apply(post, attachment)
    assert (early.status, early.body["code"]) == (409, "file_not_ready")
    await world.react(approved(musician.id, upload), approved(musician.id, upload))
    assert (await musician.get(path))["status"] == "approved"
    assert world.deleted_pdfs(musician) == []
    for method, rest in (("GET", ""), ("POST", "/complete")):
        assert (await stranger.ask(method, path + rest)).status == 404
    assert (await stranger.apply(post, attachment)).body["code"] == "file_not_ready"
    assert (await musician.apply(post, attachment)).status == 201  # the early one left nothing
    bad = (await musician.start_pdf()).body["upload_id"]
    await musician.ask("POST", f"/v1/pdf-uploads/{bad}/complete")
    await world.react(rejected(musician.id, bad))
    assert (await musician.get(f"/v1/pdf-uploads/{bad}"))["status"] == "rejected"


async def test_a_withdrawn_applications_pdfs_go_unless_used_elsewhere(world: World) -> None:
    band, musician = world.band(), world.musician()
    shared, single = await musician.pdf(), await musician.pdf()
    first = await musician.applied(await band.post(), shared, single, LINK)
    second = await musician.applied(await band.post(), shared)
    (kept,) = (await band.get(f"/v1/applications/{second}"))["attachments"]
    await musician.decide(first, "withdraw")
    assert world.deleted_pdfs(musician) == [f"pdfs/{single['upload_id']}.pdf"]
    left = (await band.get(f"/v1/applications/{first}"))["attachments"]
    assert [item["kind"] for item in left] == ["link"]
    assert (await band.ask("GET", f"/v1/attachments/{kept['id']}/download")).status == 200
    await musician.decide(second, "withdraw")
    assert len(world.deleted_pdfs(musician)) == 2
    assert (await band.ask("GET", f"/v1/attachments/{kept['id']}/download")).status == 404


async def test_withdrawing_and_reusing_a_pdf_at_once(world: World) -> None:
    """An application never has a file that is gone."""
    band = world.band()
    for _ in range(10):
        musician = world.musician()
        pdf = await musician.pdf()
        first = await musician.applied(await band.post(), pdf)
        second = await band.post()
        withdrawn, reused = await asyncio.gather(
            musician.decide(first, "withdraw"), musician.apply(second, pdf)
        )
        assert withdrawn.status == 200
        assert reused.status in {201, 409}
        assert bool(world.deleted_pdfs(musician)) == (reused.status == 409)


async def test_unused_pdfs_go_after_a_day(world: World) -> None:
    band, musician = world.band(), world.musician()
    used, unused, fresh = [await musician.pdf() for _ in range(3)]
    await musician.applied(await band.post(), used)
    world.db.run(
        """UPDATE pdf_uploads SET created_at = now() - interval '25 hours'
           WHERE id = ANY(%s::uuid[])""",
        [used["upload_id"], unused["upload_id"]],
    )
    assert (await musician.start_pdf()).status == 201
    assert world.deleted_pdfs(musician) == [f"pdfs/{unused['upload_id']}.pdf"]
    late = await musician.apply(await band.post(), unused)
    assert late.body["code"] == "file_not_ready"
    assert (await musician.apply(await band.post(), used, fresh)).status == 201


async def test_twenty_pdfs_a_day(world: World) -> None:
    musician = world.musician()
    for _ in range(17):
        assert (await musician.start_pdf()).status == 201
    answers = await asyncio.gather(*(musician.start_pdf() for _ in range(6)))
    assert sorted(answer.status for answer in answers) == [201] * 3 + [429] * 3
    assert (await world.musician().start_pdf()).status == 201


async def test_two_uploads_at_once_both_see_the_limit(world: World) -> None:
    musician = world.musician()
    for _ in range(19):
        assert (await musician.start_pdf()).status == 201
    body = StartPdfUpload(file_name="last.pdf", size_bytes=1)
    async with world.database.transaction() as conn:
        await pdfs.start(conn, MemoryStorage(), uuid.UUID(musician.id), body)
        other = asyncio.create_task(musician.start_pdf())
        await asyncio.wait([other], timeout=0.5)
        assert not other.done()
    assert (await other).status == 429
