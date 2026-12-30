"""What every service requires of the JSON it receives."""

from pydantic import BaseModel, ConfigDict


class Input(BaseModel):
    """Unknown fields are refused, so a misspelt one is noticed."""

    model_config = ConfigDict(extra="forbid")


def storable(text: str) -> str:
    """Postgres cannot store this one character."""
    if "\0" in text:
        raise ValueError("contains a character that cannot be stored")
    return text
