"""Follows, likes and comments, and what bans, blocks and erasures do to them."""

import asyncio
import uuid

import pytest
from frikkinwave.events.v1.news_pb2 import (
    NewsEvent,
    NewsStoryPublished,
    NewsStoryRemoved,
    NewsStorySnapshot,
)
from frikkinwave.events.v1.profile_pb2 import ProfileEvent, ProfileUnblocked
from social_service import comments, follows, likes
from social_service.models import AddComment

from tests.fake_profile import blocked, status_changed
from tests.social.conftest import Person, World, approved

pytestmark = pytest.mark.anyio


async def test_following(world: World) -> None:
    fan, star = world.person(), world.person()
    concert = await world.concert()
    for path in (f"/v1/follows/profile/{star.id}", f"/v1/follows/concert/{concert}"):
        for _ in range(2):
            assert (await fan.ask("PUT", path)).status == 204
    assert world.facts(star.id) == ["follow_added"]
    first = await fan.get("/v1/follows?limit=1")
    second = await fan.get(f"/v1/follows?limit=1&cursor={first['next_cursor']}")
    found = {(i["target_type"], i["target_id"]) for i in first["items"] + second["items"]}
    assert found == {("profile", star.id), ("concert", concert)}
    assert second["next_cursor"] is None
    only = await fan.get("/v1/follows?target_type=concert")
    assert [item["target_id"] for item in only["items"]] == [concert]

    await world.count(star.id)
    seen = await world.seen(fan, "profile", star.id)
    assert (seen["follower_count"], seen["followed"]) == (1, True)
    for _ in range(2):
        assert (await fan.ask("DELETE", f"/v1/follows/profile/{star.id}")).status == 204
    assert world.facts(star.id) == ["follow_added", "follow_removed"]

    for path, status in (
        (f"/v1/follows/profile/{fan.id}", 400),
        (f"/v1/follows/profile/{uuid.uuid4()}", 404),
        (f"/v1/follows/concert/{uuid.uuid4()}", 404),
        (f"/v1/follows/post/{uuid.uuid4()}", 404),
    ):
        assert (await fan.ask("PUT", path)).status == status
    assert (await fan.ask("GET", "/v1/follows?cursor=nonsense")).status == 400


async def test_only_things_that_exist_can_be_liked(world: World) -> None:
    fan, story = world.person(), str(uuid.uuid4())
    path = f"/v1/likes/news_story/{story}"
    assert (await fan.ask("PUT", path)).status == 404
    published = NewsStoryPublished(story=NewsStorySnapshot(id=story))
    await world.react(NewsEvent(news_story_published=published))
    assert (await fan.ask("PUT", path)).status == 204
    assert (await fan.comment(story, kind="news_story")).status == 201
    await world.react(NewsEvent(news_story_removed=NewsStoryRemoved(story_id=story)))
    assert (await fan.comment(story, kind="news_story")).status == 404
    listed = await fan.get(f"/v1/comments?target_type=news_story&target_id={story}")
    assert listed["items"] == []
    assert (await fan.ask("DELETE", path)).status == 204


async def test_likes_count_once_per_person(world: World) -> None:
    author, *fans = [world.person() for _ in range(4)]
    post = await author.post()
    path = f"/v1/likes/post/{post}"
    await asyncio.gather(*(fan.ask("PUT", path) for fan in fans for _ in range(4)))
    await asyncio.gather(*(fans[0].ask("DELETE", path) for _ in range(4)))
    await world.count(post)
    assert (await world.seen(fans[1], "post", post)) == {
        "like_count": 2,
        "comment_count": 0,
        "follower_count": 0,
        "liked": True,
        "followed": False,
    }
    assert not (await world.seen(fans[0], "post", post))["liked"]
    assert not (await world.seen(world.visitor, "post", post))["liked"]


async def test_engagement_keeps_the_order_and_checks_the_viewer(world: World) -> None:
    author, stranger = world.person(), world.person()
    post, concert = await author.post(), await world.concert()
    path = f"/v1/engagement?target=concert:{concert}&target=post:{post}"
    found = await author.get(path)
    assert [item["target"] for item in found["items"]] == [f"concert:{concert}", f"post:{post}"]
    assert world.profile.stale_allowed
    assert (await stranger.ask("GET", path, acting=author.id)).status == 403
    for wrong in (
        "target=post:nonsense",
        "target=band:" + post,
        "",
        "&".join([f"target=post:{post}"] * 51),
    ):
        assert (await author.ask("GET", f"/v1/engagement?{wrong}")).status == 400


