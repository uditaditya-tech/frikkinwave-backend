"""What Opportunity does when a file is checked, or a profile is blocked, hidden,
deleted or left without members.
"""

from collections.abc import Sequence
from uuid import UUID

from frikkinwave.common.v1.types_pb2 import ProfileStatus
from frikkinwave.events.v1.media_pb2 import MediaEvent
from frikkinwave.events.v1.profile_pb2 import ProfileEvent
from frikkinwave_service.database import Connection, fetch_all
from frikkinwave_service.locks import lock_alone
from google.protobuf.message import Message

from opportunity_service import applications, jams, opportunities, pdfs
from opportunity_service.events import delete_pdfs

TOPICS: dict[str, type[Message]] = {"profile.events": ProfileEvent, "media.events": MediaEvent}
NAMES = {
    ProfileStatus.PROFILE_STATUS_HIDDEN: "hidden",
    ProfileStatus.PROFILE_STATUS_INACTIVE: "inactive",
    ProfileStatus.PROFILE_STATUS_DELETED: "deleted",
}


async def react(conn: Connection, messages: Sequence[Message]) -> None:
    for message in messages:
        if isinstance(message, ProfileEvent):
            await _profile(conn, message)
        elif isinstance(message, MediaEvent):
            await pdfs.checked(conn, message)


async def _profile(conn: Connection, event: ProfileEvent) -> None:
    match event.WhichOneof("payload"):
        case "profile_blocked":
            blocked = event.profile_blocked
            await _block(conn, UUID(blocked.blocker_profile_id), UUID(blocked.blocked_profile_id))
        case "profile_unblocked":
            unblocked = event.profile_unblocked
            await conn.execute(
                "DELETE FROM blocks WHERE blocker_profile_id = %s AND blocked_profile_id = %s",
                (UUID(unblocked.blocker_profile_id), UUID(unblocked.blocked_profile_id)),
            )
        case "profile_status_changed":
            changed = event.profile_status_changed
            await _status(
                conn, UUID(changed.profile_id), changed.status, event.metadata.aggregate_version
            )


async def _block(conn: Connection, blocker: UUID, blocked: UUID) -> None:
    await lock_alone(conn, blocker, blocked)
    await conn.execute(
        """INSERT INTO blocks (blocker_profile_id, blocked_profile_id) VALUES (%s, %s)
           ON CONFLICT DO NOTHING""",
        (blocker, blocked),
    )
    await _cancel_applications(conn, applicants=[blocker, blocked], authors=[blocker, blocked])
    await _cancel_invites(conn, [blocker, blocked], both=True)


async def _status(
    conn: Connection, profile_id: UUID, status: "ProfileStatus.ValueType", version: int
) -> None:
    await lock_alone(conn, profile_id)
    if status == ProfileStatus.PROFILE_STATUS_ACTIVE:
        await conn.execute(
            """DELETE FROM unavailable_profiles
               WHERE profile_id = %s AND version < %s AND status <> 'deleted'""",
            (profile_id, version),
        )
        return
    name = NAMES[status]
    saved = await conn.execute(
        """INSERT INTO unavailable_profiles AS t (profile_id, status, version) VALUES (%s, %s, %s)
           ON CONFLICT (profile_id) DO UPDATE
           SET status = excluded.status, version = excluded.version, updated_at = now()
           WHERE t.version < excluded.version AND t.status <> 'deleted'""",
        (profile_id, name, version),
    )
    # Hiding can be undone, so it changes nothing here (decision 0024).
    if name == "hidden" or not saved.rowcount:
        return
    await _close_posts(conn, profile_id)
    if name == "deleted":
        await _erase(conn, profile_id)


async def _close_posts(conn: Connection, author: UUID) -> None:
    for row in await fetch_all(
        conn,
        """SELECT id, type, author_id FROM opportunities
           WHERE author_id = %(author)s AND status = 'open' AND closes_at > now()
           ORDER BY id FOR UPDATE""",
        author=author,
    ):
        await opportunities.close_locked(conn, row)
    # Nobody is left to decide.
    await _cancel_applications(conn, applicants=None, authors=[author])


async def _cancel_applications(
    conn: Connection, *, applicants: list[UUID] | None, authors: list[UUID] | None
) -> None:
    """The undecided ones. None means anybody. A declined jam is cancelled as well, or its
    applicant could tell it from an unanswered one.
    """
    for row in await fetch_all(
        conn,
        """SELECT a.id, a.opportunity_id, a.applicant_id
           FROM applications a JOIN opportunities o ON o.id = a.opportunity_id
           WHERE (%(applicants)s::uuid[] IS NULL OR a.applicant_id = ANY(%(applicants)s))
             AND (%(authors)s::uuid[] IS NULL OR o.author_id = ANY(%(authors)s))
             AND (a.status IN ('applied', 'shortlisted')
                  OR (a.status = 'rejected' AND o.type = 'jam'))
           ORDER BY a.id FOR UPDATE OF a""",
        applicants=applicants,
        authors=authors,
    ):
        await applications.end(conn, row, "cancelled")


async def _cancel_invites(conn: Connection, people: list[UUID], *, both: bool = False) -> None:
    """The open ones of these people, or only between them. A declined one is cancelled
    for the same reason as above.
    """
    for row in await fetch_all(
        conn,
        """SELECT id FROM jam_invites
           WHERE status IN ('pending', 'rejected') AND expires_at > now()
             AND CASE WHEN %(both)s
                      THEN inviter_id = ANY(%(people)s) AND invitee_id = ANY(%(people)s)
                      ELSE inviter_id = ANY(%(people)s) OR invitee_id = ANY(%(people)s) END
           ORDER BY id FOR UPDATE""",
        people=people,
        both=both,
    ):
        await jams.end(conn, row, "cancelled")


async def _erase(conn: Connection, profile_id: UUID) -> None:
    """Everything this profile wrote or uploaded."""
    await conn.execute(
        "UPDATE opportunities SET title = 'Deleted', description = '' WHERE author_id = %s",
        (profile_id,),
    )
    await _cancel_applications(conn, applicants=[profile_id], authors=None)
    await conn.execute(
        """DELETE FROM application_attachments
           WHERE application_id IN (SELECT id FROM applications WHERE applicant_id = %s)""",
        (profile_id,),
    )
    await conn.execute(
        "UPDATE applications SET message = '' WHERE applicant_id = %s", (profile_id,)
    )
    files = await fetch_all(
        conn, "DELETE FROM pdf_uploads WHERE owner_id = %(id)s RETURNING object_key", id=profile_id
    )
    await delete_pdfs(conn, profile_id, [row["object_key"] for row in files if row["object_key"]])
    await _cancel_invites(conn, [profile_id])
    await conn.execute("UPDATE jam_invites SET message = '' WHERE inviter_id = %s", (profile_id,))
    await conn.execute(
        "DELETE FROM blocks WHERE blocker_profile_id = %s OR blocked_profile_id = %s",
        (profile_id, profile_id),
    )
