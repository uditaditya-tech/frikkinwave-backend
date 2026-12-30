"""Applying, and deciding.

What the applicant is not told: that they are shortlisted, and that a jam's author has
declined. A declined jam must look like an unanswered one in every way, so whatever ends
the unanswered ones ends the declined ones too (OPEN_TO_THE_APPLICANT).
"""

import uuid
from typing import Any
from uuid import UUID

from frikkinwave.events.v1.opportunity_pb2 import (
    ApplicationEnded,
    ApplicationReceived,
    ApplicationRejected,
    ApplicationSelected,
    OpportunityEvent,
)
from frikkinwave_service.database import Connection, fetch_all, fetch_one
from frikkinwave_service.http import Problem
from frikkinwave_service.paging import after, page

from opportunity_service import opportunities, pdfs
from opportunity_service.access import enter, forbidden, not_found, refuse_blocked
from opportunity_service.events import TYPES, publish
from opportunity_service.models import Apply, Link, Pdf

UNDECIDED = {"applied", "shortlisted"}


def already_decided() -> Problem:
    return Problem(409, "already_decided", "This application is already decided")


def is_open_to_the_applicant(row: dict[str, Any]) -> bool:
    return row["status"] in UNDECIDED or (row["status"] == "rejected" and row["type"] == "jam")


# --- Reading ---


async def show(
    conn: Connection, rows: list[dict[str, Any]], *, to_applicant: bool
) -> list[dict[str, Any]]:
    attached: dict[UUID, list[dict[str, str]]] = {row["id"]: [] for row in rows}
    for item in await fetch_all(
        conn,
        """SELECT t.id, t.application_id, t.kind, t.url, t.youtube_video_id, p.file_name
           FROM application_attachments t LEFT JOIN pdf_uploads p ON p.id = t.pdf_upload_id
           WHERE t.application_id = ANY(%(ids)s) ORDER BY t.application_id, t.position""",
        ids=list(attached),
    ):
        value = {field: item[field] for field in ("file_name", "url", "youtube_video_id")}
        attached[item["application_id"]].append(
            {"id": str(item["id"]), "kind": item["kind"]}
            | {field: text for field, text in value.items() if text is not None}
        )
    return [
        {
            "id": str(row["id"]),
            "opportunity_id": str(row["opportunity_id"]),
            "applicant_profile_id": str(row["applicant_id"]),
            "message": row["message"],
            "attachments": attached[row["id"]],
            "status": "applied"
            if to_applicant and is_open_to_the_applicant(row)
            else row["status"],
            "created_at": row["created_at"].isoformat(),
        }
        for row in rows
    ]


async def find(
    conn: Connection, acting: UUID, application_id: UUID, *, lock: bool = False
) -> dict[str, Any]:
    """Only for the two sides. For everyone else it does not exist."""
    query = """SELECT a.id, a.opportunity_id, a.applicant_id, a.message, a.status, a.created_at,
                      o.type, o.author_id
               FROM applications a JOIN opportunities o ON o.id = a.opportunity_id
               WHERE a.id = %(id)s
                 AND (a.applicant_id = %(acting)s
                      OR (o.author_id = %(acting)s
                          AND NOT EXISTS (SELECT 1 FROM unavailable_profiles
                                          WHERE profile_id = a.applicant_id)))"""
    row = await (
        fetch_one(conn, query + " FOR UPDATE OF a", id=application_id, acting=acting)
        if lock
        else fetch_one(conn, query, id=application_id, acting=acting)
    )
    if row is None:
        raise not_found()
    return row


async def get(conn: Connection, acting: UUID, application_id: UUID) -> dict[str, Any]:
    row = await find(conn, acting, application_id)
    (shown,) = await show(conn, [row], to_applicant=row["applicant_id"] == acting)
    return shown


