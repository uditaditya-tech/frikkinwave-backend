import asyncio
import uuid

import pytest
from frikkinwave.jobs.v1.media_uploads_pb2 import MediaUploadJob
from frikkinwave_service.http import HttpServer
from social_service import api, posts

from tests.service.conftest import free_port
from tests.service.test_tokens import Auth, verifier
from tests.social.conftest import (
    CONTRACT,
    IMAGE,
    MODERATION,
    World,
    approved,
    rejected,
    status_changed,
)

pytestmark = pytest.mark.anyio


async def test_every_endpoint_in_the_contract_exists(world: World) -> None:
    app = api.create(world.database, verifier(Auth()), None, None)  # type: ignore[arg-type]
    both = CONTRACT.operations | MODERATION.operations
    assert CONTRACT.missing_or_extra(app) == both - CONTRACT.operations


async def test_a_post_appears_once_every_image_is_approved(world: World) -> None:
    author, other = world.person(), world.person()
    post, (first, second) = await author.start_post(2, "  Live tonight  ")
    path = f"/v1/posts/{post}"
    for _ in range(2):  # repeating is harmless
        assert (await author.ask("POST", f"{path}/complete")).status == 202
    jobs = [
        MediaUploadJob.FromString(row[0])
        for row in world.db.rows(
            "SELECT payload FROM outbox_events WHERE topic = 'media.uploads' AND key = ANY(%s)",
            [first, second],
        )
    ]
    assert sorted(job.file_id for job in jobs) == sorted([first, second])
    assert {(job.owner_id, job.declared_content_type) for job in jobs} == {(post, "image/jpeg")}

    await world.react(approved(post, second), approved(post, second))
    assert (await author.get(path))["status"] == "processing"
    for stranger in (other, world.visitor):
        assert (await stranger.ask("GET", path)).status == 404

    await world.react(approved(post, first), approved(post, second))
    shown = await world.visitor.get(path)
    assert (shown["status"], shown["caption"]) == ("published", "Live tonight")
    assert [image["id"] for image in shown["images"]] == [first, second]  # in display order
    assert shown["images"][0]["sizes"][0]["url"].endswith(f"/posts/{first}/320.webp")
    (event,) = world.events(post)
    assert [image.key for image in event.post_published.images] == [
        f"posts/{first}",
        f"posts/{second}",
    ]


async def test_the_last_two_images_at_once_publish_once(world: World) -> None:
    author = world.person()
    for _ in range(15):
        post, files = await author.start_post(2)
        await author.ask("POST", f"/v1/posts/{post}/complete")
        await asyncio.gather(*(world.react(approved(post, file)) for file in files))
        assert world.facts(post) == ["post_published"]


async def test_one_bad_image_keeps_the_post_hidden_and_says_why(world: World) -> None:
    author = world.person()
    post, files = await author.start_post(3)
    await author.ask("POST", f"/v1/posts/{post}/complete")
    await world.react(
        approved(post, files[0]), rejected(post, files[1], 2), rejected(post, files[2], 1)
    )
    shown = await author.get(f"/v1/posts/{post}")
    assert shown["status"] == "rejected"
    assert [image["reject_reason"] for image in shown["images"]] == [
        None,
        "moderation",
        "invalid_file",
    ]
    assert (await world.visitor.ask("GET", f"/v1/posts/{post}")).status == 404
    assert world.facts(post) == []


async def test_deleting_removes_the_files_too(world: World) -> None:
    author, other = world.person(), world.person()
    post = await author.post(2, "secret")
    path = f"/v1/posts/{post}"
    assert (await other.ask("DELETE", path)).status == 403
    assert (await author.ask("DELETE", path)).status == 204
    assert (await author.ask("DELETE", path)).status == 404
    assert (await author.ask("GET", path)).status == 404
    assert world.facts(post) == ["post_published", "post_deleted"]
    assert len(world.deleted_images(post)) == 2
    assert world.db.value("SELECT caption FROM posts WHERE id = %s", post) == ""


async def test_a_post_deleted_during_its_check_leaves_no_files(world: World) -> None:
    author = world.person()
    post, (first, second, third) = await author.start_post(3)
    await author.ask("POST", f"/v1/posts/{post}/complete")
    await world.react(approved(post, first))
    assert (await author.ask("DELETE", f"/v1/posts/{post}")).status == 204
    await world.react(approved(post, second), rejected(post, third, 1))
    assert world.deleted_images(post) == [f"posts/{first}", f"posts/{second}"]
    assert world.facts(post) == []  # nobody ever saw it


