"""Concerts and their line-ups.

Every change locks the concert's row first and raises its version, so that a venue
saving an old copy gets a conflict instead of undoing somebody else's change.
"""

import uuid
from collections.abc import Iterable
from typing import Any
from uuid import UUID

from frikkinwave.events.v1.concert_pb2 import (
    ConcertCancelled,
    ConcertCreated,
    ConcertEvent,
    ConcertSnapshot,
    ConcertUpdated,
    PerformerRemovedBy,
    RemovedPerformer,
)
from frikkinwave_service.database import Connection, fetch_all, fetch_one
from frikkinwave_service.http import Problem
from frikkinwave_service.outbox import announcer
from frikkinwave_service.paging import after, page

from concert_service.access import forbidden, not_found
from concert_service.models import CreateConcert, UpdateConcert

announce = announcer("concert")
REMOVED_BY = {
    "venue": PerformerRemovedBy.PERFORMER_REMOVED_BY_VENUE,
    "band": PerformerRemovedBy.PERFORMER_REMOVED_BY_BAND,
    "system": PerformerRemovedBy.PERFORMER_REMOVED_BY_SYSTEM,
}


def not_editable() -> Problem:
    return Problem(409, "not_editable", "This concert has started or is cancelled")


# --- Reading ---


async def find(conn: Connection, concert_id: UUID, *, lock: bool = False) -> dict[str, Any]:
    """Also a cancelled one, but none of a hidden venue."""
    query = """SELECT id, venue_id, title, description, starts_at, time_zone, status, version,
                      starts_at <= now() AS has_started
               FROM concerts c
               WHERE id = %(id)s AND NOT EXISTS (SELECT 1 FROM unavailable_profiles
                                                 WHERE profile_id = c.venue_id
                                                   AND status = 'hidden')"""
    row = await (
        fetch_one(conn, query + " FOR UPDATE OF c", id=concert_id)
        if lock
        else fetch_one(conn, query, id=concert_id)
    )
    if row is None:
        raise not_found()
    return row


async def list_by(
    conn: Connection,
    *,
    venue: UUID | None,
    band: UUID | None,
    upcoming: bool,
    cursor: str | None,
    limit: int,
) -> dict[str, Any]:
    time, last = after(cursor)
    which = """SELECT id, venue_id, title, description, starts_at, time_zone, status, version
               FROM concerts c
               WHERE (%(venue)s::uuid IS NULL OR venue_id = %(venue)s)
                 AND (%(band)s::uuid IS NULL OR EXISTS (
                      SELECT 1 FROM concert_performers
                      WHERE concert_id = c.id AND band_id = %(band)s AND removed_at IS NULL
                        AND NOT EXISTS (SELECT 1 FROM unavailable_profiles
                                        WHERE profile_id = band_id AND status <> 'inactive')))
                 AND NOT EXISTS (SELECT 1 FROM unavailable_profiles
                                 WHERE profile_id = c.venue_id AND status = 'hidden')"""
    soonest_first = """ AND status = 'scheduled' AND starts_at > now()
                 AND (%(time)s::timestamptz IS NULL
                      OR (starts_at, id) > (%(time)s, %(last)s::uuid))
               ORDER BY starts_at, id LIMIT %(limit)s"""
    newest_first = """ AND starts_at <= now()
                 AND (%(time)s::timestamptz IS NULL
                      OR (starts_at, id) < (%(time)s, %(last)s::uuid))
               ORDER BY starts_at DESC, id DESC LIMIT %(limit)s"""
    rows = await fetch_all(
        conn,
        which + (soonest_first if upcoming else newest_first),
        venue=venue,
        band=band,
        time=time,
        last=last,
        limit=limit + 1,
    )
    rows, following = page(rows, limit, time="starts_at", row_id="id")
    return {"items": await show(conn, rows), "next_cursor": following}


