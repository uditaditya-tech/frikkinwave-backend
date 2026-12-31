"""Keeps the index up to date from events, and rebuilds it from search.reindex.

    event --> its words are searchable at once --> its meaning follows a moment later
                                                   (meaning.py)

Kafka may deliver an event twice, so everything here can be done again. Events about one
thing arrive in order. A copy from search.reindex may be older than what is here, so it
is written only over something older.
"""

from datetime import UTC, datetime
from uuid import UUID

import grpc
from frikkinwave.common.v1.types_pb2 import ProfileStatus
from frikkinwave.events.v1.concert_pb2 import ConcertEvent
from frikkinwave.events.v1.metadata_pb2 import EventMetadata
from frikkinwave.events.v1.news_pb2 import NewsEvent
from frikkinwave.events.v1.opportunity_pb2 import OpportunityEvent
from frikkinwave.events.v1.profile_pb2 import ProfileEvent, ProfileStatusChanged
from frikkinwave.events.v1.social_pb2 import SocialEvent
from frikkinwave.jobs.v1.search_reindex_pb2 import SearchReindexJob
from frikkinwave.profile.v1.profile_service_pb2 import BatchGetProfilesRequest
from frikkinwave.profile.v1.profile_service_pb2_grpc import ProfileServiceStub
from frikkinwave_service.rpc import REFUSE, call
from google.protobuf.message import Message
from qdrant_client import models

from search_service import documents
from search_service.documents import Found, Place, number
from search_service.index import PROFILES, Index, any_of, before, match, older_than, these

TOPICS: dict[str, type[Message]] = {
    "profile.events": ProfileEvent,
    "social.events": SocialEvent,
    "concert.events": ConcertEvent,
    "opportunity.events": OpportunityEvent,
    "news.events": NewsEvent,
    "search.reindex": SearchReindexJob,
}


