"""Image posts. Nobody but the author sees one until every image is approved."""

import uuid
from typing import Any
from uuid import UUID

from frikkinwave.common.v1.types_pb2 import MediaPurpose
from frikkinwave.events.v1.media_pb2 import MediaEvent, MediaRejectedReason
from frikkinwave.events.v1.social_pb2 import (
    PostDeleted,
    PostPublished,
    PublishedImage,
    SocialEvent,
)
from frikkinwave.jobs.v1.media_uploads_pb2 import MediaUploadJob
from frikkinwave_service.database import Connection, fetch_all, fetch_one
from frikkinwave_service.links import public_url
from frikkinwave_service.paging import after, page
from frikkinwave_service.storage import Storage

from social_service.access import forbidden, not_found
from social_service.events import announce, delete_images, publish
from social_service.models import CreatePost

# The browser stopped before all images were sent. R2 has deleted them by now.
CLEAN = """DELETE FROM posts WHERE id IN (
               SELECT id FROM posts
               WHERE status = 'uploading' AND created_at < now() - interval '2 days' LIMIT 500)
           AND status = 'uploading'"""

IMAGES = """SELECT id, post_id, content_type, status, reject_reason, image_key, widths, width,
                   height
            FROM post_images WHERE post_id = ANY(%(ids)s) ORDER BY post_id, position"""


async def images_of(conn: Connection, *ids: UUID) -> dict[UUID, list[dict[str, Any]]]:
    found: dict[UUID, list[dict[str, Any]]] = {post_id: [] for post_id in ids}
    for row in await fetch_all(conn, IMAGES, ids=list(ids)):
        found[row["post_id"]].append(row)
    return found


