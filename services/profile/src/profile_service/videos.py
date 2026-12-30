import uuid
from typing import Any
from uuid import UUID

import psycopg
from frikkinwave.events.v1.profile_pb2 import (
    PerformanceVideoAdded,
    PerformanceVideoRemoved,
    ProfileEvent,
)
from frikkinwave_service import paging
from frikkinwave_service.database import Connection, fetch_all, fetch_one
from frikkinwave_service.http import Problem, invalid
from frikkinwave_service.links import youtube_video_id

from profile_service import access
from profile_service.events import publish
from profile_service.models import AddVideo


def _show(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "youtube_video_id": row["youtube_video_id"],
        "title": row["title"],
        "share_to_feed": row["share_to_feed"],
        "created_at": row["created_at"].isoformat(),
    }


async def _require_musician(conn: Connection, profile_id: UUID) -> None:
    if await access.visible_type(conn, profile_id) != "musician":
        raise access.not_found()


async def list_videos(
    conn: Connection, musician_id: UUID, cursor: str | None, limit: int
) -> dict[str, Any]:
    await _require_musician(conn, musician_id)
    time, row_id = paging.after(cursor)
    rows = await fetch_all(
        conn,
        """SELECT id, youtube_video_id, title, share_to_feed, created_at FROM profile_videos
           WHERE profile_id = %(id)s
             AND (%(time)s::timestamptz IS NULL
                  OR (created_at, id) < (%(time)s, %(row_id)s::uuid))
           ORDER BY created_at DESC, id DESC LIMIT %(limit)s""",
        id=musician_id,
        time=time,
        row_id=row_id,
        limit=limit + 1,
    )
    rows, next_cursor = paging.page(rows, limit, time="created_at", row_id="id")
    return {"items": [_show(row) for row in rows], "next_cursor": next_cursor}


async def _lock(conn: Connection, user_id: UUID, musician_id: UUID) -> None:
    await conn.execute("SELECT 1 FROM profiles WHERE id = %s FOR NO KEY UPDATE", (musician_id,))
    await _require_musician(conn, musician_id)
    if not await access.controls(conn, user_id, musician_id):
        raise access.forbidden()


async def add(conn: Connection, user_id: UUID, musician_id: UUID, body: AddVideo) -> dict[str, Any]:
    video = youtube_video_id(body.url)
    if video is None:
        raise invalid("url", "is not a link to a YouTube video")
    await _lock(conn, user_id, musician_id)
    try:
        row = await fetch_one(
            conn,
            """INSERT INTO profile_videos (id, profile_id, youtube_video_id, title, share_to_feed)
               VALUES (%(id)s, %(musician)s, %(video)s, %(title)s, %(share)s)
               RETURNING id, youtube_video_id, title, share_to_feed, created_at""",
            id=uuid.uuid4(),
            musician=musician_id,
            video=video,
            title=body.title,
            share=body.share_to_feed,
        )
    except psycopg.errors.UniqueViolation:
        raise Problem(409, "video_exists", "This video is already on the profile") from None
    assert row is not None  # noqa: S101
    added = PerformanceVideoAdded(
        video_id=str(row["id"]),
        profile_id=str(musician_id),
        youtube_video_id=video,
        title=body.title,
        share_to_feed=body.share_to_feed,
    )
    await publish(conn, musician_id, ProfileEvent(performance_video_added=added), user_id)
    return _show(row)


async def remove(conn: Connection, user_id: UUID, musician_id: UUID, video_id: UUID) -> None:
    await _lock(conn, user_id, musician_id)
    removed = await conn.execute(
        "DELETE FROM profile_videos WHERE id = %s AND profile_id = %s", (video_id, musician_id)
    )
    if not removed.rowcount:
        raise access.not_found()
    event = PerformanceVideoRemoved(video_id=str(video_id), profile_id=str(musician_id))
    await publish(conn, musician_id, ProfileEvent(performance_video_removed=event), user_id)
