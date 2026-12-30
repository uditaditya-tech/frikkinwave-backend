"""Turns events into feed items, and keeps them up to date.

Order matters only for one thing at a time, and its events share a Kafka key. A thing
that was never shared has no item, so its later events change nothing.
"""

import json
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from frikkinwave.common.v1.types_pb2 import ProfileStatus
from frikkinwave.events.v1.concert_pb2 import ConcertEvent, ConcertSnapshot
from frikkinwave.events.v1.news_pb2 import NewsEvent, NewsStorySnapshot
from frikkinwave.events.v1.opportunity_pb2 import (
    OpportunityEvent,
    OpportunitySnapshot,
    OpportunityType,
)
from frikkinwave.events.v1.profile_pb2 import ProfileEvent, ProfileSnapshot
from frikkinwave.events.v1.social_pb2 import FollowAdded, FollowRemoved, SocialEvent
from frikkinwave_service.database import Connection, fetch_all, fetch_one
from google.protobuf.message import Message
from google.protobuf.timestamp_pb2 import Timestamp

from feed_service.items import Item, Items, remove
from feed_service.others import Followed, Others, followed, place

TOPICS: dict[str, type[Message]] = {
    "profile.events": ProfileEvent,
    "social.events": SocialEvent,
    "concert.events": ConcertEvent,
    "opportunity.events": OpportunityEvent,
    "news.events": NewsEvent,
}
FOR_A_NEW_FOLLOWER = 20


def at(time: Timestamp) -> datetime:
    return time.ToDatetime(tzinfo=UTC)


