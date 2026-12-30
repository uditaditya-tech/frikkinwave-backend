"""What the browser sends, as contracts/openapi/chat.yaml describes it."""

from typing import Annotated, Literal
from uuid import UUID

from frikkinwave_service.inputs import Input, storable
from pydantic import AfterValidator, Field, TypeAdapter


def _not_blank(text: str) -> str:
    if not text.strip():
        raise ValueError("is empty")
    return text


Seq = Annotated[int, Field(ge=1, le=2**63 - 1)]
Body = Annotated[
    str, Field(min_length=1, max_length=4000), AfterValidator(storable), AfterValidator(_not_blank)
]


class NewMessage(Input):
    to_profile_id: UUID
    client_message_id: UUID
    body: Body


class Read(Input):
    seq: Seq


class SendFrame(Input):
    type: Literal["send"]
    acting_profile_id: UUID
    conversation_id: UUID
    client_message_id: UUID
    body: Body


class ReadFrame(Input):
    type: Literal["read"]
    acting_profile_id: UUID
    conversation_id: UUID
    seq: Seq


FRAME: TypeAdapter[SendFrame | ReadFrame] = TypeAdapter(
    Annotated[SendFrame | ReadFrame, Field(discriminator="type")]
)
