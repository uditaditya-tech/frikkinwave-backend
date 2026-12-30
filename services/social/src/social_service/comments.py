import uuid
from typing import Any
from uuid import UUID

from frikkinwave.events.v1.social_pb2 import CommentAdded, CommentDeleted, SocialEvent
from frikkinwave_service.database import Connection, fetch_all, fetch_one
from frikkinwave_service.paging import after, page

from social_service.access import enter, forbidden, not_found
from social_service.events import publish
from social_service.models import AddComment
from social_service.targets import author_of, is_visible, target


def show(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "author_profile_id": str(row["author_profile_id"]),
        "body": row["body"],
        "created_at": row["created_at"].isoformat(),
    }


async def list_on(
    conn: Connection, kind: str, target_id: UUID, cursor: str | None, limit: int
) -> dict[str, Any]:
    time, last = after(cursor)
    if not await is_visible(conn, kind, target_id):
        return {"items": [], "next_cursor": None}
    rows = await fetch_all(
        conn,
        """SELECT id, target_type, target_id, author_profile_id, body, created_at FROM comments c
           WHERE target_type = %(kind)s AND target_id = %(id)s AND deleted_at IS NULL
             AND NOT EXISTS (SELECT 1 FROM unavailable_profiles
                             WHERE profile_id = c.author_profile_id)
             AND (%(time)s::timestamptz IS NULL OR (created_at, id) < (%(time)s, %(last)s::uuid))
           ORDER BY created_at DESC, id DESC LIMIT %(limit)s""",
        kind=kind,
        id=target_id,
        time=time,
        last=last,
        limit=limit + 1,
    )
    rows, following = page(rows, limit, time="created_at", row_id="id")
    return {"items": [show(row) for row in rows], "next_cursor": following}


async def add(conn: Connection, user: UUID, acting: UUID, body: AddComment) -> dict[str, Any]:
    await enter(conn, acting)
    owner = None
    if body.target_type == "post":
        # Text must not appear on a post that is being deleted. Deleting waits for this.
        await conn.execute("SELECT 1 FROM posts WHERE id = %s FOR SHARE", (body.target_id,))
        owner = await author_of(conn, body.target_id)
        if owner is None:
            raise not_found()
    elif not await is_visible(conn, body.target_type, body.target_id):
        raise not_found()
    comment_id = uuid.uuid4()
    added = await conn.execute(
        """INSERT INTO comments
               (id, target_type, target_id, author_profile_id, client_comment_id, body)
           VALUES (%s, %s, %s, %s, %s, %s)
           ON CONFLICT (author_profile_id, client_comment_id) DO NOTHING""",
        (comment_id, body.target_type, body.target_id, acting, body.client_comment_id, body.body),
    )
    row = await fetch_one(
        conn,
        """SELECT id, target_type, target_id, author_profile_id, body, created_at
           FROM comments WHERE author_profile_id = %(author)s
             AND client_comment_id = %(client_id)s AND deleted_at IS NULL""",
        author=acting,
        client_id=body.client_comment_id,
    )
    if row is None:
        raise not_found()  # sent again after it was deleted
    if added.rowcount:
        fact = CommentAdded(
            comment_id=str(comment_id),
            target=target(body.target_type, body.target_id),
            author_profile_id=str(acting),
            body=body.body,
            target_owner_profile_id=str(owner or ""),
        )
        await publish(conn, body.target_id, SocialEvent(comment_added=fact), user)
    return show(row)


async def delete(conn: Connection, user: UUID, acting: UUID, comment_id: UUID) -> None:
    await enter(conn, acting)
    row = await fetch_one(
        conn,
        """SELECT c.id, c.target_type, c.target_id, c.author_profile_id,
                  p.author_profile_id AS post_author
           FROM comments c
           LEFT JOIN posts p ON c.target_type = 'post' AND p.id = c.target_id
           WHERE c.id = %(id)s AND c.deleted_at IS NULL FOR UPDATE OF c""",
        id=comment_id,
    )
    if row is None:
        raise not_found()
    if acting not in {row["author_profile_id"], row["post_author"]}:
        raise forbidden()
    await remove(conn, row, user)


async def remove(conn: Connection, row: dict[str, Any], user: UUID | None = None) -> None:
    """Expects the row to be locked."""
    await conn.execute(
        "UPDATE comments SET deleted_at = now(), body = '' WHERE id = %s", (row["id"],)
    )
    fact = CommentDeleted(
        comment_id=str(row["id"]), target=target(row["target_type"], row["target_id"])
    )
    await publish(conn, row["target_id"], SocialEvent(comment_deleted=fact), user)