class Filler:
    def __init__(self, others: Others, follower_limit: int | None) -> None:
        self._others = others
        self._items = Items(others, follower_limit)

    async def fill(self, conn: Connection, events: Sequence[Message]) -> None:
        for event in events:
            if isinstance(event, ProfileEvent):
                await self._profile(conn, event)
            elif isinstance(event, SocialEvent):
                await self._social(conn, event)
            elif isinstance(event, ConcertEvent):
                await self._concert(conn, event)
            elif isinstance(event, OpportunityEvent):
                await self._opportunity(conn, event)
            elif isinstance(event, NewsEvent):
                await self._news(conn, event)

    # --- Profiles ---

    async def _profile(self, conn: Connection, event: ProfileEvent) -> None:
        match event.WhichOneof("payload"):
            case "profile_created" if event.profile_created.share_to_feed:
                profile = event.profile_created.profile
                me = UUID(profile.id)
                item = Item(
                    "profile_created",
                    "profile",
                    me,
                    at(event.metadata.occurred_at),
                    actor=me,
                    audiences=(("profile", me),),
                    place=place(profile.location),
                )
                await self._items.add(conn, event.metadata.event_id, item)
            case "profile_updated":
                await _move(conn, event.profile_updated.profile)
            case "profile_status_changed":
                changed = event.profile_status_changed
                # Hiding can be undone. Hidden profiles are left out when a feed is read.
                if changed.status == ProfileStatus.PROFILE_STATUS_DELETED:
                    await _erase(conn, UUID(changed.profile_id))
            case "performance_video_added" if event.performance_video_added.share_to_feed:
                video = event.performance_video_added
                me = UUID(video.profile_id)
                item = Item(
                    "video",
                    "video",
                    UUID(video.video_id),
                    at(event.metadata.occurred_at),
                    actor=me,
                    audiences=(("profile", me),),
                    place=await self._others.place_of(me),
                    payload={"youtube_video_id": video.youtube_video_id, "title": video.title},
                )
                await self._items.add(conn, event.metadata.event_id, item)
            case "performance_video_removed":
                await remove(conn, "video", UUID(event.performance_video_removed.video_id))
            case "member_joined" if event.member_joined.share_to_feed:
                joined = event.member_joined
                band, musician = UUID(joined.band_id), UUID(joined.musician_id)
                item = Item(
                    "member_joined",
                    "profile",
                    musician,
                    at(event.metadata.occurred_at),
                    actor=band,
                    audiences=(("profile", band), ("profile", musician)),
                    place=await self._others.place_of(band),
                )
                await self._items.add(conn, event.metadata.event_id, item)
            case "member_left":
                left = event.member_left
                await remove(conn, "profile", UUID(left.musician_id), UUID(left.band_id))
            case "profile_blocked":
                await conn.execute(
                    """INSERT INTO viewer_blocks (blocker_profile_id, blocked_profile_id)
                       VALUES (%s, %s) ON CONFLICT DO NOTHING""",
                    (
                        UUID(event.profile_blocked.blocker_profile_id),
                        UUID(event.profile_blocked.blocked_profile_id),
                    ),
                )
            case "profile_unblocked":
                await conn.execute(
                    """DELETE FROM viewer_blocks
                       WHERE blocker_profile_id = %s AND blocked_profile_id = %s""",
                    (
                        UUID(event.profile_unblocked.blocker_profile_id),
                        UUID(event.profile_unblocked.blocked_profile_id),
                    ),
                )

    # --- Posts and follows ---

    async def _social(self, conn: Connection, event: SocialEvent) -> None:
        match event.WhichOneof("payload"):
            case "post_published":
                post = event.post_published
                author = UUID(post.author_profile_id)
                item = Item(
                    "post",
                    "post",
                    UUID(post.post_id),
                    at(post.published_at),
                    actor=author,
                    audiences=(("profile", author),),
                    place=await self._others.place_of(author),
                )
                await self._items.add(conn, event.metadata.event_id, item)
            case "post_deleted":
                await remove(conn, "post", UUID(event.post_deleted.post_id))
            case "follow_added":
                await _catch_up(conn, event.follow_added)
            case "follow_removed":
                await self._forget(conn, event.follow_removed)

    async def _forget(self, conn: Connection, fact: FollowRemoved) -> None:
        """Takes out what came only from this follow. A concert stays when another of its
        bands is still followed.
        """
        owner, gone = UUID(fact.follower_profile_id), followed(fact.target)
        rows = await fetch_all(
            conn,
            """SELECT e.feed_item_id, other.target_type, other.target_id
               FROM feed_entries e
               JOIN feed_item_audiences a
                 ON a.feed_item_id = e.feed_item_id AND a.target_type = %(type)s
                    AND a.target_id = %(id)s
               LEFT JOIN feed_item_audiences other
                 ON other.feed_item_id = e.feed_item_id AND other.delivery = 'fanout'
                    AND (other.target_type, other.target_id) <> (%(type)s, %(id)s)
               WHERE e.owner_profile_id = %(owner)s""",
            type=gone[0],
            id=gone[1],
            owner=owner,
        )
        reasons: dict[UUID, set[Followed]] = {row["feed_item_id"]: set() for row in rows}
        for row in rows:
            if row["target_type"]:
                reasons[row["feed_item_id"]].add((row["target_type"], row["target_id"]))
        kept = await self._others.still_followed(owner, sorted(set().union(*reasons.values())))
        await conn.execute(
            "DELETE FROM feed_entries WHERE owner_profile_id = %s AND feed_item_id = ANY(%s)",
            (owner, [item for item, why in reasons.items() if not why & kept]),
        )

    # --- Concerts ---

    async def _concert(self, conn: Connection, event: ConcertEvent) -> None:
        kind = event.WhichOneof("payload")
        if kind is None:
            return
        concert = getattr(event, kind).concert
        version = event.metadata.aggregate_version
        if kind == "concert_created":
            if event.concert_created.share_to_feed:
                where = await self._others.place_of(UUID(concert.venue_id))
                item = _concert_item("concert", concert, event, where)
                await self._items.add(conn, event.metadata.event_id, item)
        elif kind == "concert_reminder_due":
            await self._remind(conn, event, concert)
        else:
            is_moved = kind == "concert_updated" and event.concert_updated.HasField(
                "previous_starts_at"
            )
            await self._update_concert(
                conn, concert, version, is_moved=is_moved, is_cancelled=kind == "concert_cancelled"
            )

    async def _remind(
        self, conn: Connection, event: ConcertEvent, concert: ConcertSnapshot
    ) -> None:
        """Takes the place of the concert's earlier item, so that it appears once."""
        before = await fetch_one(
            conn,
            """UPDATE feed_items SET status = 'removed'
               WHERE subject_type = 'concert' AND subject_id = %(id)s AND status = 'active'
               RETURNING city_key, country""",
            id=UUID(concert.id),
        )
        if before:
            where = (before["city_key"], before["country"])
            item = _concert_item("concert_reminder", concert, event, where)
            await self._items.add(conn, event.metadata.event_id, item)

    async def _update_concert(
        self,
        conn: Connection,
        concert: ConcertSnapshot,
        version: int,
        *,
        is_moved: bool,
        is_cancelled: bool,
    ) -> None:
        item = await fetch_one(
            conn,
            """UPDATE feed_items
               SET subject_version = %(version)s, payload = %(payload)s, expires_at = %(starts)s,
                   -- A moved concert gets a new reminder later. Until then this is none.
                   type = CASE WHEN %(moved)s THEN 'concert' ELSE type END
               WHERE subject_type = 'concert' AND subject_id = %(id)s AND status = 'active'
                 AND subject_version < %(version)s
               RETURNING id, occurred_at""",
            version=version,
            payload=json.dumps(_concert_payload(concert, is_cancelled=is_cancelled)),
            starts=at(concert.starts_at),
            moved=is_moved,
            id=UUID(concert.id),
        )
        if item is None:
            return
        rows = await fetch_all(
            conn,
            "SELECT target_type, target_id FROM feed_item_audiences WHERE feed_item_id = %(id)s",
            id=item["id"],
        )
        before = {(row["target_type"], row["target_id"]) for row in rows}
        now = _concert_audiences(concert)
        for kind, gone in before.difference(now):
            await conn.execute(
                """DELETE FROM feed_item_audiences
                   WHERE feed_item_id = %s AND target_type = %s AND target_id = %s""",
                (item["id"], kind, gone),
            )
        new = [audience for audience in now if audience not in before]
        await self._items.add_audiences(conn, item["id"], item["occurred_at"], new)

    # --- Auditions and jams ---

    async def _opportunity(self, conn: Connection, event: OpportunityEvent) -> None:
        match event.WhichOneof("payload"):
            case "opportunity_posted" if event.opportunity_posted.share_to_feed:
                post = event.opportunity_posted.opportunity
                author = UUID(post.author_profile_id)
                is_audition = post.type == OpportunityType.OPPORTUNITY_TYPE_AUDITION
                item = Item(
                    "audition" if is_audition else "jam",
                    "opportunity",
                    UUID(post.id),
                    at(event.metadata.occurred_at),
                    actor=author,
                    audiences=(("profile", author),),
                    place=await self._others.place_of(author),
                    payload=_opportunity_payload(post),
                    expires_at=at(post.closes_at),
                    version=event.metadata.aggregate_version,
                )
                await self._items.add(conn, event.metadata.event_id, item)
            case "opportunity_updated":
                post = event.opportunity_updated.opportunity
                await _update(
                    conn,
                    "opportunity",
                    UUID(post.id),
                    event.metadata.aggregate_version,
                    _opportunity_payload(post),
                    at(post.closes_at),
                )
            case "opportunity_closed":
                await remove(conn, "opportunity", UUID(event.opportunity_closed.opportunity_id))

    # --- News ---

    async def _news(self, conn: Connection, event: NewsEvent) -> None:
        match event.WhichOneof("payload"):
            case "news_story_published":
                story = event.news_story_published.story
                item = Item(
                    "news",
                    "news_story",
                    UUID(story.id),
                    at(story.published_at),
                    place=(None, story.country or None),
                    genre_ids=tuple(UUID(genre) for genre in story.genre_ids),
                    payload=_news_payload(story),
                    expires_at=at(story.expires_at),
                    version=event.metadata.aggregate_version,
                )
                await self._items.add(conn, event.metadata.event_id, item)
            case "news_story_updated":
                story = event.news_story_updated.story
                version = event.metadata.aggregate_version
                await conn.execute(
                    """UPDATE feed_items SET country = %s, genre_ids = %s
                       WHERE subject_type = 'news_story' AND subject_id = %s
                         AND status = 'active' AND subject_version < %s""",
                    (
                        story.country or None,
                        [UUID(genre) for genre in story.genre_ids],
                        UUID(story.id),
                        version,
                    ),
                )
                payload, until = _news_payload(story), at(story.expires_at)
                await _update(conn, "news_story", UUID(story.id), version, payload, until)
            case "news_story_removed":
                await remove(conn, "news_story", UUID(event.news_story_removed.story_id))