async def test_comments(world: World) -> None:
    author, fan, other = [world.person() for _ in range(3)]
    post = await author.post()
    body = {
        "client_comment_id": str(uuid.uuid4()),
        "target_type": "post",
        "target_id": post,
        "body": "  Great set  ",
    }
    made = await asyncio.gather(*(fan.ask("POST", "/v1/comments", body) for _ in range(5)))
    assert {answer.status for answer in made} == {201}
    assert len({answer.body["id"] for answer in made}) == 1
    first = made[0].body["id"]
    event = world.events(post)[-1].comment_added
    assert (event.body, event.target_owner_profile_id) == ("Great set", author.id)
    second = (await other.comment(post)).body["id"]

    async def shown() -> list[str]:
        listed = await fan.get(f"/v1/comments?target_type=post&target_id={post}")
        return [item["id"] for item in listed["items"]]

    assert await shown() == [second, first]
    assert (await fan.ask("DELETE", f"/v1/comments/{second}")).status == 403
    assert (await author.ask("DELETE", f"/v1/comments/{second}")).status == 204  # on their post
    assert (await fan.ask("DELETE", f"/v1/comments/{first}")).status == 204
    assert (await fan.ask("DELETE", f"/v1/comments/{first}")).status == 404
    assert (await fan.ask("POST", "/v1/comments", body)).status == 404  # a very late retry
    assert await shown() == []
    assert world.facts(post).count("comment_deleted") == 2
    for wrong in ("", "   ", "x" * 2001, "a\0"):
        assert (await fan.comment(post, wrong)).status == 400


async def test_a_hidden_persons_comments_are_neither_shown_nor_counted(world: World) -> None:
    author, fan = world.person(), world.person()
    post = await author.post()
    await fan.comment(post)
    await author.comment(post)
    await world.react(status_changed(fan.id, "hidden", 2))
    listed = await author.get(f"/v1/comments?target_type=post&target_id={post}")
    assert [item["author_profile_id"] for item in listed["items"]] == [author.id]
    assert (await world.seen(author, "post", post))["comment_count"] == 1


async def test_blocked_people_cannot_reach_each_other(world: World) -> None:
    one, two = world.person(), world.person()
    post = await one.post()
    world.profile.blocked.add(frozenset({one.id, two.id}))
    assert (await two.ask("PUT", f"/v1/likes/post/{post}")).status == 409
    assert (await two.comment(post)).status == 409
    assert (await two.ask("PUT", f"/v1/follows/profile/{one.id}")).status == 409
    assert (await one.ask("PUT", f"/v1/follows/profile/{two.id}")).status == 409


async def test_a_block_ends_follows_both_ways(world: World) -> None:
    one, two, three = [world.person() for _ in range(3)]
    for fan, star in ((one, two), (two, one), (three, one)):
        await fan.ask("PUT", f"/v1/follows/profile/{star.id}")
    await world.react(blocked(one.id, two.id))
    assert (await two.get("/v1/follows"))["items"] == []
    assert (await one.get("/v1/follows"))["items"] == []
    assert len((await three.get("/v1/follows"))["items"]) == 1
    assert "follow_removed" in world.facts(one.id)
    unblocked = ProfileUnblocked(blocker_profile_id=one.id, blocked_profile_id=two.id)
    await world.react(ProfileEvent(profile_unblocked=unblocked))
    assert (await two.get("/v1/follows"))["items"] == []  # not brought back
    assert (await two.ask("PUT", f"/v1/follows/profile/{one.id}")).status == 204


async def test_a_follow_allowed_just_before_a_block_does_not_stay(world: World) -> None:
    """Profile said yes, then the block arrived, and only then is the follow saved."""
    fan, star = world.person(), world.person()
    await world.react(blocked(star.id, fan.id))
    assert (await fan.ask("PUT", f"/v1/follows/profile/{star.id}")).status == 409