async def test_lists_are_complete_and_in_order(world: World) -> None:
    author = world.person()
    made = [await author.post() for _ in range(5)]
    await author.start_post()  # not published
    await author.ask("DELETE", f"/v1/posts/{made[2]}")
    seen, cursor = [], ""
    while True:
        page = await world.visitor.get(f"/v1/posts?author_profile_id={author.id}&limit=2{cursor}")
        seen += [post["id"] for post in page["items"]]
        if page["next_cursor"] is None:
            break
        cursor = f"&cursor={page['next_cursor']}"
    assert seen == [made[4], made[3], made[1], made[0]]
    wrong = f"/v1/posts?author_profile_id={author.id}&cursor=nonsense"
    assert (await world.visitor.ask("GET", wrong)).status == 400


async def test_a_hidden_author_disappears_and_returns(world: World) -> None:
    author, other = world.person(), world.person()
    post = await author.post()
    await author.comment(post, "mine")
    await world.react(status_changed(author.id, "hidden", 5))
    assert (await other.ask("GET", f"/v1/posts/{post}")).status == 404
    assert (await other.get(f"/v1/posts?author_profile_id={author.id}"))["items"] == []
    assert (await other.ask("PUT", f"/v1/likes/post/{post}")).status == 404
    assert (await author.ask("POST", "/v1/posts", {"images": [IMAGE]})).status == 403
    await world.react(status_changed(author.id, "active", 4))  # old news
    assert (await other.ask("GET", f"/v1/posts/{post}")).status == 404
    await world.react(status_changed(author.id, "active", 6))
    assert (await other.ask("GET", f"/v1/posts/{post}")).status == 200


async def test_what_is_refused(world: World) -> None:
    author, other = world.person(), world.person()
    wrong: list[dict[str, object]] = [
        {"images": []},
        {"images": [IMAGE] * 11},
        {"images": [IMAGE | {"content_type": "image/gif"}]},
        {"images": [IMAGE], "caption": "x" * 2001},
        {"images": [IMAGE], "caption": "a\0b"},
    ]
    for body in wrong:
        assert (await author.ask("POST", "/v1/posts", body)).status == 400
    good = {"images": [IMAGE]}
    assert (await author.ask("POST", "/v1/posts", good, acting=other.id)).status == 403
    assert (await world.visitor.ask("POST", "/v1/posts", good)).status in {400, 401}
    post, _ = await author.start_post()
    assert (await other.ask("POST", f"/v1/posts/{post}/complete")).status == 404


async def test_while_profile_is_down_people_can_read_but_not_write(world: World) -> None:
    author, reader = world.person(), world.person()
    post = await author.post()
    waiting, _ = await author.start_post()
    concert = await world.concert()
    world.profile.is_down = True
    before = world.db.value("SELECT count(*) FROM outbox_events")
    for method, path, body in (
        ("POST", "/v1/posts", {"images": [IMAGE]}),
        ("POST", f"/v1/posts/{waiting}/complete", None),
        ("DELETE", f"/v1/posts/{post}", None),
        ("PUT", f"/v1/likes/post/{post}", None),
        ("DELETE", f"/v1/likes/post/{post}", None),
        ("PUT", f"/v1/follows/profile/{author.id}", None),
        ("PUT", f"/v1/follows/concert/{concert}", None),
        ("DELETE", f"/v1/follows/profile/{author.id}", None),
    ):
        assert (await reader.ask(method, path, body)).status == 503, path
    assert (await reader.comment(post)).status == 503
    assert world.db.value("SELECT count(*) FROM outbox_events") == before

    assert (await reader.get(f"/v1/posts/{post}"))["id"] == post
    assert await reader.get(f"/v1/posts?author_profile_id={author.id}")
    assert await reader.get(f"/v1/comments?target_type=post&target_id={post}")
    assert not (await world.seen(reader, "post", post))["liked"]


async def test_abandoned_uploads_are_removed(world: World) -> None:
    author = world.person()
    old, _ = await author.start_post()
    new, _ = await author.start_post()
    done = await author.post()
    world.db.run(
        "UPDATE posts SET created_at = now() - interval '3 days' WHERE id = ANY(%s)",
        [uuid.UUID(old), uuid.UUID(done)],
    )
    async with world.database.transaction() as conn:
        assert (await conn.execute(posts.CLEAN)).rowcount == 1
    assert (await author.ask("GET", f"/v1/posts/{old}")).status == 404
    for kept in (new, done):
        assert (await author.ask("GET", f"/v1/posts/{kept}")).status == 200


async def test_without_storage_only_posting_is_off(world: World) -> None:
    port, stop = free_port(), asyncio.Event()
    app = api.create(world.database, verifier(Auth()), None, None)  # type: ignore[arg-type]
    rest = HttpServer(app, port=port, host="127.0.0.1")
    task = asyncio.create_task(rest.run(stop))
    await rest.started.wait()
    author = world.person()
    normal, world.port = world.port, port
    assert (await author.ask("POST", "/v1/posts", {"images": [IMAGE]})).status == 503
    assert (await author.get(f"/v1/posts?author_profile_id={author.id}"))["items"] == []
    world.port = normal
    stop.set()
    await task
