"""Creating, changing and showing profiles."""

import uuid
from collections.abc import Iterable, Sequence
from typing import Any, LiteralString
from uuid import UUID

import psycopg
from frikkinwave.events.v1.profile_pb2 import (
    BandAdminChanged,
    MemberJoined,
    ProfileCreated,
    ProfileEvent,
    ProfileUpdated,
)
from frikkinwave_service.database import Connection, fetch_all, fetch_one
from frikkinwave_service.http import Problem, invalid
from frikkinwave_service.storage import public_url

from profile_service import access, avatars
from profile_service.events import publish, publish_new, snapshot
from profile_service.models import (
    BandInput,
    CreateProfile,
    Details,
    InstrumentInput,
    JampadInput,
    MusicianInput,
    UpdateProfile,
)

# --- Showing ---


def summary(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "type": row["type"],
        "status": row["status"],
        "handle": row["handle"],
        "display_name": row["display_name"],
        "avatar_url": public_url(row["avatar_key"], 256) if row["avatar_key"] else None,
        "city": row["city"],
        "country": row["country"],
    }


async def summaries(conn: Connection, ids: Iterable[UUID]) -> dict[UUID, dict[str, Any]]:
    rows = await fetch_all(
        conn,
        """SELECT id, type, status, handle, display_name, avatar_key, city, country FROM profiles
           WHERE id = ANY(%(ids)s) AND status IN ('active', 'inactive')""",
        ids=list(set(ids)),
    )
    return {row["id"]: summary(row) for row in rows}


async def list_mine(conn: Connection, user_id: UUID) -> list[dict[str, Any]]:
    rows = await fetch_all(
        conn,
        """SELECT id, type, status, handle, display_name, avatar_key, city, country FROM profiles p
           WHERE status IN ('active', 'inactive') AND (
               owner_user_id = %(user)s
               OR id IN (SELECT m.band_id FROM band_members m
                         JOIN profiles me ON me.id = m.musician_id
                         WHERE me.owner_user_id = %(user)s AND m.left_at IS NULL AND m.is_admin))
           ORDER BY type <> 'musician', lower(display_name), id""",
        user=user_id,
    )
    return [summary(row) for row in rows]


async def find_by_handle(conn: Connection, handle: str) -> UUID:
    row = await fetch_one(conn, "SELECT id FROM profiles WHERE handle = %(h)s", h=handle)
    if row is None:
        raise access.not_found()
    found: UUID = row["id"]
    return found


async def show(conn: Connection, profile_id: UUID, viewer: UUID | None) -> dict[str, Any]:
    row = await fetch_one(
        conn,
        """SELECT id, type, status, handle, display_name, bio, avatar_key, city, country, version,
                  created_at, pending_avatar_id, pending_avatar_status, avatar_reject_reason
           FROM profiles WHERE id = %(id)s AND status IN ('active', 'inactive')""",
        id=profile_id,
    )
    if row is None:
        raise access.not_found()
    can_edit = viewer is not None and await access.controls(conn, viewer, profile_id)
    genres = await fetch_all(
        conn,
        """SELECT g.id, g.name FROM profile_genres JOIN genres g ON g.id = genre_id
           WHERE profile_id = %(id)s ORDER BY g.name""",
        id=profile_id,
    )
    return summary(row) | {
        "bio": row["bio"],
        "genres": [catalog_item(item) for item in genres],
        "version": row["version"],
        "can_edit": can_edit,
        "created_at": row["created_at"].isoformat(),
        **({"avatar_upload": avatars.show(row)} if can_edit else {}),
        row["type"]: await _show_details(conn, profile_id, row["type"], can_edit=can_edit),
    }


def catalog_item(row: dict[str, Any]) -> dict[str, str]:
    return {"id": str(row["id"]), "name": row["name"]}


async def _show_details(
    conn: Connection, profile_id: UUID, kind: str, *, can_edit: bool
) -> dict[str, Any]:
    tables: dict[str, LiteralString] = {
        "musician": "SELECT experience_years FROM musicians WHERE profile_id = %(id)s",
        "band": """SELECT formed_on, show_past_members, accepts_join_requests
                   FROM bands WHERE profile_id = %(id)s""",
        "jampad": """SELECT area, address, lat, lng, is_address_public, hourly_rate, currency,
                            capacity FROM jampads WHERE profile_id = %(id)s""",
        "venue": "SELECT address, lat, lng, capacity FROM venues WHERE profile_id = %(id)s",
    }
    row = await fetch_one(conn, tables[kind], id=profile_id)
    assert row is not None  # noqa: S101 - inserted together with the profile
    match kind:
        case "musician":
            plays = await fetch_all(
                conn,
                """SELECT i.id, i.name, skill_level FROM musician_instruments
                   JOIN instruments i ON i.id = instrument_id
                   WHERE musician_id = %(id)s ORDER BY i.name""",
                id=profile_id,
            )
            return {
                "experience_years": row["experience_years"],
                "instruments": [
                    {"instrument": catalog_item(item), "skill_level": item["skill_level"]}
                    for item in plays
                ],
            }
        case "band":
            return {
                "formed_on": row["formed_on"].isoformat() if row["formed_on"] else None,
                "show_past_members": row["show_past_members"],
                "accepts_join_requests": row["accepts_join_requests"],
            }
        case "jampad":
            # It may be somebody's home.
            exact = row["is_address_public"] or can_edit
            rate = row["hourly_rate"]
            return {
                "area": row["area"],
                "address": row["address"] if exact else None,
                "lat": row["lat"] if exact else round(row["lat"], 2),
                "lng": row["lng"] if exact else round(row["lng"], 2),
                "is_address_public": row["is_address_public"],
                "hourly_rate": None
                if rate is None
                else {"amount": str(rate), "currency": row["currency"]},
                "capacity": row["capacity"],
            }
        case _:
            return {name: row[name] for name in ("address", "lat", "lng", "capacity")}


