"""counter-worker: adds up likes and follows, one batch at a time (decision 0008).

EventConsumer saves the event IDs in the same transaction, so nothing is counted twice.
"""

from collections import Counter
from collections.abc import Sequence
from uuid import UUID

from frikkinwave.events.v1.likes_pb2 import LikeEvent
from frikkinwave.events.v1.social_pb2 import SocialEvent
from frikkinwave_service.database import Connection
from google.protobuf.message import Message

from social_service.targets import kind_of

TOPICS: dict[str, type[Message]] = {"social.likes": LikeEvent, "social.events": SocialEvent}
type Changes = Counter[tuple[str, UUID]]

# In a fixed order, so that two workers cannot deadlock.
ADD_LIKES = """
    INSERT INTO like_counts AS t (target_type, target_id, count)
    SELECT type, id, change
    FROM unnest(%s::text[], %s::uuid[], %s::bigint[]) AS new (type, id, change)
    ORDER BY type, id
    ON CONFLICT (target_type, target_id) DO UPDATE SET count = t.count + excluded.count"""
ADD_FOLLOWERS = """
    INSERT INTO follower_counts AS t (target_type, target_id, count)
    SELECT type, id, change
    FROM unnest(%s::text[], %s::uuid[], %s::bigint[]) AS new (type, id, change)
    ORDER BY type, id
    ON CONFLICT (target_type, target_id) DO UPDATE SET count = t.count + excluded.count"""


async def count(conn: Connection, events: Sequence[Message]) -> None:
    likes: Changes = Counter()
    followers: Changes = Counter()
    for event in events:
        if isinstance(event, LikeEvent):
            likes[kind_of(event.target), UUID(event.target.id)] += event.delta
        elif isinstance(event, SocialEvent):
            for fact, change in (("follow_added", 1), ("follow_removed", -1)):
                if event.WhichOneof("payload") == fact:
                    target = getattr(event, fact).target
                    followers[kind_of(target), UUID(target.id)] += change
    if any(likes.values()):
        await conn.execute(ADD_LIKES, _columns(likes))
    if any(followers.values()):
        await conn.execute(ADD_FOLLOWERS, _columns(followers))


def _columns(changes: Changes) -> tuple[list[str], list[UUID], list[int]]:
    changed = [(kind, target_id, by) for (kind, target_id), by in changes.items() if by]
    return (
        [kind for kind, _, _ in changed],
        [target_id for _, target_id, _ in changed],
        [by for _, _, by in changed],
    )
