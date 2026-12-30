"""What clients may send. The same rules as contracts/openapi/social.yaml."""

from typing import Annotated, Literal
from uuid import UUID

from frikkinwave_service.inputs import Input, storable
from pydantic import AfterValidator, Field, StringConstraints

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