# --- Creating ---


async def create(conn: Connection, user_id: UUID, body: CreateProfile) -> UUID:
    await access.lock_user(conn, user_id)
    if await fetch_one(
        conn, "SELECT 1 FROM unavailable_users WHERE user_id = %(user)s", user=user_id
    ):
        # Banned or deleted, with an access token that has not expired yet.
        raise Problem(401, "sign_in_required", "Sign in first")

    first_member = None
    if body.type == "band":
        first_member = await fetch_one(
            conn,
            """SELECT id FROM profiles
               WHERE owner_user_id = %(user)s AND type = 'musician' AND status = 'active'
               FOR SHARE""",
            user=user_id,
        )
        if first_member is None:
            raise Problem(409, "musician_required", "Create your musician profile first")

    profile_id = uuid.uuid4()
    try:
        await conn.execute(
            """INSERT INTO profiles
                   (id, type, handle, owner_user_id, display_name, bio, city, country)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
            (
                profile_id,
                body.type,
                body.handle,
                None if body.type == "band" else user_id,
                body.display_name,
                body.bio,
                body.city,
                body.country,
            ),
        )
    except psycopg.errors.UniqueViolation as error:
        raise _taken(error) from None
    await _insert_details(conn, profile_id, body.type)
    await _change_details(conn, profile_id, body.details)
    await _set_genres(conn, profile_id, body.genre_ids)

    created = ProfileCreated(
        profile=await snapshot(conn, profile_id), share_to_feed=body.share_to_feed
    )
    await publish_new(conn, profile_id, ProfileEvent(profile_created=created), user_id)
    if first_member:
        await _add_first_member(conn, profile_id, first_member["id"], user_id)
    return profile_id


async def _add_first_member(
    conn: Connection, band_id: UUID, musician_id: UUID, user_id: UUID
) -> None:
    row = await fetch_one(
        conn,
        """INSERT INTO band_members (id, band_id, musician_id, is_admin)
           VALUES (%(id)s, %(band)s, %(musician)s, true) RETURNING joined_at""",
        id=uuid.uuid4(),
        band=band_id,
        musician=musician_id,
    )
    assert row is not None  # noqa: S101
    # share_to_feed stays false: the new band itself is the news.
    joined = MemberJoined(
        band_id=str(band_id),
        musician_id=str(musician_id),
        musician_user_id=str(user_id),
        is_admin=True,
        joined_at=row["joined_at"],
    )
    await publish(conn, band_id, ProfileEvent(member_joined=joined), user_id)
    admin = BandAdminChanged(
        band_id=str(band_id),
        musician_id=str(musician_id),
        musician_user_id=str(user_id),
        is_admin=True,
    )
    await publish(conn, band_id, ProfileEvent(band_admin_changed=admin), user_id)


def _taken(error: psycopg.errors.UniqueViolation) -> Problem:
    if error.diag.constraint_name == "one_musician_per_user":
        return Problem(409, "musician_exists", "You already have a musician profile")
    if error.diag.constraint_name == "profiles_handle_key":
        return Problem(409, "handle_taken", "That handle is taken")
    raise error


async def _insert_details(conn: Connection, profile_id: UUID, kind: str) -> None:
    """Empty places are filled in by _change_details in the same transaction."""
    statements: dict[str, LiteralString] = {
        "musician": "INSERT INTO musicians (profile_id) VALUES (%s)",
        "band": "INSERT INTO bands (profile_id) VALUES (%s)",
        "jampad": """INSERT INTO jampads (profile_id, area, address, lat, lng)
                     VALUES (%s, '', '', 0, 0)""",
        "venue": "INSERT INTO venues (profile_id, address, lat, lng) VALUES (%s, '', 0, 0)",
    }
    await conn.execute(statements[kind], (profile_id,))


# --- Changing ---


async def update(conn: Connection, user_id: UUID, profile_id: UUID, body: UpdateProfile) -> None:
    await access.lock_bands(conn, profile_id)
    row = await fetch_one(
        conn,
        """SELECT type, status, version FROM profiles WHERE id = %(id)s
           FOR NO KEY UPDATE""",
        id=profile_id,
    )
    if row is None or row["status"] not in {"active", "inactive"}:
        raise access.not_found()
    if not await access.controls(conn, user_id, profile_id):
        raise access.forbidden()
    sent = body.model_fields_set
    if wrong := sent & ({"musician", "band", "jampad", "venue"} - {row["type"]}):
        raise invalid(min(wrong), f"a {row['type']} has no such details")
    if row["version"] != body.version:
        raise Problem(409, "version_conflict", "Somebody changed this profile. Reload it first")

    try:
        await conn.execute(
            """UPDATE profiles
               SET handle = coalesce(%(handle)s, handle),
                   display_name = coalesce(%(display_name)s, display_name),
                   bio = coalesce(%(bio)s, bio),
                   city = coalesce(%(city)s, city),
                   country = coalesce(%(country)s, country)
               WHERE id = %(id)s""",
            {
                "id": profile_id,
                "handle": body.handle,
                "display_name": body.display_name,
                "bio": body.bio,
                "city": body.city,
                "country": body.country,
            },
        )
    except psycopg.errors.UniqueViolation as error:
        raise _taken(error) from None
    if row["type"] in sent:
        await _change_details(conn, profile_id, getattr(body, row["type"]))
    if "genre_ids" in sent:
        await _set_genres(conn, profile_id, body.genre_ids)
    updated = ProfileUpdated(profile=await snapshot(conn, profile_id))
    await publish(conn, profile_id, ProfileEvent(profile_updated=updated), user_id)


async def _change_details(conn: Connection, profile_id: UUID, details: Details) -> None:
    """Changes only the fields that were sent."""
    sent = details.model_dump(exclude_unset=True)
    if isinstance(details, MusicianInput):
        if "experience_years" in sent:
            await conn.execute(
                "UPDATE musicians SET experience_years = %s WHERE profile_id = %s",
                (details.experience_years, profile_id),
            )
        if "instruments" in sent:
            await _set_instruments(conn, profile_id, details.instruments)
        return
    if isinstance(details, BandInput):
        await conn.execute(
            """UPDATE bands
               SET formed_on = CASE WHEN %(has_date)s THEN %(formed_on)s ELSE formed_on END,
                   show_past_members = coalesce(%(show)s, show_past_members),
                   accepts_join_requests = coalesce(%(accepts)s, accepts_join_requests)
               WHERE profile_id = %(id)s""",
            {
                "id": profile_id,
                "has_date": "formed_on" in sent,
                "formed_on": details.formed_on,
                "show": details.show_past_members,
                "accepts": details.accepts_join_requests,
            },
        )
        return
    values: dict[str, object] = {
        "id": profile_id,
        "address": details.address,
        "lat": details.lat,
        "lng": details.lng,
        "has_capacity": "capacity" in sent,
        "capacity": details.capacity,
    }
    if isinstance(details, JampadInput):
        rate = details.hourly_rate
        values |= {
            "area": details.area,
            "public": details.is_address_public,
            "has_rate": "hourly_rate" in sent,
            "rate": rate.decimal if rate else None,
            "currency": rate.currency if rate else None,
        }
        await conn.execute(
            """UPDATE jampads
               SET area = coalesce(%(area)s, area), address = coalesce(%(address)s, address),
                   lat = coalesce(%(lat)s, lat), lng = coalesce(%(lng)s, lng),
                   is_address_public = coalesce(%(public)s, is_address_public),
                   hourly_rate = CASE WHEN %(has_rate)s THEN %(rate)s ELSE hourly_rate END,
                   currency = CASE WHEN %(has_rate)s THEN %(currency)s ELSE currency END,
                   capacity = CASE WHEN %(has_capacity)s THEN %(capacity)s ELSE capacity END
               WHERE profile_id = %(id)s""",
            values,
        )
        return
    await conn.execute(
        """UPDATE venues
           SET address = coalesce(%(address)s, address),
               lat = coalesce(%(lat)s, lat), lng = coalesce(%(lng)s, lng),
               capacity = CASE WHEN %(has_capacity)s THEN %(capacity)s ELSE capacity END
           WHERE profile_id = %(id)s""",
        values,
    )


async def _set_genres(conn: Connection, profile_id: UUID, ids: Sequence[UUID]) -> None:
    await conn.execute("DELETE FROM profile_genres WHERE profile_id = %s", (profile_id,))
    added = await conn.execute(
        """INSERT INTO profile_genres (profile_id, genre_id)
           SELECT %s, id FROM genres WHERE id = ANY(%s)""",
        (profile_id, list(ids)),
    )
    if added.rowcount != len(ids):
        raise invalid("genre_ids", "contains an unknown genre")


async def _set_instruments(
    conn: Connection, musician_id: UUID, items: Sequence[InstrumentInput]
) -> None:
    await conn.execute("DELETE FROM musician_instruments WHERE musician_id = %s", (musician_id,))
    added = await conn.execute(
        """INSERT INTO musician_instruments (musician_id, instrument_id, skill_level)
           SELECT %s, i.id, sent.level
           FROM unnest(%s::uuid[], %s::text[]) AS sent (id, level)
           JOIN instruments i ON i.id = sent.id""",
        (musician_id, [i.instrument_id for i in items], [i.skill_level for i in items]),
    )
    if added.rowcount != len(items):
        raise invalid("musician.instruments", "contains an unknown instrument")
