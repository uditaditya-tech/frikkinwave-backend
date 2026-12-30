"""What clients may send. The same rules as contracts/openapi/concert.yaml."""

from datetime import UTC, datetime, timedelta
from functools import cache
from typing import Annotated, Self
from uuid import UUID
from zoneinfo import available_timezones

from frikkinwave_service.inputs import Input, Moment, storable
from pydantic import AfterValidator, Field, StringConstraints, model_validator

FURTHEST = timedelta(days=5 * 365)
_zones = cache(available_timezones)


def _soon(value: datetime) -> datetime:
    now = datetime.now(UTC)
    if not now < value < now + FURTHEST:
        raise ValueError("must be in the future, and within five years")
    return value


def _zone(value: str) -> str:
    if value not in _zones():
        raise ValueError("is not a known time zone")
    return value


def _once_each(value: list[UUID]) -> list[UUID]:
    if len(set(value)) < len(value):
        raise ValueError("names a band twice")
    return value


Title = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=120),
    AfterValidator(storable),
]
Description = Annotated[
    str, StringConstraints(strip_whitespace=True, max_length=4000), AfterValidator(storable)
]
StartsAt = Annotated[Moment, AfterValidator(_soon)]
TimeZone = Annotated[str, Field(max_length=64), AfterValidator(_zone)]
LineUp = Annotated[list[UUID], Field(max_length=50), AfterValidator(_once_each)]


class CreateConcert(Input):
    client_request_id: UUID
    title: Title
    description: Description = ""
    starts_at: StartsAt
    time_zone: TimeZone
    performer_band_ids: LineUp
    share_to_feed: bool


class UpdateConcert(Input):
    """Only the fields that were sent count, so the values here are never used."""

    version: int
    title: Title = ""
    description: Description = ""
    starts_at: StartsAt = datetime.max.replace(tzinfo=UTC)
    time_zone: TimeZone = ""
    performer_band_ids: LineUp = Field(default_factory=list)

    @model_validator(mode="after")
    def _changes_something(self) -> Self:
        if self.model_fields_set == {"version"}:
            raise ValueError("nothing to change")
        return self