def _concert_payload(concert: ConcertSnapshot, *, is_cancelled: bool = False) -> dict[str, Any]:
    return {
        "title": concert.title,
        "starts_at": at(concert.starts_at).isoformat(),
        "time_zone": concert.time_zone,
        "status": "cancelled" if is_cancelled else "scheduled",
        "performer_band_ids": list(concert.performer_band_ids),
    }


def _concert_audiences(concert: ConcertSnapshot) -> tuple[Followed, ...]:
    people = (concert.venue_id, *concert.performer_band_ids)
    return ("concert", UUID(concert.id)), *(("profile", UUID(one)) for one in people)


def _concert_item(
    kind: str, concert: ConcertSnapshot, event: ConcertEvent, where: tuple[str | None, str | None]
) -> Item:
    return Item(
        kind,
        "concert",
        UUID(concert.id),
        at(event.metadata.occurred_at),
        actor=UUID(concert.venue_id),
        audiences=_concert_audiences(concert),
        place=where,
        payload=_concert_payload(concert),
        expires_at=at(concert.starts_at),
        version=event.metadata.aggregate_version,
    )


def _opportunity_payload(post: OpportunitySnapshot) -> dict[str, Any]:
    return {"title": post.title, "closes_at": at(post.closes_at).isoformat()}