async def show(conn: Connection, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    images = await images_of(conn, *(row["id"] for row in rows))
    return [
        {
            "id": str(row["id"]),
            "author_profile_id": str(row["author_profile_id"]),
            "caption": row["caption"],
            "status": row["status"],
            "images": [_show_image(image) for image in images[row["id"]]],
            "created_at": row["created_at"].isoformat(),
            "published_at": row["published_at"].isoformat() if row["published_at"] else None,
        }
        for row in rows
    ]


def _show_image(image: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(image["id"]),
        "status": image["status"],
        "reject_reason": image["reject_reason"],
        "sizes": [
            {"width": width, "url": public_url(image["image_key"], width)}
            for width in image["widths"] or ()
        ],
        "width": image["width"],
        "height": image["height"],
    }


async def find(conn: Connection, post_id: UUID) -> tuple[dict[str, Any], bool]:
    """The post, and whether everyone may see it."""
    row = await fetch_one(
        conn,
        """SELECT id, author_profile_id, caption, status, created_at, published_at,
                  p.status = 'published' AND NOT EXISTS (
                      SELECT 1 FROM unavailable_profiles
                      WHERE profile_id = p.author_profile_id) AS is_public
           FROM posts p WHERE id = %(id)s AND deleted_at IS NULL""",
        id=post_id,
    )
    if row is None:
        raise not_found()
    return row, row["is_public"]


async def list_by(conn: Connection, author: UUID, cursor: str | None, limit: int) -> dict[str, Any]:
    time, last = after(cursor)
    rows = await fetch_all(
        conn,
        """SELECT id, author_profile_id, caption, status, created_at, published_at
           FROM posts
           WHERE author_profile_id = %(author)s AND status = 'published' AND deleted_at IS NULL
             AND NOT EXISTS (SELECT 1 FROM unavailable_profiles WHERE profile_id = %(author)s)
             AND (%(time)s::timestamptz IS NULL OR (published_at, id) < (%(time)s, %(last)s::uuid))
           ORDER BY published_at DESC, id DESC LIMIT %(limit)s""",
        author=author,
        time=time,
        last=last,
        limit=limit + 1,
    )
    rows, following = page(rows, limit, time="published_at", row_id="id")
    return {"items": await show(conn, rows), "next_cursor": following}


async def create(
    conn: Connection, storage: Storage, author: UUID, body: CreatePost
) -> dict[str, Any]:
    post_id = uuid.uuid4()
    row = await fetch_one(
        conn,
        """INSERT INTO posts (id, author_profile_id, caption) VALUES (%(id)s, %(author)s, %(text)s)
           RETURNING id, author_profile_id, caption, status, created_at, published_at""",
        id=post_id,
        author=author,
        text=body.caption,
    )
    assert row is not None  # noqa: S101
    uploads = []
    for position, image in enumerate(body.images):
        image_id = uuid.uuid4()
        await conn.execute(
            """INSERT INTO post_images (id, post_id, position, content_type)
               VALUES (%s, %s, %s, %s)""",
            (image_id, post_id, position, image.content_type),
        )
        link = storage.upload_link(f"uploads/{image_id}", image.content_type, image.size_bytes)
        uploads.append(
            {
                "upload_id": str(image_id),
                "upload_url": link.url,
                "headers": link.headers,
                "expires_at": link.expires_at.isoformat(),
            }
        )
    (shown,) = await show(conn, [row])
    return {"post": shown, "uploads": uploads}


async def _lock_own(conn: Connection, author: UUID, post_id: UUID) -> dict[str, Any]:
    row = await fetch_one(
        conn,
        """SELECT id, author_profile_id, caption, status, created_at, published_at
           FROM posts WHERE id = %(id)s AND deleted_at IS NULL FOR UPDATE""",
        id=post_id,
    )
    if row is None or (row["author_profile_id"] != author and row["status"] != "published"):
        raise not_found()
    if row["author_profile_id"] != author:
        raise forbidden()
    return row


async def complete(conn: Connection, user: UUID, author: UUID, post_id: UUID) -> dict[str, Any]:
    row = await _lock_own(conn, author, post_id)
    if row["status"] == "uploading":
        await conn.execute("UPDATE posts SET status = 'processing' WHERE id = %s", (post_id,))
        row["status"] = "processing"
        for image in (await images_of(conn, post_id))[post_id]:
            job = MediaUploadJob(
                file_id=str(image["id"]),
                purpose=MediaPurpose.MEDIA_PURPOSE_POST_IMAGE,
                owner_id=str(post_id),
                source_key=f"uploads/{image['id']}",
                declared_content_type=image["content_type"],
            )
            await announce(
                conn,
                "media.uploads",
                job,
                aggregate_id=str(image["id"]),
                actor_user_id=str(user),
            )
    (shown,) = await show(conn, [row])
    return shown


async def delete(conn: Connection, author: UUID, post_id: UUID, user: UUID) -> None:
    await remove(conn, await _lock_own(conn, author, post_id), user)


async def remove(
    conn: Connection,
    row: dict[str, Any],
    user: UUID | None = None,
    *,
    even_if_reported: bool = False,
) -> None:
    """Expects the row to be locked. Images still being checked are deleted when their
    result arrives, in checked(). Images of a reported post wait for the moderator.
    """
    await conn.execute(
        "UPDATE posts SET deleted_at = now(), caption = '' WHERE id = %s", (row["id"],)
    )
    reported = await fetch_one(
        conn,
        """SELECT 1 FROM report_cases
           WHERE target_type = 'post' AND target_id = %(id)s AND status = 'open'""",
        id=row["id"],
    )
    if even_if_reported or not reported:
        await delete_files(conn, row["id"])
    if row["status"] == "published":
        fact = PostDeleted(post_id=str(row["id"]), author_profile_id=str(row["author_profile_id"]))
        await publish(conn, row["id"], SocialEvent(post_deleted=fact), user)


async def delete_files(conn: Connection, post_id: UUID) -> None:
    images = (await images_of(conn, post_id))[post_id]
    await delete_images(conn, post_id, [i["image_key"] for i in images if i["image_key"]])
    await conn.execute(
        """UPDATE report_cases SET evidence = jsonb_set(evidence, '{images}', '[]')
           WHERE target_type = 'post' AND target_id = %s AND evidence IS NOT NULL""",
        (post_id,),
    )


async def checked(conn: Connection, event: MediaEvent) -> None:
    """media-worker's answer about one image."""
    approved = event.WhichOneof("payload") == "media_approved"
    result = event.media_approved if approved else event.media_rejected
    if result.purpose != MediaPurpose.MEDIA_PURPOSE_POST_IMAGE:
        return
    post_id, image_id = UUID(result.owner_id), UUID(result.file_id)
    # Two images can finish at once. Without this lock each would see the other still
    # waiting, and the post would never be published.
    post = await fetch_one(
        conn, "SELECT deleted_at FROM posts WHERE id = %(id)s FOR UPDATE", id=post_id
    )
    if post is None or post["deleted_at"]:
        if approved:
            await delete_images(conn, post_id, [event.media_approved.key])
        return
    if not approved:
        unfit = event.media_rejected.reason == MediaRejectedReason.MEDIA_REJECTED_REASON_MODERATION
        await conn.execute(
            """UPDATE post_images SET status = 'rejected', reject_reason = %s
               WHERE id = %s AND status = 'pending'""",
            ("moderation" if unfit else "invalid_file", image_id),
        )
        await conn.execute(
            "UPDATE posts SET status = 'rejected' WHERE id = %s AND status = 'processing'",
            (post_id,),
        )
        return
    done = event.media_approved
    await conn.execute(
        """UPDATE post_images
           SET status = 'approved', image_key = %s, widths = %s, width = %s, height = %s
           WHERE id = %s AND status = 'pending'""",
        (done.key, list(done.widths), done.width, done.height, image_id),
    )
    published = await fetch_one(
        conn,
        """UPDATE posts SET status = 'published', published_at = clock_timestamp()
           WHERE id = %(id)s AND status = 'processing'
             AND NOT EXISTS (SELECT 1 FROM post_images
                             WHERE post_id = %(id)s AND status <> 'approved')
           RETURNING id, author_profile_id, caption, status, created_at, published_at""",
        id=post_id,
    )
    if published:
        await _announce(conn, published)


async def _announce(conn: Connection, post: dict[str, Any]) -> None:
    images = await images_of(conn, post["id"])
    fact = as_published(post, images[post["id"]])
    await publish(conn, post["id"], SocialEvent(post_published=fact))


def as_published(post: dict[str, Any], images: list[dict[str, Any]]) -> PostPublished:
    fact = PostPublished(
        post_id=str(post["id"]),
        author_profile_id=str(post["author_profile_id"]),
        caption=post["caption"],
        images=[
            PublishedImage(
                key=image["image_key"],
                widths=image["widths"],
                width=image["width"],
                height=image["height"],
            )
            for image in images
        ],
    )
    fact.published_at.FromDatetime(post["published_at"])
    return fact