async def show(conn: Connection, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    bands: dict[UUID, list[str]] = {row["id"]: [] for row in rows}
    for player in await fetch_all(
        conn,
        """SELECT concert_id, band_id FROM concert_performers p
           WHERE concert_id = ANY(%(ids)s) AND removed_at IS NULL
             AND NOT EXISTS (SELECT 1 FROM unavailable_profiles
                             WHERE profile_id = p.band_id AND status <> 'inactive')
           ORDER BY concert_id, slot_order, band_id""",
        ids=list(bands),
    ):
        bands[player["concert_id"]].append(str(player["band_id"]))
    return [
        {
            "id": str(row["id"]),
            "venue_id": str(row["venue_id"]),
            "title": row["title"],
            "description": row["description"],
            "starts_at": row["starts_at"].isoformat(),
            "time_zone": row["time_zone"],
            "status": row["status"],
            "performer_band_ids": bands[row["id"]],
            "version": row["version"],
        }
        for row in rows
    ]


async def show_one(conn: Connection, row: dict[str, Any]) -> dict[str, Any]:
    (shown,) = await show(conn, [row])
    return shown


async def snapshot(conn: Connection, row: dict[str, Any]) -> ConcertSnapshot:
    """For events. Hidden bands are included: each reader hears from Profile that they
    are hidden, and nobody would tell it to add them again later.
    """
    players = await fetch_all(
        conn,
        """SELECT band_id FROM concert_performers
           WHERE concert_id = %(id)s AND removed_at IS NULL ORDER BY slot_order, band_id""",
        id=row["id"],
    )
    found = ConcertSnapshot(
        id=str(row["id"]),
        venue_id=str(row["venue_id"]),
        title=row["title"],
        description=row["description"],
        time_zone=row["time_zone"],
        performer_band_ids=[str(player["band_id"]) for player in players],
    )
    found.starts_at.FromDatetime(row["starts_at"])
    return found


# --- Writing ---


async def publish(
    conn: Connection, row: dict[str, Any], event: ConcertEvent, user: UUID | None = None
) -> None:
    await announce(
        conn,
        "concert.events",
        event,
        aggregate_id=str(row["id"]),
        aggregate_version=row["version"],
        actor_user_id=str(user) if user else "",
    )


async def already_created(conn: Connection, venue: UUID, request: UUID) -> dict[str, Any] | None:
    """What an earlier attempt of the same request made."""
    row = await fetch_one(
        conn,
        """SELECT id, venue_id, title, description, starts_at, time_zone, status, version
           FROM concerts WHERE venue_id = %(venue)s AND client_request_id = %(request)s""",
        venue=venue,
        request=request,
    )
    return await show_one(conn, row) if row else None


async def create(conn: Connection, user: UUID, venue: UUID, body: CreateConcert) -> dict[str, Any]:
    row = await fetch_one(
        conn,
        """INSERT INTO concerts (id, venue_id, client_request_id, title, description, starts_at,
                                 time_zone, reminded_for)
           VALUES (%(id)s, %(venue)s, %(request)s, %(title)s, %(description)s, %(starts_at)s,
                   %(zone)s,
                   -- Announced on the last day: that is the reminder.
                   CASE WHEN %(starts_at)s <= now() + interval '24 hours'
                        THEN %(starts_at)s::timestamptz END)
           ON CONFLICT (venue_id, client_request_id) DO NOTHING
           RETURNING id, venue_id, title, description, starts_at, time_zone, status, version""",
        id=uuid.uuid4(),
        venue=venue,
        request=body.client_request_id,
        title=body.title,
        description=body.description,
        starts_at=body.starts_at,
        zone=body.time_zone,
    )
    if row is None:
        earlier = await already_created(conn, venue, body.client_request_id)
        assert earlier is not None  # noqa: S101 - the insert has just met it
        return earlier
    await _place(conn, row["id"], body.performer_band_ids)
    fact = ConcertCreated(concert=await snapshot(conn, row), share_to_feed=body.share_to_feed)
    await publish(conn, row, ConcertEvent(concert_created=fact), user)
    return await show_one(conn, row)


async def _place(conn: Connection, concert_id: UUID, bands: Iterable[UUID]) -> None:
    for slot, band in enumerate(bands):
        await conn.execute(
            """INSERT INTO concert_performers (concert_id, band_id, slot_order)
               VALUES (%s, %s, %s)
               ON CONFLICT (concert_id, band_id) DO UPDATE
               SET slot_order = excluded.slot_order, removed_at = NULL, removed_by = NULL,
                   added_at = CASE WHEN concert_performers.removed_at IS NULL
                                   THEN concert_performers.added_at ELSE now() END""",
            (concert_id, band, slot),
        )


async def _to_edit(
    conn: Connection, venue: UUID, concert_id: UUID, *, lock: bool
) -> dict[str, Any]:
    row = await find(conn, concert_id, lock=lock)
    if row["venue_id"] != venue:
        raise forbidden()
    return row


async def new_bands(
    conn: Connection, venue: UUID, concert_id: UUID, body: UpdateConcert, *, lock: bool = False
) -> tuple[dict[str, Any], list[UUID]]:
    """The concert, and the bands this change would add. Refuses a change that cannot
    be made. Called once to know whom to ask Profile about, and again when it counts.
    """
    row = await _to_edit(conn, venue, concert_id, lock=lock)
    if row["status"] != "scheduled" or row["has_started"]:
        raise not_editable()
    if row["version"] != body.version:
        raise Problem(409, "version_conflict", "Somebody changed this concert. Reload it.")
    if "performer_band_ids" not in body.model_fields_set:
        return row, []
    known = {
        player["band_id"]: player["removed_by"]
        for player in await fetch_all(
            conn,
            "SELECT band_id, removed_by FROM concert_performers WHERE concert_id = %(id)s",
            id=concert_id,
        )
    }
    if any(known.get(band) == "band" for band in body.performer_band_ids):
        raise Problem(409, "band_withdrew", "A band that withdrew cannot be added again")
    return row, [b for b in body.performer_band_ids if b not in known or known[b] is not None]


async def update(
    conn: Connection, user: UUID, venue: UUID, concert_id: UUID, body: UpdateConcert
) -> dict[str, Any]:
    """Expects Profile to have been asked about the new bands. They are still the same:
    any change to the line-up would have raised the version.
    """
    before, added = await new_bands(conn, venue, concert_id, body, lock=True)
    sent = body.model_fields_set - {"version", "performer_band_ids"}
    wanted = {field: getattr(body, field) for field in sent}
    changed = {field: value for field, value in wanted.items() if before[field] != value}

    removed: list[UUID] = []
    if "performer_band_ids" in body.model_fields_set:
        order = await _current(conn, concert_id)
        # The venue was not shown its hidden bands, so leaving them out means nothing.
        shown = [band for band, is_hidden in order if not is_hidden]
        kept = {band for band, is_hidden in order if is_hidden}
        wanted_bands = [band for band in body.performer_band_ids if band not in kept]
        if shown != wanted_bands:
            removed = [band for band in shown if band not in wanted_bands]
            await _remove(conn, concert_id, removed, "venue")
            await _place(conn, concert_id, body.performer_band_ids)
        elif not changed:
            return await show_one(conn, before)
    elif not changed:
        return await show_one(conn, before)

    row = await _save(conn, before | changed)
    fact = ConcertUpdated(
        concert=await snapshot(conn, row),
        added_band_ids=[str(band) for band in added],
        removed_performers=_removals(removed, "venue"),
    )
    if "starts_at" in changed:
        fact.previous_starts_at.FromDatetime(before["starts_at"])
    if "title" in changed:
        fact.previous_title = before["title"]
    await publish(conn, row, ConcertEvent(concert_updated=fact), user)
    return await show_one(conn, row)


async def _current(conn: Connection, concert_id: UUID) -> list[tuple[UUID, bool]]:
    """The line-up in order, and whether each band is hidden right now."""
    rows = await fetch_all(
        conn,
        """SELECT band_id, EXISTS (SELECT 1 FROM unavailable_profiles
                                   WHERE profile_id = p.band_id AND status = 'hidden') AS is_hidden
           FROM concert_performers p
           WHERE concert_id = %(id)s AND removed_at IS NULL ORDER BY slot_order, band_id""",
        id=concert_id,
    )
    return [(row["band_id"], row["is_hidden"]) for row in rows]


async def _save(conn: Connection, row: dict[str, Any]) -> dict[str, Any]:
    saved = await fetch_one(
        conn,
        """UPDATE concerts
           SET title = %(title)s, description = %(description)s, starts_at = %(starts_at)s,
               time_zone = %(time_zone)s, status = %(status)s, version = version + 1
           WHERE id = %(id)s
           RETURNING id, venue_id, title, description, starts_at, time_zone, status, version""",
        **{
            field: row[field]
            for field in ("id", "title", "description", "starts_at", "time_zone", "status")
        },
    )
    assert saved is not None  # noqa: S101 - the row is locked
    return saved


async def _remove(conn: Connection, concert_id: UUID, bands: list[UUID], by: str) -> None:
    await conn.execute(
        """UPDATE concert_performers SET removed_at = now(), removed_by = %s
           WHERE concert_id = %s AND band_id = ANY(%s) AND removed_at IS NULL""",
        (by, concert_id, bands),
    )


def _removals(bands: list[UUID], by: str) -> list[RemovedPerformer]:
    return [RemovedPerformer(band_id=str(band), removed_by=REMOVED_BY[by]) for band in bands]


async def take_off(
    conn: Connection, row: dict[str, Any], band: UUID, by: str, user: UUID | None = None
) -> None:
    """Expects the concert's row to be locked."""
    await _remove(conn, row["id"], [band], by)
    saved = await _save(conn, row)
    fact = ConcertUpdated(
        concert=await snapshot(conn, saved), removed_performers=_removals([band], by)
    )
    await publish(conn, saved, ConcertEvent(concert_updated=fact), user)


async def withdraw(conn: Connection, user: UUID, band: UUID, concert_id: UUID) -> None:
    row = await find(conn, concert_id, lock=True)
    place = await fetch_one(
        conn,
        """SELECT removed_by FROM concert_performers
           WHERE concert_id = %(concert)s AND band_id = %(band)s""",
        concert=concert_id,
        band=band,
    )
    if place is None:
        raise not_found()
    if place["removed_by"] == "band":
        return
    if row["status"] != "scheduled" or row["has_started"]:
        raise not_editable()
    if place["removed_by"] is None:
        await take_off(conn, row, band, "band", user)
    else:
        # The venue was quicker. The band has still said no, so this must last.
        await conn.execute(
            """UPDATE concert_performers SET removed_by = 'band'
               WHERE concert_id = %s AND band_id = %s""",
            (concert_id, band),
        )


async def cancel(conn: Connection, user: UUID, venue: UUID, concert_id: UUID) -> dict[str, Any]:
    row = await _to_edit(conn, venue, concert_id, lock=True)
    if row["status"] == "scheduled":
        if row["has_started"]:
            raise not_editable()
        row = await call_off(conn, row, user)
    return await show_one(conn, row)


async def call_off(
    conn: Connection, row: dict[str, Any], user: UUID | None = None
) -> dict[str, Any]:
    """Expects the row to be locked."""
    saved = await _save(conn, row | {"status": "cancelled"})
    fact = ConcertCancelled(concert=await snapshot(conn, saved))
    await publish(conn, saved, ConcertEvent(concert_cancelled=fact), user)
    return saved
