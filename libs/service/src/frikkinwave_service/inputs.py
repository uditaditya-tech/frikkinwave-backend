"""What every service requires of the JSON it receives."""

import re
from typing import Annotated

from pydantic import AwareDatetime, BaseModel, BeforeValidator, ConfigDict


class Input(BaseModel):
    """Unknown fields are refused, so a misspelt one is noticed."""

    model_config = ConfigDict(extra="forbid")


def storable(text: str) -> str:
    """Postgres cannot store this one character."""
    if "\0" in text:
        raise ValueError("contains a character that cannot be stored")
    return text


def _written_out(value: object) -> object:
    """Otherwise a bare number would also be read as a time."""
    if not (isinstance(value, str) and re.match(r"\d{4}-\d\d-\d\dT", value)):
        raise ValueError("is not a date and time such as 2027-01-31T19:00:00+05:30")
    return value


Moment = Annotated[AwareDatetime, BeforeValidator(_written_out)]