async def test_a_block_waits_for_a_follow_that_is_being_saved(world: World) -> None:
    fan, star = world.person(), world.person()
    assert fan.user
    async with world.database.transaction() as conn:
        ids = uuid.UUID(fan.id), "profile", uuid.UUID(star.id)
        await follows.follow(conn, fan.user, *ids)
        block = asyncio.create_task(world.react(blocked(star.id, fan.id)))
        await asyncio.wait([block], timeout=0.5)
        assert not block.done()
    await block
    assert (await fan.get("/v1/follows"))["items"] == []


async def test_erasing_a_profile(world: World) -> None:
    gone, other = world.person(), world.person()
    mine, theirs = await gone.post(caption="me"), await other.post()
    checking, (file,) = await gone.start_post()
    await gone.ask("POST", f"/v1/posts/{checking}/complete")
    await gone.comment(theirs, "personal")
    await gone.ask("PUT", f"/v1/likes/post/{theirs}")
    await gone.ask("PUT", f"/v1/follows/profile/{other.id}")
    await other.ask("PUT", f"/v1/follows/profile/{gone.id}")
    await world.react(status_changed(gone.id, "deleted", 9), status_changed(gone.id, "active", 10))

    assert world.facts(mine) == ["post_published", "post_deleted"]
    assert len(world.deleted_images(mine)) == 1
    await world.react(approved(checking, file))  # its check ended after the erasure
    assert world.deleted_images(checking) == [f"posts/{file}"]
    await world.count(theirs)
    await world.count(other.id)
    assert (await world.seen(other, "post", theirs))["like_count"] == 0
    assert (await world.seen(other, "post", theirs))["comment_count"] == 0
    assert (await world.seen(other, "profile", other.id))["follower_count"] == 0
    assert (await other.get("/v1/follows"))["items"] == []
    db, me = world.db, gone.id
    assert db.rows("SELECT 1 FROM likes WHERE profile_id = %s", me) == []
    assert db.rows("SELECT 1 FROM follows WHERE %s IN (follower_profile_id, target_id)", me) == []
    assert db.rows("SELECT DISTINCT caption FROM posts WHERE author_profile_id = %s", me) == [("",)]
    assert db.rows("SELECT body FROM comments WHERE author_profile_id = %s", me) == [("",)]


@pytest.mark.parametrize("what", ["like", "follow", "comment"])
async def test_a_write_that_crosses_an_erasure_leaves_nothing(world: World, what: str) -> None:
    """The write was allowed, but is not saved yet when the erasure begins."""
    gone, other = world.person(), world.person()
    post = await other.post()
    assert gone.user
    me, target = uuid.UUID(gone.id), uuid.UUID(post)

    async def write(person: Person) -> None:
        assert person.user
        async with world.database.transaction() as conn:
            if what == "like":
                await likes.like(conn, me, "post", target)
            elif what == "follow":
                await follows.follow(conn, person.user, me, "profile", uuid.UUID(other.id))
            else:
                sent = AddComment(
                    client_comment_id=uuid.uuid4(), target_type="post", target_id=target, body="x"
                )
                await comments.add(conn, person.user, me, sent)
            erase = asyncio.create_task(world.react(status_changed(gone.id, "deleted", 9)))
            await asyncio.wait([erase], timeout=0.5)
            assert not erase.done()
        await erase

    await write(gone)
    db = world.db
    assert db.rows("SELECT 1 FROM likes WHERE profile_id = %s", me) == []
    assert db.rows("SELECT 1 FROM follows WHERE follower_profile_id = %s", me) == []
    assert db.rows("SELECT 1 FROM comments WHERE author_profile_id = %s AND body <> ''", me) == []


async def test_a_comment_and_a_deletion_at_once(world: World) -> None:
    author, fan = world.person(), world.person()
    post = await author.post()
    assert fan.user
    sent = AddComment(
        client_comment_id=uuid.uuid4(), target_type="post", target_id=uuid.UUID(post), body="x"
    )
    async with world.database.transaction() as conn:
        await comments.add(conn, fan.user, uuid.UUID(fan.id), sent)
        deletion = asyncio.create_task(author.ask("DELETE", f"/v1/posts/{post}"))
        await asyncio.wait([deletion], timeout=0.5)
        assert not deletion.done()
    assert (await deletion).status == 204
    # Readers rely on this order: nothing about a post follows its deletion.
    assert world.facts(post)[-1] == "post_deleted"
