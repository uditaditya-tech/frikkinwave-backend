"""Uploading an avatar. media-worker's answers are made up here."""

import asyncio
import uuid

import pytest
from frikkinwave.common.v1.types_pb2 import MediaPurpose
from frikkinwave.events.v1.auth_pb2 import AuthEvent, UserErased
from frikkinwave.events.v1.media_pb2 import MediaApproved, MediaEvent, MediaRejected
from frikkinwave.jobs.v1.media_deletions_pb2 import MediaDeletionJob
from frikkinwave.jobs.v1.media_uploads_pb2 import MediaUploadJob
from profile_service import avatars
from profile_service.models import ImageUpload

from tests.media.memory import MemoryStorage
from tests.profile.conftest import Person, World

pytestmark = pytest.mark.anyio
AVATAR = MediaPurpose.MEDIA_PURPOSE_AVATAR
PHOTO = {"content_type": "image/jpeg", "size_bytes": 5000}


@pytest.fixture(autouse=True)
def _address(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MEDIA_URL", "https://media.test")


async def start(person: Person, profile: str) -> str:
    answer = await person.ask("POST", f"/v1/profiles/{profile}/avatar-uploads", PHOTO)
    assert answer.status == 201, answer.body
    assert answer.body["headers"] == {"Content-Type": "image/jpeg"}
    return str(answer.body["upload_id"])


async def complete(person: Person, profile: str, upload: str) -> int:
    path = f"/v1/profiles/{profile}/avatar-uploads/{upload}/complete"
    return (await person.ask("POST", path)).status


def approved(profile: str, upload: str) -> MediaEvent:
    key = f"avatars/{upload}"
    result = MediaApproved(
        file_id=upload, purpose=AVATAR, owner_id=profile, key=key, widths=[64, 256, 512]
    )
    return MediaEvent(media_approved=result)


def rejected(profile: str, upload: str, reason: int) -> MediaEvent:
    result = MediaRejected(file_id=upload, purpose=AVATAR, owner_id=profile, reason=reason)  # type: ignore[arg-type]
    return MediaEvent(media_rejected=result)


def deleted(world: World, profile: str) -> list[str]:
    rows = world.db.rows(
        "SELECT payload FROM outbox_events WHERE topic = 'media.deletions' AND key = %s"
        " ORDER BY position",
        profile,
    )
    return [key for row in rows for key in MediaDeletionJob.FromString(row[0]).image_keys]


async def test_a_new_avatar_replaces_the_old_one_after_its_check(world: World) -> None:
    person, stranger = await world.musician(), await world.musician()
    me, path = person.musician, f"/v1/profiles/{person.musician}"
    first = await start(person, me)
    assert await complete(person, me, first) == 202
    assert await complete(person, me, first) == 202  # harmless
    jobs = world.db.rows(
        "SELECT payload FROM outbox_events WHERE topic = 'media.uploads' AND key = %s", first
    )
    (job,) = (MediaUploadJob.FromString(row[0]) for row in jobs)
    assert (job.owner_id, job.source_key) == (me, f"uploads/{first}")
    assert job.declared_content_type == "image/jpeg"

    mine = await person.get(path)
    assert (mine["avatar_url"], mine["avatar_upload"]["status"]) == (None, "processing")
    assert "avatar_upload" not in await stranger.get(path)

    await world.react(approved(me, first), approved(me, first))
    shown = await stranger.get(path)
    assert shown["avatar_url"] == f"https://media.test/avatars/{first}/256.webp"
    assert (await person.get(path))["avatar_upload"] is None
    assert await complete(person, me, first) == 202
    published = world.events(me)[-1].profile_updated.profile
    assert published.avatar_key == f"avatars/{first}"

    second = await start(person, me)
    await complete(person, me, second)
    assert (await stranger.get(path))["avatar_url"] == shown["avatar_url"]  # until it is checked
    await world.react(approved(me, second))
    assert second in (await stranger.get(path))["avatar_url"]
    assert f"avatars/{second}" not in deleted(world, me)
    assert f"avatars/{first}" in deleted(world, me)


async def test_a_rejected_avatar_says_why_and_keeps_the_old_one(world: World) -> None:
    person = await world.musician()
    path = f"/v1/profiles/{person.musician}"
    for reason, text in ((1, "invalid_file"), (2, "moderation")):
        upload = await start(person, person.musician)
        await complete(person, person.musician, upload)
        await world.react(rejected(person.musician, upload, reason))
        shown = await person.get(path)
        assert shown["avatar_upload"] == {
            "upload_id": upload,
            "status": "rejected",
            "reject_reason": text,
        }
    assert shown["avatar_url"] is None


async def test_only_the_newest_upload_counts(world: World) -> None:
    person = await world.musician()
    me = person.musician
    old, new = await start(person, me), await start(person, me)
    assert await complete(person, me, old) == 409
    await complete(person, me, new)
    # The old one was checked after all, and arrives late.
    await world.react(approved(me, new), approved(me, old), rejected(me, old, 1))
    assert new in (await world.visitor.get(f"/v1/profiles/{me}"))["avatar_url"]
    assert world.db.value("SELECT avatar_key FROM profiles WHERE id = %s", me) == f"avatars/{new}"
    assert deleted(world, me) == [f"avatars/{old}"]


async def test_who_may_upload(world: World) -> None:
    person, admin, stranger = [await world.musician() for _ in range(3)]
    band = await world.band(admin, person)
    path = f"/v1/profiles/{band}/avatar-uploads"
    assert (await person.ask("POST", path, PHOTO)).status == 403  # a member, not an admin
    assert (await world.visitor.ask("POST", path, PHOTO)).status == 401
    upload = await start(admin, band)
    assert await complete(stranger, band, upload) == 403
    for wrong in (
        {"content_type": "image/svg+xml", "size_bytes": 5},
        {"content_type": "image/png", "size_bytes": 10_485_761},
        {"content_type": "image/png", "size_bytes": 0},
    ):
        assert (await admin.ask("POST", path, wrong)).status == 400
    missing = f"/v1/profiles/{uuid.uuid4()}/avatar-uploads"
    assert (await admin.ask("POST", missing, PHOTO)).status == 404


async def test_erasing_a_person_deletes_their_avatars(world: World) -> None:
    person = await world.musician()
    me = person.musician
    shown = await start(person, me)
    await complete(person, me, shown)
    await world.react(approved(me, shown))
    checking = await start(person, me)
    await complete(person, me, checking)
    await world.react(AuthEvent(user_erased=UserErased(user_id=str(person.user))))
    assert deleted(world, me) == [f"avatars/{shown}"]
    await world.react(approved(me, checking))  # its check ended after the erasure
    assert deleted(world, me) == [f"avatars/{shown}", f"avatars/{checking}"]
    assert world.db.value("SELECT avatar_key FROM profiles WHERE id = %s", me) is None


async def test_an_answer_for_the_old_upload_does_not_undo_a_new_one(world: World) -> None:
    """The new upload is not saved yet when the old one's answer arrives."""
    person = await world.musician()
    me = person.musician
    old = await start(person, me)
    await complete(person, me, old)
    async with world.database.transaction() as conn:
        body = ImageUpload(content_type="image/png", size_bytes=9)
        made = await avatars.start(conn, MemoryStorage(), person.user, uuid.UUID(me), body)
        answer = asyncio.create_task(world.react(approved(me, old)))
        await asyncio.wait([answer], timeout=0.5)
        assert not answer.done()
    await answer
    waiting = (await person.get(f"/v1/profiles/{me}"))["avatar_upload"]
    assert waiting["upload_id"] == made["upload_id"]
    assert deleted(world, me) == [f"avatars/{old}"]
