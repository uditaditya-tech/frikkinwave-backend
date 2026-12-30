"""What clients may send. The same rules as contracts/openapi/social.yaml."""

from typing import Annotated, Literal, Self
from uuid import UUID

from frikkinwave_service.inputs import Input, storable
from pydantic import AfterValidator, Field, StringConstraints, model_validator

FollowType = Literal["profile", "concert"]
ReactType = Literal["post", "concert", "news_story"]


class ImageUpload(Input):
    content_type: Literal["image/jpeg", "image/png", "image/webp"]
    size_bytes: Annotated[int, Field(ge=1, le=10_485_760)]


class CreatePost(Input):
    caption: Annotated[
        str, StringConstraints(strip_whitespace=True, max_length=2000), AfterValidator(storable)
    ] = ""
    images: Annotated[list[ImageUpload], Field(min_length=1, max_length=10)]


class AddComment(Input):
    client_comment_id: UUID
    target_type: ReactType
    target_id: UUID
    body: Annotated[
        str,
        StringConstraints(strip_whitespace=True, min_length=1, max_length=2000),
        AfterValidator(storable),
    ]


Note = Annotated[
    str, StringConstraints(strip_whitespace=True, max_length=1000), AfterValidator(storable)
]


class Report(Input):
    target_type: Literal["post", "comment", "profile"]
    target_id: UUID
    reason: Literal[
        "spam",
        "harassment",
        "hate",
        "sexual",
        "violence",
        "impersonation",
        "illegal",
        "other",
    ]
    note: Note = ""


class Decision(Input):
    action: Literal["dismiss", "remove_content", "hide_profile", "ban_user"]
    user_id: UUID | None = None
    note: Note = ""

    @model_validator(mode="after")
    def _a_ban_names_somebody_and_says_why(self) -> Self:
        if self.action == "ban_user":
            if self.user_id is None or not self.note:
                raise ValueError("a ban needs user_id and a note")
        elif "user_id" in self.model_fields_set:
            raise ValueError("user_id is only for a ban")
        return self


class Undo(Input):
    note: Annotated[Note, Field(min_length=1)]
