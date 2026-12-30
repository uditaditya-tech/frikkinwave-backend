"""An avatar is shown only after media-worker has checked it (decision 0007). Until
then the old one stays.
"""

import uuid
from typing import Any
from uuid import UUID

from frikkinwave.common.v1.types_pb2 import MediaPurpose
from frikkinwave.events.v1.media_pb2 import MediaEvent, MediaRejectedReason
from frikkinwave.events.v1.profile_pb2 import ProfileEvent, ProfileUpdated
from frikkinwave.jobs.v1.media_deletions_pb2 import MediaDeletionJob
from frikkinwave.jobs.v1.media_uploads_pb2 import MediaUploadJob
from frikkinwave_service.database import Connection, fetch_one
from frikkinwave_service.http import Problem
from frikkinwave_service.storage import Storage

from profile_service import access
from profile_service.events import announce, publish, snapshot
from profile_service.models import ImageUpload

FORGET = """UPDATE profiles SET pending_avatar_id = NULL, pending_avatar_type = NULL,
                   pending_avatar_status = NULL, avatar_reject_reason = NULL
            WHERE id = %s"""


def show(row: dict[str, Any]) -> dict[str, Any] | None:
    if row["pending_avatar_id"] is None:
        return None
    return {
        "upload_id": str(row["pending_avatar_id"]),
        "status": row["pending_avatar_status"],
        "reject_reason": row["avatar_reject_reason"],
    }


async def _lock(conn: Connection, profile_id: UUID) -> dict[str, Any] | None:
    await access.lock_bands(conn, profile_id)
    return await fetch_one(
        conn,
        """SELECT status, avatar_key, pending_avatar_id, pending_avatar_type, pending_avatar_status
           FROM profiles WHERE id = %(id)s FOR NO KEY UPDATE""",
        id=profile_id,
    )


async def _open(conn: Connection, user_id: UUID, profile_id: UUID) -> dict[str, Any]:
    row = await _lock(conn, profile_id)
    if row is None or row["status"] not in {"active", "inactive"}:
        raise access.not_found()
    if not await access.controls(conn, user_id, profile_id):
        raise access.forbidden()
    return row


async def start(
    conn: Connection, storage: Storage, user_id: UUID, profile_id: UUID, body: ImageUpload
) -> dict[str, Any]:
    await _open(conn, user_id, profile_id)
    upload_id = uuid.uuid4()
    await conn.execute(
        """UPDATE profiles SET pending_avatar_id = %s, pending_avatar_type = %s,
                  pending_avatar_status = 'uploading', avatar_reject_reason = NULL
           WHERE id = %s""",
        (upload_id, body.content_type, profile_id),
    )
    link = storage.upload_link(f"uploads/{upload_id}", body.content_type, body.size_bytes)
    return {
        "upload_id": str(upload_id),
        "upload_url": link.url,
        "headers": link.headers,
        "expires_at": link.expires_at.isoformat(),
    }


async def complete(conn: Connection, user_id: UUID, profile_id: UUID, upload_id: UUID) -> None:
    row = await _open(conn, user_id, profile_id)
    if row["avatar_key"] == f"avatars/{upload_id}":
        return  # a repeat, after it was already approved
    if row["pending_avatar_id"] != upload_id:
        raise Problem(409, "upload_replaced", "A newer upload has replaced this one")
    if row["pending_avatar_status"] != "uploading":
        return
    await conn.execute(
        "UPDATE profiles SET pending_avatar_status = 'processing' WHERE id = %s", (profile_id,)
    )
    job = MediaUploadJob(
        file_id=str(upload_id),
        purpose=MediaPurpose.MEDIA_PURPOSE_AVATAR,
        owner_id=str(profile_id),
        source_key=f"uploads/{upload_id}",
        declared_content_type=row["pending_avatar_type"],
    )
    await announce(
        conn, "media.uploads", job, aggregate_id=str(upload_id), actor_user_id=str(user_id)
    )


async def checked(conn: Connection, event: MediaEvent) -> None:
    """media-worker's answer. A result for a replaced upload changes nothing here."""
    approved = event.WhichOneof("payload") == "media_approved"
    result = event.media_approved if approved else event.media_rejected
    if result.purpose != MediaPurpose.MEDIA_PURPOSE_AVATAR:
        return
    profile_id = UUID(result.owner_id)
    row = await _lock(conn, profile_id)
    is_newest = row is not None and row["pending_avatar_id"] == UUID(result.file_id)
    if not approved:
        if is_newest:
            unfit = event.media_rejected.reason == (
                MediaRejectedReason.MEDIA_REJECTED_REASON_MODERATION
            )
            await conn.execute(
                """UPDATE profiles SET pending_avatar_status = 'rejected',
                          avatar_reject_reason = %s WHERE id = %s""",
                ("moderation" if unfit else "invalid_file", profile_id),
            )
        return
    key = event.media_approved.key
    if row is None or not is_newest:
        await _delete(conn, profile_id, key)
        return
    await conn.execute(FORGET, (profile_id,))
    await conn.execute("UPDATE profiles SET avatar_key = %s WHERE id = %s", (key, profile_id))
    updated = ProfileUpdated(profile=await snapshot(conn, profile_id))
    await publish(conn, profile_id, ProfileEvent(profile_updated=updated))
    if row["avatar_key"]:
        await _delete(conn, profile_id, row["avatar_key"])


async def erase(conn: Connection, profile_id: UUID) -> None:
    """Expects the profile to be locked. An upload still being checked is deleted by
    checked(), because nothing waits for it any more.
    """
    row = await fetch_one(conn, "SELECT avatar_key FROM profiles WHERE id = %(id)s", id=profile_id)
    if row and row["avatar_key"]:
        await _delete(conn, profile_id, row["avatar_key"])
    await conn.execute(FORGET, (profile_id,))
    await conn.execute("UPDATE profiles SET avatar_key = NULL WHERE id = %s", (profile_id,))


async def _delete(conn: Connection, profile_id: UUID, key: str) -> None:
    await announce(
        conn,
        "media.deletions",
        MediaDeletionJob(image_keys=[key]),
        aggregate_id=str(profile_id),
    )
