"""What clients may send. The same rules as contracts/openapi/profile.yaml."""

import re
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal, Self
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

ProfileType = Literal["musician", "band", "jampad", "venue"]
RequestKind = Literal["invite", "join_request", "past_member"]
RequestStatus = Literal["pending", "accepted", "rejected", "withdrawn", "expired", "cancelled"]

# Default of a field that may be left out but may not be null. Never read: only
# fields that were sent are used.
LEFT_OUT: Any = None


def _storable(text: str) -> str:
    if "\0" in text:
        raise ValueError("contains a character that cannot be stored")
    return text


def _unique[T](items: list[T]) -> list[T]:
    if len(set(items)) != len(items):
        raise ValueError("contains the same entry twice")
    return items


Name = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=80),
    AfterValidator(_storable),
]
Place = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=100),
    AfterValidator(_storable),
]
Address = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=300),
    AfterValidator(_storable),
]
Title = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=200),
    AfterValidator(_storable),
]
Bio = Annotated[
    str, StringConstraints(strip_whitespace=True, max_length=2000), AfterValidator(_storable)
]
Handle = Annotated[str, StringConstraints(pattern=r"^[a-z0-9_]{3,30}\z")]
Country = Annotated[str, StringConstraints(pattern=r"^[A-Z]{2}\z")]
IdList = Annotated[list[UUID], Field(max_length=20), AfterValidator(_unique)]
Latitude = Annotated[float, Field(ge=-90, le=90, allow_inf_nan=False)]
Longitude = Annotated[float, Field(ge=-180, le=180, allow_inf_nan=False)]
Capacity = Annotated[int, Field(ge=1, le=2_147_483_647)] | None


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class InstrumentInput(Input):
    instrument_id: UUID
    skill_level: Literal["beginner", "intermediate", "advanced", "professional"]


def _one_entry_each(items: list[InstrumentInput]) -> list[InstrumentInput]:
    _unique([item.instrument_id for item in items])
    return items


class MusicianInput(Input):
    experience_years: Annotated[int, Field(ge=0, le=100)] | None = None
    instruments: Annotated[
        list[InstrumentInput], Field(max_length=20), AfterValidator(_one_entry_each)
    ] = LEFT_OUT


class BandInput(Input):
    formed_on: date | None = None
    show_past_members: bool = LEFT_OUT
    accepts_join_requests: bool = LEFT_OUT


class HourlyRate(Input):
    amount: Annotated[str, StringConstraints(pattern=r"^\d{1,8}(\.\d{1,2})?\z")]
    currency: Annotated[str, StringConstraints(pattern=r"^[A-Z]{3}\z")]

    @property
    def decimal(self) -> Decimal:
        return Decimal(self.amount)


class JampadInput(Input):
    area: Place = LEFT_OUT
    address: Address = LEFT_OUT
    lat: Latitude = LEFT_OUT
    lng: Longitude = LEFT_OUT
    is_address_public: bool = LEFT_OUT
    hourly_rate: HourlyRate | None = None
    capacity: Capacity = None


class VenueInput(Input):
    address: Address = LEFT_OUT
    lat: Latitude = LEFT_OUT
    lng: Longitude = LEFT_OUT
    capacity: Capacity = None


type Details = MusicianInput | BandInput | JampadInput | VenueInput
DETAILS: dict[str, type[Details]] = {
    "musician": MusicianInput,
    "band": BandInput,
    "jampad": JampadInput,
    "venue": VenueInput,
}


class CreateProfile(Input):
    type: ProfileType
    handle: Handle
    display_name: Name
    bio: Bio = ""
    city: Place
    country: Country
    genre_ids: IdList = Field(default_factory=list)
    share_to_feed: bool
    musician: MusicianInput = LEFT_OUT
    band: BandInput = LEFT_OUT
    jampad: JampadInput = LEFT_OUT
    venue: VenueInput = LEFT_OUT

    @model_validator(mode="after")
    def _details_match_the_type(self) -> Self:
        for other in DETAILS.keys() - {self.type}:
            if other in self.model_fields_set:
                raise ValueError(f"a {self.type} has no {other} details")
        needed = {"jampad": {"area", "address", "lat", "lng"}, "venue": {"address", "lat", "lng"}}
        if missing := needed.get(self.type, set()) - self.details.model_fields_set:
            raise ValueError(f"{self.type} needs {', '.join(sorted(missing))}")
        return self

    @property
    def details(self) -> Details:
        given: Details | None = getattr(self, self.type)
        return given or DETAILS[self.type]()


class UpdateProfile(Input):
    version: int
    handle: Handle = LEFT_OUT
    display_name: Name = LEFT_OUT
    bio: Bio = LEFT_OUT
    city: Place = LEFT_OUT
    country: Country = LEFT_OUT
    genre_ids: IdList = LEFT_OUT
    musician: MusicianInput = LEFT_OUT
    band: BandInput = LEFT_OUT
    jampad: JampadInput = LEFT_OUT
    venue: VenueInput = LEFT_OUT

    @model_validator(mode="after")
    def _changes_something(self) -> Self:
        if len(self.model_fields_set) < 2:
            raise ValueError("nothing to change")
        return self


class UpdateMember(Input):
    is_admin: bool = LEFT_OUT
    instrument_ids: IdList = LEFT_OUT

    @model_validator(mode="after")
    def _changes_something(self) -> Self:
        if not self.model_fields_set:
            raise ValueError("nothing to change")
        return self


class CreateRequest(Input):
    kind: RequestKind
    target_profile_id: UUID
    share_to_feed: bool = False
    past_joined_on: date = LEFT_OUT
    past_left_on: date = LEFT_OUT

    @model_validator(mode="after")
    def _dates_belong_to_past_members(self) -> Self:
        dates = self.model_fields_set & {"past_joined_on", "past_left_on"}
        if self.kind != "past_member":
            if dates:
                raise ValueError("only a past member has dates")
        elif len(dates) < 2:
            raise ValueError("a past member needs past_joined_on and past_left_on")
        elif self.past_left_on < self.past_joined_on:
            raise ValueError("past_left_on is before past_joined_on")
        elif self.past_left_on > datetime.now(UTC).date():
            raise ValueError("past_left_on is in the future")
        return self


class AcceptRequest(Input):
    share_to_feed: bool


class ImageUpload(Input):
    content_type: Literal["image/jpeg", "image/png", "image/webp"]
    size_bytes: Annotated[int, Field(ge=1, le=10_485_760)]


class AddVideo(Input):
    url: Annotated[str, StringConstraints(max_length=200)]
    title: Title
    share_to_feed: bool


def youtube_video_id(url: str) -> str | None:
    """Only the ID is kept, so no other address can ever be shown or opened."""
    try:
        parts = urlsplit(url.strip())
        host = (parts.hostname or "").removeprefix("www.").removeprefix("m.")
    except ValueError:
        return None
    if parts.scheme not in {"http", "https"}:
        return None
    path = parts.path.strip("/").split("/")
    found = ""
    if host == "youtu.be":
        found = path[0]
    elif host in {"youtube.com", "music.youtube.com", "youtube-nocookie.com"}:
        if path == ["watch"]:
            found = parse_qs(parts.query).get("v", [""])[0]
        elif len(path) == 2 and path[0] in {"shorts", "live", "embed"}:
            found = path[1]
    return found if re.fullmatch(r"[A-Za-z0-9_-]{11}", found) else None
