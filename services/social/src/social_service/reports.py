"""People report, a moderator decides (decision 0018).

Who reported something is never shown or logged, not even to moderators.
"""

import json
import uuid
from typing import Any
from uuid import UUID

from frikkinwave.profile.v1.profile_service_pb2 import ProfileSummary
from frikkinwave_service.database import Connection, fetch_one
from frikkinwave_service.errors import Unavailable
from frikkinwave_service.http import Problem
from frikkinwave_service.locks import lock_shared

from social_service.access import not_found
from social_service.models import Report
from social_service.posts import images_of
from social_service.targets import author_of, is_visible

MOST_A_DAY = 20


async def owner_of(conn: Connection, kind: str, target_id: UUID) -> UUID:
    """Who wrote it. For a profile, the profile itself."""
    if kind == "profile":
        return target_id
    row = await fetch_one(
        conn,
        """SELECT author_profile_id FROM posts WHERE %(kind)s = 'post' AND id = %(id)s
           UNION ALL
           SELECT author_profile_id FROM comments WHERE %(kind)s = 'comment' AND id = %(id)s""",
        kind=kind,
        id=target_id,
    )
    if row is None:
        raise not_found()
    owner: UUID = row["author_profile_id"]
    return owner


async def add(
    conn: Connection, reporter: UUID, report: Report, profile: ProfileSummary | None
) -> None:
    """profile is the reported profile, or None when it is a post or a comment."""
    owner = await owner_of(conn, report.target_type, report.target_id)
    # In the same order as everywhere: the profile, the post or comment, then the case.
    await lock_shared(conn, owner)
    evidence = await _evidence(conn, report, profile)
    # Two reports by one person at the same moment must both see the limit.
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"reporter {reporter}",)
    )
    case_id = await _open_case(conn, report, owner, evidence)
    added = await conn.execute(
        """INSERT INTO reports (case_id, reporter_user_id, reason, note)
           VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING""",
        (case_id, reporter, report.reason, report.note),
    )
    if not added.rowcount:
        return
    today = await fetch_one(
        conn,
        """SELECT count(*) AS count FROM reports
           WHERE reporter_user_id = %(user)s AND created_at > now() - interval '1 day'""",
        user=reporter,
    )
    if today and today["count"] > MOST_A_DAY:
        # Undoes everything above, a new case included.
        raise Problem(
            429, "rate_limited", "That is enough for today", headers={"Retry-After": "3600"}
        )
    await conn.execute(
        "UPDATE report_cases SET report_count = report_count + 1 WHERE id = %s", (case_id,)
    )


async def _evidence(
    conn: Connection, report: Report, profile: ProfileSummary | None
) -> dict[str, Any]:
    """What it says now. Locks it, so that it is not deleted before the case exists:
    deleting must see the case, to keep the images.
    """
    if profile:
        gone = await fetch_one(
            conn,
            "SELECT 1 FROM unavailable_profiles WHERE profile_id = %(id)s",
            id=UUID(profile.id),
        )
        if gone:
            raise not_found()
        images = [f"{profile.avatar_key}/512.webp"] if profile.avatar_key else []
        return {"text": f"{profile.display_name} (@{profile.handle})", "images": images}
    if report.target_type == "post":
        row = await fetch_one(
            conn, "SELECT caption FROM posts WHERE id = %(id)s FOR SHARE", id=report.target_id
        )
        if row is None or await author_of(conn, report.target_id) is None:
            raise not_found()
        found = (await images_of(conn, report.target_id))[report.target_id]
        return {
            "text": row["caption"],
            "images": [f"{i['image_key']}/{_good_enough(i['widths'])}.webp" for i in found],
        }
    row = await fetch_one(
        conn,
        """SELECT body, target_type, target_id FROM comments c
           WHERE id = %(id)s AND deleted_at IS NULL
             AND NOT EXISTS (SELECT 1 FROM unavailable_profiles
                             WHERE profile_id = c.author_profile_id)
           FOR SHARE OF c""",
        id=report.target_id,
    )
    if row is None or not await is_visible(conn, row["target_type"], row["target_id"]):
        raise not_found()
    return {"text": row["body"], "images": []}


def _good_enough(widths: list[int]) -> int:
    return max(width for width in widths if width <= max(1280, widths[0]))


async def _open_case(
    conn: Connection, report: Report, owner: UUID, evidence: dict[str, Any]
) -> UUID:
    """Everything reported about one thing is one case."""
    for _ in range(5):
        await conn.execute(
            """INSERT INTO report_cases (id, target_type, target_id, owner_profile_id, evidence)
               VALUES (%s, %s, %s, %s, %s)
               ON CONFLICT (target_type, target_id) WHERE status = 'open' DO NOTHING""",
            (uuid.uuid4(), report.target_type, report.target_id, owner, json.dumps(evidence)),
        )
        row = await fetch_one(
            conn,
            """SELECT id FROM report_cases
               WHERE target_type = %(kind)s AND target_id = %(id)s AND status = 'open'
               FOR UPDATE""",
            kind=report.target_type,
            id=report.target_id,
        )
        if row:
            found: UUID = row["id"]
            return found
        # A moderator closed it just now, so this report opens a new one.
    raise Unavailable