def _news_payload(story: NewsStorySnapshot) -> dict[str, Any]:
    sources = [{"name": source.name, "url": source.url} for source in story.sources]
    return {"headline": story.headline, "sources": sources}


async def _update(
    conn: Connection,
    subject_type: str,
    subject_id: UUID,
    version: int,
    payload: dict[str, Any],
    expires_at: datetime,
) -> None:
    await conn.execute(
        """UPDATE feed_items SET payload = %s, expires_at = %s, subject_version = %s
           WHERE subject_type = %s AND subject_id = %s AND status = 'active'
             AND subject_version < %s""",
        (json.dumps(payload), expires_at, version, subject_type, subject_id, version),
    )


async def _move(conn: Connection, profile: ProfileSnapshot) -> None:
    """A corrected city must not leave a new jam pad in the wrong one."""
    city, country = place(profile.location)
    await conn.execute(
        """UPDATE feed_items SET city_key = %(city)s, country = %(country)s
           WHERE actor_profile_id = %(id)s AND status = 'active'
             AND (city_key, country) IS DISTINCT FROM (%(city)s, %(country)s)""",
        {"city": city, "country": country, "id": UUID(profile.id)},
    )


async def _erase(conn: Connection, profile_id: UUID) -> None:
    await conn.execute(
        """UPDATE feed_items SET status = 'removed', payload = '{}'
           WHERE actor_profile_id = %(id)s OR (subject_type = 'profile' AND subject_id = %(id)s)""",
        {"id": profile_id},
    )
    await conn.execute("DELETE FROM feed_entries WHERE owner_profile_id = %s", (profile_id,))
    await conn.execute(
        "DELETE FROM viewer_blocks WHERE blocker_profile_id = %s OR blocked_profile_id = %s",
        (profile_id, profile_id),
    )


async def _catch_up(conn: Connection, fact: FollowAdded) -> None:
    """The newest copied items. The others are found when the feed is opened anyway.

    An item that is being added right now is not missed: its followers are listed only
    after it is saved, and by then this one is among them.
    """
    kind, found = followed(fact.target)
    await conn.execute(
        """INSERT INTO feed_entries (owner_profile_id, feed_item_id, occurred_at)
           SELECT %(owner)s, a.feed_item_id, a.occurred_at
           FROM feed_item_audiences a JOIN feed_items i ON i.id = a.feed_item_id
           WHERE a.target_type = %(type)s AND a.target_id = %(id)s AND a.delivery = 'fanout'
             AND i.status = 'active' AND (i.expires_at IS NULL OR i.expires_at > now())
           ORDER BY a.occurred_at DESC LIMIT %(most)s
           ON CONFLICT DO NOTHING""",
        {
            "owner": UUID(fact.follower_profile_id),
            "type": kind,
            "id": found,
            "most": FOR_A_NEW_FOLLOWER,
        },
    )
