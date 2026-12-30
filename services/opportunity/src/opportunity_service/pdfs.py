"""PDFs for applications. Private: their names and keys are never logged or announced,
except to media-worker.

upload link  -->  the browser sends the file  -->  complete  -->  media-worker checks it
"""

import uuid
from typing import Any
from uuid import UUID

from frikkinwave.common.v1.types_pb2 import MediaPurpose
from frikkinwave.events.v1.media_pb2 import MediaEvent
from frikkinwave.jobs.v1.media_uploads_pb2 import MediaUploadJob
from frikkinwave_service.database import Connection, fetch_all, fetch_one
from frikkinwave_service.http import Problem
from frikkinwave_service.storage import Storage

from opportunity_service.access import not_found
from opportunity_service.events import announce, delete_pdfs
from opportunity_service.models import StartPdfUpload

MOST_A_DAY = 20
PDF = MediaPurpose.MEDIA_PURPOSE_APPLICATION_PDF


async def start(
    conn: Connection, storage: Storage, owner: UUID, body: StartPdfUpload
) -> dict[str, Any]:
    # Two uploads started at the same moment must both see the limit.
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"uploads {owner}",)
    )
    await _forget_unused(conn, owner)
    today = await fetch_one(
        conn,
        """SELECT count(*) AS count FROM pdf_uploads
           WHERE owner_id = %(owner)s AND created_at > now() - interval '1 day'""",
        owner=owner,
    )
    if today and today["count"] >= MOST_A_DAY:
        raise Problem(
            429, "rate_limited", "That is enough for today", headers={"Retry-After": "3600"}
        )
    upload_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO pdf_uploads (id, owner_id, file_name) VALUES (%s, %s, %s)",
        (upload_id, owner, body.file_name),
    )
    link = storage.upload_link(f"uploads/{upload_id}", "application/pdf", body.size_bytes)
    return {
        "upload_id": str(upload_id),
        "upload_url": link.url,
        "headers": link.headers,
        "expires_at": link.expires_at.isoformat(),
    }


async def _forget_unused(conn: Connection, owner: UUID) -> None:
    """What no application used within a day. Done here, so that it needs no extra job."""
    old = await fetch_all(
        conn,
        # One that is being attached right now is locked, and skipped.
        """SELECT id FROM pdf_uploads p
           WHERE owner_id = %(owner)s AND created_at <= now() - interval '1 day'
             AND NOT EXISTS (SELECT 1 FROM application_attachments WHERE pdf_upload_id = p.id)
           ORDER BY id FOR UPDATE SKIP LOCKED""",
        owner=owner,
    )
    await delete_unused(conn, owner, [row["id"] for row in old])


async def delete_unused(conn: Connection, owner: UUID, uploads: list[UUID]) -> None:
    """Expects the rows to be locked, so that nobody attaches one in the meantime. Looks
    again, because somebody may have done so before the lock.
    """
    gone = await fetch_all(
        conn,
        """DELETE FROM pdf_uploads p
           WHERE id = ANY(%(ids)s)
             AND NOT EXISTS (SELECT 1 FROM application_attachments WHERE pdf_upload_id = p.id)
           RETURNING object_key""",
        ids=uploads,
    )
    await delete_pdfs(conn, owner, [row["object_key"] for row in gone if row["object_key"]])


async def find(
    conn: Connection, owner: UUID, upload_id: UUID, *, lock: bool = False
) -> dict[str, Any]:
    query = """SELECT id, file_name, status FROM pdf_uploads
               WHERE id = %(id)s AND owner_id = %(owner)s"""
    row = await (
        fetch_one(conn, query + " FOR UPDATE", id=upload_id, owner=owner)
        if lock
        else fetch_one(conn, query, id=upload_id, owner=owner)
    )
    if row is None:
        raise not_found()
    return row


def show(row: dict[str, Any]) -> dict[str, Any]:
    return {"id": str(row["id"]), "file_name": row["file_name"], "status": row["status"]}


async def complete(conn: Connection, user: UUID, owner: UUID, upload_id: UUID) -> dict[str, Any]:
    row = await find(conn, owner, upload_id, lock=True)
    if row["status"] == "uploading":
        await conn.execute("UPDATE pdf_uploads SET status = 'checking' WHERE id = %s", (upload_id,))
        row["status"] = "checking"
        job = MediaUploadJob(
            file_id=str(upload_id),
            purpose=PDF,
            owner_id=str(owner),
            source_key=f"uploads/{upload_id}",
            declared_content_type="application/pdf",
        )
        await announce(
            conn, "media.uploads", job, aggregate_id=str(upload_id), actor_user_id=str(user)
        )
    return show(row)


async def checked(conn: Connection, event: MediaEvent) -> None:
    """media-worker's answer. Other services' files are skipped."""
    kind = event.WhichOneof("payload")
    if kind == "media_approved" and event.media_approved.purpose == PDF:
        approved = event.media_approved
        saved = await conn.execute(
            """UPDATE pdf_uploads SET status = 'approved', object_key = %s
               WHERE id = %s AND status IN ('uploading', 'checking')""",
            (approved.key, UUID(approved.file_id)),
        )
        if not saved.rowcount and not await fetch_one(
            conn, "SELECT 1 FROM pdf_uploads WHERE id = %(id)s", id=UUID(approved.file_id)
        ):
            # Its owner was erased, or it took more than a day.
            await delete_pdfs(conn, UUID(approved.owner_id), [approved.key])
    elif kind == "media_rejected" and event.media_rejected.purpose == PDF:
        await conn.execute(
            """UPDATE pdf_uploads SET status = 'rejected'
               WHERE id = %s AND status IN ('uploading', 'checking')""",
            (UUID(event.media_rejected.file_id),),
        )


async def download(
    conn: Connection, storage: Storage, acting: UUID, attachment_id: UUID
) -> dict[str, Any]:
    """Only for the applicant and the author. For everyone else it does not exist."""
    row = await fetch_one(
        conn,
        """SELECT p.object_key, p.file_name
           FROM application_attachments t
           JOIN pdf_uploads p ON p.id = t.pdf_upload_id
           JOIN applications a ON a.id = t.application_id
           JOIN opportunities o ON o.id = a.opportunity_id
           WHERE t.id = %(id)s
             AND (a.applicant_id = %(acting)s
                  OR (o.author_id = %(acting)s
                      AND NOT EXISTS (SELECT 1 FROM unavailable_profiles
                                      WHERE profile_id = a.applicant_id)))""",
        id=attachment_id,
        acting=acting,
    )
    if row is None:
        raise not_found()
    link = storage.download_link(row["object_key"], row["file_name"])
    return {"url": link.url, "expires_at": link.expires_at.isoformat()}
