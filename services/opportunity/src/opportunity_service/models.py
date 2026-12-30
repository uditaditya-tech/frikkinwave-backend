"""What clients may send. The same rules as contracts/openapi/opportunity.yaml."""

from typing import Annotated, Literal, Self
from uuid import UUID

from frikkinwave_service.inputs import Input, Moment, storable
from frikkinwave_service.links import is_https, youtube_video_id
from pydantic import AfterValidator, Field, StringConstraints, model_validator


def _printable(value: str) -> str:
    if not value.isprintable():
        raise ValueError("contains characters that cannot be shown")
    return value


def _link(value: str) -> str:
    if not (value.startswith("https://") and is_https(value)):
        raise ValueError("is not an https address")
    return value


def _video(value: str) -> str:
    video = youtube_video_id(value)
    if video is None:
        raise ValueError("is not a link to a YouTube video")
    return video


def _text(most: int, least: int = 0) -> StringConstraints:
    return StringConstraints(strip_whitespace=True, min_length=least, max_length=most)


Title = Annotated[str, _text(120, 1), AfterValidator(storable)]
Description = Annotated[str, _text(4000), AfterValidator(storable)]


class CreateOpportunity(Input):
    client_request_id: UUID
    type: Literal["audition", "jam"]
    title: Title
    description: Description = ""
    jampad_id: UUID | None = None
    closes_at: Moment
    share_to_feed: bool

    @model_validator(mode="after")
    def _only_jams_suggest_a_jampad(self) -> Self:
        if "jampad_id" in self.model_fields_set and (self.type != "jam" or self.jampad_id is None):
            raise ValueError("jampad_id is only for a jam")
        return self


class UpdateOpportunity(Input):
    """Only the fields that were sent count, so the values here are never used."""

    version: int
    title: Title = ""
    description: Description = ""
    jampad_id: UUID | None = None
    closes_at: Moment | None = None

    @model_validator(mode="after")
    def _changes_something(self) -> Self:
        if self.model_fields_set == {"version"}:
            raise ValueError("nothing to change")
        if "closes_at" in self.model_fields_set and self.closes_at is None:
            raise ValueError("closes_at cannot be empty")
        return self


class Pdf(Input):
    kind: Literal["pdf"]
    upload_id: UUID


class Link(Input):
    kind: Literal["link"]
    url: Annotated[str, Field(max_length=2000), AfterValidator(_link)]


class Video(Input):
    """url becomes the video's ID. Nothing else of it is kept."""

    kind: Literal["youtube"]
    url: Annotated[str, Field(max_length=200), AfterValidator(_video)]


class Apply(Input):
    message: Annotated[str, _text(2000), AfterValidator(storable)] = ""
    attachments: Annotated[
        list[Annotated[Pdf | Link | Video, Field(discriminator="kind")]], Field(max_length=10)
    ] = Field(default_factory=list)


class StartPdfUpload(Input):
    file_name: Annotated[str, _text(200, 1), AfterValidator(_printable)]
    size_bytes: Annotated[int, Field(ge=1, le=20 * 1024 * 1024)]


class SendJamInvite(Input):
    invitee_profile_id: UUID
    jampad_id: UUID | None = None
    message: Annotated[str, _text(1000), AfterValidator(storable)] = ""
