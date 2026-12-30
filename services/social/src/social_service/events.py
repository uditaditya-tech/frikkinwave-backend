"""Facts that Social announces."""

import secrets
from uuid import UUID

from frikkinwave.events.v1.likes_pb2 import LikeEvent
from frikkinwave.events.v1.social_pb2 import FollowAdded, FollowRemoved, SocialEvent
from frikkinwave.jobs.v1.media_deletions_pb2 import MediaDeletionJob
from frikkinwave_service.database import Connection
from frikkinwave_service.outbox import announcer

from social_service.targets import target

announce = announcer("social")
SPREAD = 12  # as many as social.likes has partitions


async def publish(
    conn: Connection, key: object, event: SocialEvent, user: UUID | None = None
) -> None:
    await announce(
        conn,
        "social.events",
        event,
        aggregate_id=str(key),
        actor_user_id=str(user) if user else "",
    )


async def like_changed(conn: Connection, kind: str, target_id: UUID, delta: int) -> None:
    """The random number spreads one viral post over all partitions (decision 0008)."""
    await announce(
        conn,
        "social.likes",
        LikeEvent(target=target(kind, target_id), delta=delta),
        aggregate_id=str(target_id),
        key=f"{target_id}#{secrets.randbelow(SPREAD)}",
    )


async def followed(
    conn: Connection, follower: UUID, kind: str, target_id: UUID, user: UUID | None = None
) -> None:
    fact = FollowAdded(follower_profile_id=str(follower), target=target(kind, target_id))
    await publish(conn, target_id, SocialEvent(follow_added=fact), user)


async def unfollowed(
    conn: Connection, follower: UUID, kind: str, target_id: UUID, user: UUID | None = None
) -> None:
    fact = FollowRemoved(follower_profile_id=str(follower), target=target(kind, target_id))
    await publish(conn, target_id, SocialEvent(follow_removed=fact), user)


async def delete_images(conn: Connection, post_id: UUID, keys: list[str]) -> None:
    if keys:
        job = MediaDeletionJob(image_keys=keys)
        await announce(conn, "media.deletions", job, aggregate_id=str(post_id))