async def sent_by(
    conn: Connection, applicant: UUID, cursor: str | None, limit: int
) -> dict[str, Any]:
    time, last = after(cursor)
    rows = await fetch_all(
        conn,
        """SELECT a.id, a.opportunity_id, a.applicant_id, a.message, a.status, a.created_at,
                  o.type, o.author_id
           FROM applications a JOIN opportunities o ON o.id = a.opportunity_id
           WHERE a.applicant_id = %(applicant)s
             AND (%(time)s::timestamptz IS NULL
                  OR (a.created_at, a.id) < (%(time)s, %(last)s::uuid))
           ORDER BY a.created_at DESC, a.id DESC LIMIT %(limit)s""",
        applicant=applicant,
        time=time,
        last=last,
        limit=limit + 1,
    )
    rows, following = page(rows, limit, time="created_at", row_id="id")
    return {"items": await show(conn, rows, to_applicant=True), "next_cursor": following}


async def received(
    conn: Connection,
    author: UUID,
    opportunity_id: UUID,
    status: str | None,
    cursor: str | None,
    limit: int,
) -> dict[str, Any]:
    if (await opportunities.find(conn, opportunity_id))["author_id"] != author:
        raise forbidden()
    time, last = after(cursor)
    rows = await fetch_all(
        conn,
        """SELECT a.id, a.opportunity_id, a.applicant_id, a.message, a.status, a.created_at,
                  o.type, o.author_id
           FROM applications a JOIN opportunities o ON o.id = a.opportunity_id
           WHERE a.opportunity_id = %(opportunity)s
             AND (%(status)s::text IS NULL OR a.status = %(status)s)
             AND NOT EXISTS (SELECT 1 FROM unavailable_profiles WHERE profile_id = a.applicant_id)
             AND (%(time)s::timestamptz IS NULL
                  OR (a.created_at, a.id) < (%(time)s, %(last)s::uuid))
           ORDER BY a.created_at DESC, a.id DESC LIMIT %(limit)s""",
        opportunity=opportunity_id,
        status=status,
        time=time,
        last=last,
        limit=limit + 1,
    )
    rows, following = page(rows, limit, time="created_at", row_id="id")
    return {"items": await show(conn, rows, to_applicant=False), "next_cursor": following}


# --- Applying ---


async def apply(
    conn: Connection, user: UUID, applicant: UUID, author: UUID, opportunity_id: UUID, body: Apply
) -> dict[str, Any]:
    await enter(conn, applicant, author)
    await refuse_blocked(conn, applicant, author)
    # Closing waits for this, and this waits for closing. So nobody applies to one that
    # closed a moment earlier.
    is_open = await fetch_one(
        conn,
        """SELECT type FROM opportunities
           WHERE id = %(id)s AND status = 'open' AND closes_at > now() FOR SHARE""",
        id=opportunity_id,
    )
    if is_open is None:
        raise opportunities.closed()
    application_id = uuid.uuid4()
    added = await conn.execute(
        """INSERT INTO applications (id, opportunity_id, applicant_id, message)
           VALUES (%s, %s, %s, %s) ON CONFLICT (opportunity_id, applicant_id) DO NOTHING""",
        (application_id, opportunity_id, applicant, body.message),
    )
    if not added.rowcount:
        raise Problem(409, "already_applied", "You have applied to this before")
    await _attach(conn, applicant, application_id, body)
    fact = ApplicationReceived(
        application_id=str(application_id),
        opportunity_id=str(opportunity_id),
        type=TYPES[is_open["type"]],
        author_profile_id=str(author),
        applicant_profile_id=str(applicant),
    )
    await publish(conn, opportunity_id, OpportunityEvent(application_received=fact), user)
    return await get(conn, applicant, application_id)


