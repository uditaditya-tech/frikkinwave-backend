"""Pages that stay correct while rows are added: "continue after this row"."""

import base64
from datetime import datetime
from typing import Any
from uuid import UUID

from frikkinwave_service.http import invalid


def after(cursor: str | None) -> tuple[datetime | None, UUID | None]:
    if cursor is None:
        return None, None
    try:
        time, _, row_id = base64.urlsafe_b64decode(cursor.encode()).decode().partition("|")
        parsed = datetime.fromisoformat(time)
        if parsed.tzinfo is None:
            raise ValueError
        return parsed, UUID(row_id)
    except ValueError:  # includes base64 and text errors
        raise invalid("cursor", "is not a next_cursor") from None


def page(
    rows: list[dict[str, Any]], limit: int, *, time: str, row_id: str
) -> tuple[list[dict[str, Any]], str | None]:
    """Give it one row more than limit, to know whether there is another page."""
    if len(rows) <= limit:
        return rows, None
    rows = rows[:limit]
    position = f"{rows[-1][time].isoformat()}|{rows[-1][row_id]}"
    return rows, base64.urlsafe_b64encode(position.encode()).decode()
