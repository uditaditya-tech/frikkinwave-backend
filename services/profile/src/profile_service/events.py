"""Facts about profiles, published on profile.events."""

from typing import Any
from uuid import UUID

from frikkinwave.common.v1.types_pb2 import CatalogItem, ProfileStatus, ProfileType, PublicLocation
from frikkinwave.events.v1.profile_pb2 import ProfileEvent, ProfileSnapshot, ProfileStatusChanged
from frikkinwave_service.database import Connection, fetch_all, fetch_one
from frikkinwave_service.outbox import announcer

announce = announcer("profile")
TOPIC = "profile.events"


def type_number(kind: str) -> "ProfileType.ValueType":
    return ProfileType.Value(f"PROFILE_TYPE_{kind.upper()}")


def status_number(status: str) -> "ProfileStatus.ValueType":
    return ProfileStatus.Value(f"PROFILE_STATUS_{status.upper()}")


async def publish(
    conn: Connection, profile_id: UUID, event: ProfileEvent, actor: UUID | None = None
) -> None:
    """Raises the profile's version. That also locks its row, which keeps the events
    of one profile in order.
    """
    row = await fetch_one(
        conn,
        "UPDATE profiles SET version = version + 1 WHERE id = %(id)s RETURNING version",
        id=profile_id,
    )
    assert row is not None  # noqa: S101 - profiles are never deleted
    await _send(conn, profile_id, row["version"], event, actor)


async def publish_new(conn: Connection, profile_id: UUID, event: ProfileEvent, actor: UUID) -> None:
    """For the row inserted in this transaction, which starts at version 1."""
    await _send(conn, profile_id, 1, event, actor)


async def _send(
    conn: Connection, profile_id: UUID, version: int, event: ProfileEvent, actor: UUID | None
) -> None:
    await announce(
        conn,
        TOPIC,
        event,
        aggregate_id=str(profile_id),
        aggregate_version=version,
        actor_user_id=str(actor) if actor else "",
    )


async def publish_status(conn: Connection, profile_id: UUID, actor: UUID | None = None) -> None:
    row = await fetch_one(
        conn, "SELECT type, status FROM profiles WHERE id = %(id)s", id=profile_id
    )
    assert row is not None  # noqa: S101
    changed = ProfileStatusChanged(
        profile_id=str(profile_id),
        type=type_number(row["type"]),
        status=status_number(row["status"]),
    )
    await publish(conn, profile_id, ProfileEvent(profile_status_changed=changed), actor)


def location(row: dict[str, Any]) -> PublicLocation:
    """The only place that decides how exact a published position is. row needs city,
    country, lat, lng and is_exact.
    """
    place = PublicLocation(city=row["city"], country=row["country"])
    if row["lat"] is not None:
        digits = 15 if row["is_exact"] else 2
        place.latitude, place.longitude = round(row["lat"], digits), round(row["lng"], digits)
    return place


async def snapshot(conn: Connection, profile_id: UUID) -> ProfileSnapshot:
    row = await fetch_one(
        conn,
        """SELECT p.type, p.status, p.handle, p.display_name, p.bio, p.avatar_key,
                  p.city, p.country, p.owner_user_id,
                  coalesce(j.lat, v.lat) AS lat, coalesce(j.lng, v.lng) AS lng,
                  coalesce(j.is_address_public, true) AS is_exact
           FROM profiles p
           LEFT JOIN jampads j ON j.profile_id = p.id
           LEFT JOIN venues v ON v.profile_id = p.id
           WHERE p.id = %(id)s""",
        id=profile_id,
    )
    assert row is not None  # noqa: S101
    genres = await fetch_all(
        conn,
        """SELECT g.id, g.name FROM profile_genres JOIN genres g ON g.id = genre_id
           WHERE profile_id = %(id)s ORDER BY g.name""",
        id=profile_id,
    )
    instruments = await fetch_all(
        conn,
        """SELECT i.id, i.name FROM musician_instruments JOIN instruments i ON i.id = instrument_id
           WHERE musician_id = %(id)s ORDER BY i.name""",
        id=profile_id,
    )
    return ProfileSnapshot(
        id=str(profile_id),
        type=type_number(row["type"]),
        status=status_number(row["status"]),
        handle=row["handle"],
        display_name=row["display_name"],
        bio=row["bio"],
        avatar_key=row["avatar_key"] or "",
        location=location(row),
        genres=[CatalogItem(id=str(item["id"]), name=item["name"]) for item in genres],
        instruments=[CatalogItem(id=str(item["id"]), name=item["name"]) for item in instruments],
        owner_user_id=str(row["owner_user_id"] or ""),
    )
