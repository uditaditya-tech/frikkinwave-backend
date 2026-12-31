"""What is searchable about each thing. Built from events, so only from what is public.

Never here: DMs, comments, applications, files, jam invites, a jam pad's private address.
"""

from dataclasses import dataclass, field
from datetime import UTC, datetime
from hashlib import sha256
from typing import Any
from uuid import UUID

from frikkinwave.common.v1.types_pb2 import ProfileStatus, ProfileType, PublicLocation
from frikkinwave.events.v1.concert_pb2 import ConcertSnapshot
from frikkinwave.events.v1.metadata_pb2 import EventMetadata
from frikkinwave.events.v1.news_pb2 import NewsStorySnapshot
from frikkinwave.events.v1.opportunity_pb2 import OpportunitySnapshot, OpportunityType
from frikkinwave.events.v1.profile_pb2 import ProfileSnapshot
from frikkinwave.events.v1.social_pb2 import PostPublished
from google.protobuf.timestamp_pb2 import Timestamp

# A model reads no more than a few thousand words, and longer texts cost more.
LONGEST = 6000
SNIPPET = 200


@dataclass(frozen=True, slots=True)
class Place:
    """key is written the same way however somebody typed the city. It is only compared."""

    city: str | None = None
    country: str | None = None

    @property
    def key(self) -> str | None:
        return city_key(self.city) if self.city else None

    @staticmethod
    def of(location: PublicLocation) -> "Place":
        return Place(" ".join(location.city.split()) or None, location.country or None)

    def fields(self) -> dict[str, Any]:
        return {"city": self.city, "city_key": self.key, "country": self.country}


def city_key(city: str) -> str:
    return " ".join(city.split()).casefold()


@dataclass(frozen=True, slots=True)
class Found:
    """One searchable thing."""

    id: UUID
    kind: str
    # Rises with every change. For posts, which have no number, the time of the event.
    version: int
    made_at: datetime
    text: str
    card: dict[str, Any]
    author: UUID | None = None  # the profile behind it; for a profile, itself
    place: Place | None = None  # None: where its author is
    expires_at: datetime | None = None
    instruments: list[str] = field(default_factory=list)
    genres: list[str] = field(default_factory=list)
    is_hidden: bool = False
    bands: list[UUID] = field(default_factory=list)  # who else is active because of it

    @property
    def text_hash(self) -> str:
        return sha256(self.text.encode()).hexdigest()


def number(metadata: EventMetadata) -> int:
    return metadata.aggregate_version or metadata.occurred_at.ToMicroseconds()


def profile(metadata: EventMetadata, one: ProfileSnapshot) -> Found:
    place = Place.of(one.location)
    return Found(
        id=UUID(one.id),
        kind=ProfileType.Name(one.type).removeprefix("PROFILE_TYPE_").lower(),
        version=number(metadata),
        made_at=_time(metadata.occurred_at),
        text=profile_text(
            one.display_name,
            one.bio,
            [item.name for item in one.instruments],
            [item.name for item in one.genres],
            place,
        ),
        card=_card(one.display_name, one.bio, one.avatar_key),
        author=UUID(one.id),
        place=place,
        instruments=[item.id for item in one.instruments],
        genres=[item.id for item in one.genres],
        is_hidden=one.status != ProfileStatus.PROFILE_STATUS_ACTIVE,
    )


def profile_text(
    name: str, bio: str, instruments: list[str], genres: list[str], place: Place
) -> str:
    where = ", ".join(part for part in (place.city, place.country) if part)
    return _text(name, bio, ", ".join(instruments), ", ".join(genres), where)


def post(metadata: EventMetadata, one: PostPublished) -> Found:
    return Found(
        id=UUID(one.post_id),
        kind="post",
        version=number(metadata),
        made_at=_time(one.published_at),
        text=_text(one.caption),
        card=_card("", one.caption, one.images[0].key if one.images else "")
        | {"image_width": min(one.images[0].widths) if one.images else None},
        author=UUID(one.author_profile_id),
    )


def concert(metadata: EventMetadata, one: ConcertSnapshot) -> Found:
    starts_at = _time(one.starts_at)
    return Found(
        id=UUID(one.id),
        kind="concert",
        version=number(metadata),
        made_at=_time(metadata.occurred_at),
        text=_text(one.title, one.description),
        card=_card(one.title, one.description) | {"starts_at": starts_at.isoformat()},
        author=UUID(one.venue_id),
        expires_at=starts_at,
        bands=[UUID(band) for band in one.performer_band_ids],
    )


def opportunity(metadata: EventMetadata, one: OpportunitySnapshot) -> Found:
    closes_at = _time(one.closes_at)
    return Found(
        id=UUID(one.id),
        kind=OpportunityType.Name(one.type).removeprefix("OPPORTUNITY_TYPE_").lower(),
        version=number(metadata),
        made_at=_time(metadata.occurred_at),
        text=_text(one.title, one.description),
        card=_card(one.title, one.description) | {"closes_at": closes_at.isoformat()},
        author=UUID(one.author_profile_id),
        expires_at=closes_at,
    )


def news(metadata: EventMetadata, one: NewsStorySnapshot) -> Found:
    return Found(
        id=UUID(one.id),
        kind="news",
        version=number(metadata),
        made_at=_time(one.published_at),
        text=_text(one.headline, ", ".join(one.artist_names)),
        card=_card(one.headline, ", ".join(source.name for source in one.sources))
        | {"news_url": one.sources[0].url if one.sources else None},
        place=Place(country=one.country or None),
        expires_at=_time(one.expires_at),
        genres=list(one.genre_ids),
    )


def _time(moment: Timestamp) -> datetime:
    return moment.ToDatetime(UTC)


def _text(*parts: str) -> str:
    return "\n".join(part.strip() for part in parts if part.strip())[:LONGEST]


def _card(title: str, text: str, image_key: str = "") -> dict[str, Any]:
    snippet = " ".join(text.split())
    if len(snippet) > SNIPPET:
        snippet = snippet[: SNIPPET - 1].rstrip() + "…"
    return {"title": title, "snippet": snippet, "image_key": image_key or None}
