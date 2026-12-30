"""What Concert does when a venue or a band is hidden, deleted or left without members."""

from collections.abc import Sequence
from uuid import UUID

from frikkinwave.common.v1.types_pb2 import ProfileStatus
from frikkinwave.events.v1.profile_pb2 import ProfileEvent
from frikkinwave_service.database import Connection, fetch_all
from frikkinwave_service.locks import lock_alone
from google.protobuf.message import Message

from concert_service import concerts

TOPICS: dict[str, type[Message]] = {"profile.events": ProfileEvent}
NAMES = {
    ProfileStatus.PROFILE_STATUS_HIDDEN: "hidden",
    ProfileStatus.PROFILE_STATUS_INACTIVE: "inactive",
    ProfileStatus.PROFILE_STATUS_DELETED: "deleted",
}


async def react(conn: Connection, messages: Sequence[Message]) -> None:
    for message in messages:
        if isinstance(message, ProfileEvent) and message.HasField("profile_status_changed"):
            changed = message.profile_status_changed
            await _status(
                conn, UUID(changed.profile_id), changed.status, message.metadata.aggregate_version
            )


async def _status(
    conn: Connection, profile_id: UUID, status: "ProfileStatus.ValueType", version: int
) -> None:
    await lock_alone(conn, profile_id)
    if status == ProfileStatus.PROFILE_STATUS_ACTIVE:
        await conn.execute(
            """DELETE FROM unavailable_profiles
               WHERE profile_id = %s AND version < %s AND status <> 'deleted'""",
            (profile_id, version),
        )
        return
    name = NAMES[status]
    saved = await conn.execute(
        """INSERT INTO unavailable_profiles AS t (profile_id, status, version) VALUES (%s, %s, %s)
           ON CONFLICT (profile_id) DO UPDATE
           SET status = excluded.status, version = excluded.version, updated_at = now()
           WHERE t.version < excluded.version AND t.status <> 'deleted'""",
        (profile_id, name, version),
    )
    # Hiding can be undone, so it changes nothing here (decision 0024).
    if name == "hidden" or not saved.rowcount:
        return
    await _leave_line_ups(conn, profile_id)
    if name == "deleted":
        await _close_venue(conn, profile_id)


async def _leave_line_ups(conn: Connection, band: UUID) -> None:
    for row in await fetch_all(
        conn,
        """SELECT id, venue_id, title, description, starts_at, time_zone, status, version
           FROM concerts c
           WHERE status = 'scheduled' AND starts_at > now()
             AND EXISTS (SELECT 1 FROM concert_performers
                         WHERE concert_id = c.id AND band_id = %(band)s AND removed_at IS NULL)
           ORDER BY id FOR UPDATE OF c""",
        band=band,
    ):
        await concerts.take_off(conn, row, band, "system")


async def _close_venue(conn: Connection, venue: UUID) -> None:
    """Past concerts stay, because they are also the bands' history. The venue's own
    words do not.
    """
    await conn.execute("UPDATE concerts SET description = '' WHERE venue_id = %s", (venue,))
    for row in await fetch_all(
        conn,
        """SELECT id, venue_id, title, description, starts_at, time_zone, status, version
           FROM concerts
           WHERE venue_id = %(venue)s AND status = 'scheduled' AND starts_at > now()
           ORDER BY id FOR UPDATE""",
        venue=venue,
    ):
        await concerts.call_off(conn, row)
