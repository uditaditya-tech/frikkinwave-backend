"""What Social does when another service announces something."""

from collections.abc import Sequence
from uuid import UUID

from frikkinwave.common.v1.types_pb2 import ProfileStatus
from frikkinwave.events.v1.concert_pb2 import ConcertEvent
from frikkinwave.events.v1.media_pb2 import MediaEvent
from frikkinwave.events.v1.news_pb2 import NewsEvent
from frikkinwave.events.v1.profile_pb2 import ProfileEvent
from frikkinwave_service.database import Connection, fetch_all
from frikkinwave_service.locks import lock_alone
from google.protobuf.message import Message

from social_service import comments, events, posts

TOPICS: dict[str, type[Message]] = {
    "profile.events": ProfileEvent,
    "media.events": MediaEvent,
    "concert.events": ConcertEvent,
    "news.events": NewsEvent,
}


async def react(conn: Connection, messages: Sequence[Message]) -> None:
    for message in messages:
        if isinstance(message, ProfileEvent):
            await _profile(conn, message)
        elif isinstance(message, MediaEvent):
            await posts.checked(conn, message)
        elif isinstance(message, ConcertEvent):
            # Every concert event carries the concert, even a cancellation.
            fact = getattr(message, str(message.WhichOneof("payload")))
            await _know(conn, "concert", UUID(fact.concert.id))
        elif isinstance(message, NewsEvent):
            await _news(conn, message)


async def _know(conn: Connection, kind: str, target_id: UUID) -> None:
    await conn.execute(
        "INSERT INTO known_targets (target_type, target_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
        (kind, target_id),
    )


async def _news(conn: Connection, event: NewsEvent) -> None:
    match event.WhichOneof("payload"):
        case "news_story_published":
            await _know(conn, "news_story", UUID(event.news_story_published.story.id))
        case "news_story_updated":
            await _know(conn, "news_story", UUID(event.news_story_updated.story.id))
        case "news_story_removed":
            await conn.execute(
                "DELETE FROM known_targets WHERE target_type = 'news_story' AND target_id = %s",
                (UUID(event.news_story_removed.story_id),),
            )


async def _profile(conn: Connection, event: ProfileEvent) -> None:
    match event.WhichOneof("payload"):
        case "profile_blocked":
            blocked = event.profile_blocked
            await _block(conn, UUID(blocked.blocker_profile_id), UUID(blocked.blocked_profile_id))
        case "profile_unblocked":
            unblocked = event.profile_unblocked
            await conn.execute(
                "DELETE FROM blocks WHERE blocker_profile_id = %s AND blocked_profile_id = %s",
                (UUID(unblocked.blocker_profile_id), UUID(unblocked.blocked_profile_id)),
            )
        case "profile_status_changed":
            changed = event.profile_status_changed
            await _status(
                conn, UUID(changed.profile_id), changed.status, event.metadata.aggregate_version
            )


async def _block(conn: Connection, blocker: UUID, blocked: UUID) -> None:
    """Whoever is blocked is not told: FollowRemoved never notifies anyone."""
    await lock_alone(conn, blocker, blocked)
    await conn.execute(
        """INSERT INTO blocks (blocker_profile_id, blocked_profile_id) VALUES (%s, %s)
           ON CONFLICT DO NOTHING""",
        (blocker, blocked),
    )
    for row in await fetch_all(
        conn,
        """DELETE FROM follows WHERE target_type = 'profile'
             AND (follower_profile_id, target_id) IN ((%(a)s, %(b)s), (%(b)s, %(a)s))
           RETURNING follower_profile_id, target_id""",
        a=blocker,
        b=blocked,
    ):
        await events.unfollowed(conn, row["follower_profile_id"], "profile", row["target_id"])


async def _status(
    conn: Connection, profile_id: UUID, status: "ProfileStatus.ValueType", version: int
) -> None:
    await lock_alone(conn, profile_id)
    if status in {ProfileStatus.PROFILE_STATUS_ACTIVE, ProfileStatus.PROFILE_STATUS_INACTIVE}:
        await conn.execute(
            """DELETE FROM unavailable_profiles
               WHERE profile_id = %s AND version < %s AND status = 'hidden'""",
            (profile_id, version),
        )
        return
    deleted = status == ProfileStatus.PROFILE_STATUS_DELETED
    await conn.execute(
        """INSERT INTO unavailable_profiles AS t (profile_id, status, version) VALUES (%s, %s, %s)
           ON CONFLICT (profile_id) DO UPDATE
           SET status = excluded.status, version = excluded.version, updated_at = now()
           WHERE t.version < excluded.version""",
        (profile_id, "deleted" if deleted else "hidden", version),
    )
    if deleted:
        await _erase(conn, profile_id)


async def _erase(conn: Connection, profile_id: UUID) -> None:
    """Everything this profile wrote, liked or followed, and everyone who followed it."""
    for case in await fetch_all(
        conn,
        """SELECT p.id FROM report_cases c JOIN posts p ON p.id = c.target_id
           WHERE c.owner_profile_id = %(id)s AND c.target_type = 'post' AND c.status = 'open'
             AND p.deleted_at IS NOT NULL
           ORDER BY p.id FOR UPDATE OF p""",
        id=profile_id,
    ):
        await posts.delete_files(conn, case["id"])
    for post in await fetch_all(
        conn,
        """SELECT id, author_profile_id, status FROM posts
           WHERE author_profile_id = %(id)s AND deleted_at IS NULL
           ORDER BY id FOR UPDATE""",
        id=profile_id,
    ):
        await posts.remove(conn, post, even_if_reported=True)
    for comment in await fetch_all(
        conn,
        """SELECT id, target_type, target_id FROM comments
           WHERE author_profile_id = %(id)s AND deleted_at IS NULL
           ORDER BY id FOR UPDATE""",
        id=profile_id,
    ):
        await comments.remove(conn, comment)
    for like in await fetch_all(
        conn,
        "DELETE FROM likes WHERE profile_id = %(id)s RETURNING target_type, target_id",
        id=profile_id,
    ):
        await events.like_changed(conn, like["target_type"], like["target_id"], -1)
    for follow in await fetch_all(
        conn,
        "DELETE FROM follows WHERE follower_profile_id = %(id)s RETURNING target_type, target_id",
        id=profile_id,
    ):
        await events.unfollowed(conn, profile_id, follow["target_type"], follow["target_id"])
    await conn.execute(
        "UPDATE report_cases SET evidence = NULL WHERE owner_profile_id = %s", (profile_id,)
    )
    # Not announced one by one: there may be very many, and every service hears that
    # this profile is gone.
    await conn.execute(
        "DELETE FROM follows WHERE target_type = 'profile' AND target_id = %s", (profile_id,)
    )
    await conn.execute(
        "DELETE FROM follower_counts WHERE target_type = 'profile' AND target_id = %s",
        (profile_id,),
    )
    await conn.execute(
        "DELETE FROM blocks WHERE blocker_profile_id = %s OR blocked_profile_id = %s",
        (profile_id, profile_id),
    )