async def _attach(conn: Connection, applicant: UUID, application_id: UUID, body: Apply) -> None:
    wanted = {item.upload_id for item in body.attachments if isinstance(item, Pdf)}
    ready = await fetch_all(
        conn,
        # Locked, so that they are not deleted as unused at this moment.
        """SELECT id FROM pdf_uploads
           WHERE id = ANY(%(ids)s) AND owner_id = %(owner)s AND status = 'approved'
           ORDER BY id FOR SHARE""",
        ids=list(wanted),
        owner=applicant,
    )
    if len(ready) < len(wanted):
        raise Problem(409, "file_not_ready", "A PDF is not uploaded and checked yet")
    for position, item in enumerate(body.attachments):
        await conn.execute(
            """INSERT INTO application_attachments
                   (id, application_id, position, kind, pdf_upload_id, url, youtube_video_id)
               VALUES (%s, %s, %s, %s, %s, %s, %s)""",
            (
                uuid.uuid4(),
                application_id,
                position,
                item.kind,
                item.upload_id if isinstance(item, Pdf) else None,
                item.url if isinstance(item, Link) else None,
                item.url if not isinstance(item, Pdf | Link) else None,
            ),
        )


# --- Deciding ---


async def decide(
    conn: Connection, user: UUID, acting: UUID, application_id: UUID, decision: str
) -> dict[str, Any]:
    """Of two admins deciding at once, the first one wins."""
    row = await find(conn, acting, application_id)
    is_applicant = row["applicant_id"] == acting
    if is_applicant != (decision == "withdraw"):
        raise not_found()
    if is_applicant:
        # Whatever has happened to the author, people can take back what they sent.
        await enter(conn, acting, refusal=not_found)
    else:
        await enter(conn, acting, row["applicant_id"], refusal=not_found)
    row = await find(conn, acting, application_id, lock=True)
    match decision:
        case "withdraw":
            if is_open_to_the_applicant(row):
                await end(conn, row, "withdrawn", user)
            elif row["status"] != "withdrawn":
                raise already_decided()
        case "shortlist":
            if row["status"] not in UNDECIDED:
                raise already_decided()
            await conn.execute(
                "UPDATE applications SET status = 'shortlisted' WHERE id = %s", (application_id,)
            )
        case _:
            if row["status"] not in UNDECIDED:
                raise already_decided()
            await _settle(conn, row, user, is_selected=decision == "select")
    return await get(conn, acting, application_id)


async def _settle(conn: Connection, row: dict[str, Any], user: UUID, *, is_selected: bool) -> None:
    await conn.execute(
        """UPDATE applications SET status = %s, decided_by = %s, decided_at = now()
           WHERE id = %s""",
        ("selected" if is_selected else "rejected", user, row["id"]),
    )
    sides = {
        "application_id": str(row["id"]),
        "opportunity_id": str(row["opportunity_id"]),
        "author_profile_id": str(row["author_id"]),
        "applicant_profile_id": str(row["applicant_id"]),
    }
    kind = TYPES[row["type"]]
    event = (
        OpportunityEvent(
            application_selected=ApplicationSelected(
                **sides, type=kind, selected_by_user_id=str(user)
            )
        )
        if is_selected
        else OpportunityEvent(application_rejected=ApplicationRejected(**sides, type=kind))
    )
    await publish(conn, row["opportunity_id"], event, user)


async def end(conn: Connection, row: dict[str, Any], status: str, user: UUID | None = None) -> None:
    """Withdrawn or cancelled. Expects the row to be locked. Its PDFs go too, unless
    another application uses them.
    """
    files = await fetch_all(
        conn,
        """SELECT id FROM pdf_uploads
           WHERE id IN (SELECT pdf_upload_id FROM application_attachments
                        WHERE application_id = %(id)s)
           ORDER BY id FOR UPDATE""",
        id=row["id"],
    )
    await conn.execute(
        "DELETE FROM application_attachments WHERE application_id = %s AND kind = 'pdf'",
        (row["id"],),
    )
    await pdfs.delete_unused(conn, row["applicant_id"], [file["id"] for file in files])
    await conn.execute(
        """UPDATE applications SET status = %s, decided_by = NULL, decided_at = NULL
           WHERE id = %s""",
        (status, row["id"]),
    )
    fact = ApplicationEnded(
        application_id=str(row["id"]), opportunity_id=str(row["opportunity_id"])
    )
    await publish(conn, row["opportunity_id"], OpportunityEvent(application_ended=fact), user)