class Indexer:
    def __init__(self, index: Index, profile: grpc.aio.Channel, *, deadline: float = 2) -> None:
        self._index = index
        self._profile = ProfileServiceStub(profile)
        self._deadline = deadline

    async def handle(self, message: Message) -> None:
        match message:
            case ProfileEvent():
                await self._profile_event(message)
            case SocialEvent():
                await self._social_event(message)
            case ConcertEvent():
                await self._concert_event(message)
            case OpportunityEvent():
                await self._opportunity_event(message)
            case NewsEvent():
                await self._news_event(message)
            case SearchReindexJob():
                await self._copy(message)

    # --- One topic each ---

    async def _profile_event(self, event: ProfileEvent) -> None:
        match event.WhichOneof("payload"):
            case "profile_created":
                await self.put(documents.profile(event.metadata, event.profile_created.profile))
            case "profile_updated":
                found = documents.profile(event.metadata, event.profile_updated.profile)
                await self.put(found)
                assert found.place is not None  # noqa: S101 - every profile has one
                await self._move(found.id, found.place)
            case "profile_status_changed":
                await self._status(event.metadata, event.profile_status_changed)

    async def _social_event(self, event: SocialEvent) -> None:
        match event.WhichOneof("payload"):
            case "post_published":
                found = documents.post(event.metadata, event.post_published)
                # Posts have no version, only the clock of whichever pod wrote them. So the
                # order of the events counts, not their times.
                await self.put(found, always=True)
            case "post_deleted":
                await self._forget(event.post_deleted.post_id, event.metadata, always=True)

    async def _concert_event(self, event: ConcertEvent) -> None:
        match event.WhichOneof("payload"):
            case "concert_created":
                await self.put(documents.concert(event.metadata, event.concert_created.concert))
            case "concert_updated":
                await self.put(documents.concert(event.metadata, event.concert_updated.concert))
            case "concert_cancelled":
                await self._forget(event.concert_cancelled.concert.id, event.metadata)

    async def _opportunity_event(self, event: OpportunityEvent) -> None:
        match event.WhichOneof("payload"):
            case "opportunity_posted":
                one = event.opportunity_posted.opportunity
                await self.put(documents.opportunity(event.metadata, one))
            case "opportunity_updated":
                one = event.opportunity_updated.opportunity
                await self.put(documents.opportunity(event.metadata, one))
            case "opportunity_closed":
                await self._forget(event.opportunity_closed.opportunity_id, event.metadata)

    async def _news_event(self, event: NewsEvent) -> None:
        match event.WhichOneof("payload"):
            case "news_story_published":
                await self.put(documents.news(event.metadata, event.news_story_published.story))
            case "news_story_updated":
                await self.put(documents.news(event.metadata, event.news_story_updated.story))
            case "news_story_removed":
                await self._forget(event.news_story_removed.story_id, event.metadata)

    async def _copy(self, job: SearchReindexJob) -> None:
        match job.WhichOneof("document"):
            case "profile":
                await self.put(documents.profile(job.metadata, job.profile))
            case "post":
                await self.put(documents.post(job.metadata, job.post))
            case "concert":
                await self.put(documents.concert(job.metadata, job.concert))
            case "opportunity":
                await self.put(documents.opportunity(job.metadata, job.opportunity))
            case "news_story":
                await self.put(documents.news(job.metadata, job.news_story))

    # --- What they do ---

    async def put(self, found: Found, *, always: bool = False) -> None:
        old = (await self._index.load([found.id])).get(found.id, {})
        if old and not always and old["version"] >= found.version:
            return
        place = found.place
        if place is None and found.author:
            place = await self._place_of(found.author)
        active_at = max(found.made_at, _time(old.get("active_at")) or found.made_at)
        payload = {
            "kind": found.kind,
            "author_id": str(found.author) if found.author else None,
            "instrument_ids": found.instruments,
            "genre_ids": found.genres,
            "active_at": active_at.isoformat(),
            "expires_at": found.expires_at.isoformat() if found.expires_at else None,
            "version": found.version,
            "text_hash": found.text_hash,
            "card": found.card,
            **(place or Place()).fields(),
        }
        if found.kind in PROFILES:
            payload["hidden"] = found.is_hidden
        elif "hidden" not in old:
            # Its author may be hidden. Then the results leave it out, because they ask.
            payload["hidden"] = False
        newer = None if always else older_than(found.version)
        if old.get("text_hash") == found.text_hash:
            # The text is the same, so its meaning is too, and is not paid for again.
            where = models.Filter(must=[these([found.id]), *([newer] if newer else [])])
            await self._index.change(payload, where)
        else:
            payload = {"hidden": old.get("hidden", False)} | payload
            payload |= {"text": found.text, "waiting": bool(found.text)}
            only_if = models.Filter(must=[newer]) if newer else None
            await self._index.put(found.id, payload, found.text, only_if)
        if found.kind not in PROFILES and found.author:
            await self._was_active([found.author, *found.bands], found.made_at)

    async def _forget(self, thing: str, metadata: EventMetadata, *, always: bool = False) -> None:
        payload = {"gone_at": datetime.now(UTC).isoformat(), "version": number(metadata)}
        only_if = None if always else models.Filter(must=[older_than(number(metadata))])
        await self._index.put(UUID(thing), payload, "", only_if)

    async def _status(self, metadata: EventMetadata, change: ProfileStatusChanged) -> None:
        profile = UUID(change.profile_id)
        by_them = match("author_id", change.profile_id)
        if change.status == ProfileStatus.PROFILE_STATUS_DELETED:
            await self._forget(change.profile_id, metadata)
            await self._index.remove(models.Filter(must=[by_them]))
            return
        is_active = change.status == ProfileStatus.PROFILE_STATUS_ACTIVE
        await self._index.change(
            {"version": number(metadata)},
            models.Filter(must=[these([profile]), older_than(number(metadata))]),
        )
        await self._index.change({"hidden": not is_active}, models.Filter(must=[by_them]))
        if is_active:
            # What was added meanwhile could not learn where its author is.
            await self._move(profile, await self._place_of(profile))

    async def _move(self, author: UUID, place: Place) -> None:
        await self._index.change(
            place.fields(), models.Filter(must=[match("author_id", str(author))])
        )

    async def _was_active(self, profiles: list[UUID], when: datetime) -> None:
        await self._index.change(
            {"active_at": when.isoformat()},
            models.Filter(
                must=[these(profiles), any_of("kind", PROFILES), before("active_at", when)]
            ),
        )

    async def _place_of(self, author: UUID) -> Place:
        """Nowhere, if the profile is hidden or gone."""
        answer = await call(
            self._profile.BatchGetProfiles,
            BatchGetProfilesRequest(profile_ids=[str(author)]),
            deadline=self._deadline,
            on_failure=REFUSE,
        )
        return Place.of(answer.profiles[0].location) if answer.profiles else Place()


def _time(text: str | None) -> datetime | None:
    return datetime.fromisoformat(text) if text else None
