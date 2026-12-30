"""What Profile does when another service announces something."""

from collections.abc import Sequence
from uuid import UUID

from frikkinwave.events.v1.auth_pb2 import AuthEvent
from frikkinwave.events.v1.media_pb2 import MediaEvent
from frikkinwave.events.v1.moderation_pb2 import ModerationEvent
from frikkinwave.events.v1.opportunity_pb2 import OpportunityEvent
from frikkinwave.events.v1.profile_pb2 import MemberLeftReason
from frikkinwave_service.database import Connection, fetch_all, fetch_one
from frikkinwave_service.errors import Unavailable
from google.protobuf.message import Message

from profile_service import access, avatars, members
from profile_service.closing import cancel_for_musician
from profile_service.events import publish_status
from profile_service.requests import invite_from_audition

TOPICS: dict[str, type[Message]] = {
    "auth.events": AuthEvent,
    "moderation.events": ModerationEvent,
    "opportunity.events": OpportunityEvent,
    "media.events": MediaEvent,
}


async def react(conn: Connection, events: Sequence[Message]) -> None:
    for event in events:
        if isinstance(event, AuthEvent):
            await _auth(conn, event)
        elif isinstance(event, ModerationEvent):
            await _moderation(conn, event)
        elif isinstance(event, OpportunityEvent) and event.HasField("application_selected"):
            await invite_from_audition(conn, event.application_selected)
        elif isinstance(event, MediaEvent):
            await avatars.checked(conn, event)


async def _auth(conn: Connection, event: AuthEvent) -> None:
    match event.WhichOneof("payload"):
        case "user_deletion_requested":
            await _hide_user(
                conn,
                UUID(event.user_deletion_requested.user_id),
                "owner_deleting",
                MemberLeftReason.MEMBER_LEFT_REASON_ACCOUNT_DELETED,
            )
        case "user_banned":
            await _hide_user(
                conn,
                UUID(event.user_banned.user_id),
                "owner_banned",
                MemberLeftReason.MEMBER_LEFT_REASON_ACCOUNT_BANNED,
            )
        case "user_unbanned":
            await _show_user(conn, UUID(event.user_unbanned.user_id))
        case "user_erased":
            await _erase_user(conn, UUID(event.user_erased.user_id))


async def _moderation(conn: Connection, event: ModerationEvent) -> None:
    match event.WhichOneof("payload"):
        case "profile_hide_decided":
            profile_id = UUID(event.profile_hide_decided.profile_id)
            await access.lock_bands(conn, profile_id)
            await _hide(conn, profile_id, "moderator")
        case "profile_hide_lifted":
            profile_id = UUID(event.profile_hide_lifted.profile_id)
            await access.lock_bands(conn, profile_id)
            await _lift(conn, profile_id, "moderator")


async def _hide(conn: Connection, profile_id: UUID, reason: str) -> None:
    before = await fetch_one(
        conn, "SELECT status FROM profiles WHERE id = %(id)s FOR UPDATE", id=profile_id
    )
    if before is None or before["status"] == "deleted":
        return
    await conn.execute(
        """UPDATE profiles SET status = 'hidden', hidden_reasons = hidden_reasons || %s::text
           WHERE id = %s AND %s <> ALL (hidden_reasons)""",
        (reason, profile_id, reason),
    )
    if before["status"] != "hidden":
        await publish_status(conn, profile_id)


async def _lift(conn: Connection, profile_id: UUID, reason: str) -> None:
    lifted = await fetch_one(
        conn,
        """UPDATE profiles p
           SET hidden_reasons = array_remove(hidden_reasons, %(reason)s),
               status = CASE
                   WHEN hidden_reasons <> ARRAY[%(reason)s] THEN 'hidden'
                   WHEN type = 'band' AND NOT EXISTS (
                       SELECT 1 FROM band_members WHERE band_id = p.id AND left_at IS NULL)
                       THEN 'inactive'
                   ELSE 'active' END
           WHERE id = %(id)s AND %(reason)s = ANY (hidden_reasons)
           RETURNING status""",
        id=profile_id,
        reason=reason,
    )
    if lifted and lifted["status"] != "hidden":
        await publish_status(conn, profile_id)


async def _bands_of(conn: Connection, user_id: UUID) -> set[UUID]:
    """Bands this user's musician is in, or has a pending request with."""
    rows = await fetch_all(
        conn,
        """SELECT m.band_id FROM band_members m JOIN profiles p ON p.id = m.musician_id
           WHERE p.owner_user_id = %(user)s AND m.left_at IS NULL
           UNION
           SELECT r.band_id FROM membership_requests r JOIN profiles p ON p.id = r.musician_id
           WHERE p.owner_user_id = %(user)s AND r.status = 'pending'""",
        user=user_id,
    )
    return {row["band_id"] for row in rows}


async def _lock_everything(conn: Connection, user_id: UUID) -> list[tuple[UUID, str]]:
    """The user, then their bands, then their profiles. Returns the profiles."""
    await access.lock_user(conn, user_id)
    bands = await _bands_of(conn, user_id)
    await access.lock_bands(conn, *bands)
    owned = await fetch_all(
        conn,
        """SELECT id, type FROM profiles
           WHERE owner_user_id = %(user)s AND status <> 'deleted' ORDER BY id FOR UPDATE""",
        user=user_id,
    )
    if not await _bands_of(conn, user_id) <= bands:
        # They joined one more band just before the last lock. Start again.
        raise Unavailable
    return [(row["id"], row["type"]) for row in owned]


async def _hide_user(
    conn: Connection, user_id: UUID, reason: str, left: "MemberLeftReason.ValueType"
) -> list[tuple[UUID, str]]:
    owned = await _lock_everything(conn, user_id)
    await conn.execute(
        """INSERT INTO unavailable_users (user_id, reason) VALUES (%s, %s)
           ON CONFLICT (user_id) DO UPDATE SET reason = excluded.reason""",
        (user_id, reason),
    )
    for profile_id, kind in owned:
        await _hide(conn, profile_id, reason)
        if kind == "musician":
            for band in await fetch_all(
                conn,
                """SELECT band_id FROM band_members
                   WHERE musician_id = %(id)s AND left_at IS NULL ORDER BY band_id""",
                id=profile_id,
            ):
                await members.end(conn, band["band_id"], profile_id, left)
            await cancel_for_musician(conn, profile_id)
    return owned


async def _show_user(conn: Connection, user_id: UUID) -> None:
    owned = await _lock_everything(conn, user_id)
    await conn.execute("DELETE FROM unavailable_users WHERE user_id = %s", (user_id,))
    for profile_id, _ in owned:
        await _lift(conn, profile_id, "owner_banned")


async def _erase_user(conn: Connection, user_id: UUID) -> None:
    """Removes everything about the person. Rows stay where others point at them."""
    owned = await _hide_user(
        conn, user_id, "owner_deleting", MemberLeftReason.MEMBER_LEFT_REASON_ACCOUNT_DELETED
    )
    for profile_id, _ in owned:
        await avatars.erase(conn, profile_id)
        for statement in (
            "DELETE FROM profile_videos WHERE profile_id = %(id)s",
            "DELETE FROM profile_genres WHERE profile_id = %(id)s",
            "DELETE FROM musician_instruments WHERE musician_id = %(id)s",
            "UPDATE musicians SET experience_years = NULL WHERE profile_id = %(id)s",
            """DELETE FROM band_member_instruments WHERE band_member_id IN (
                   SELECT id FROM band_members WHERE musician_id = %(id)s)""",
            "DELETE FROM band_members WHERE musician_id = %(id)s",
            "DELETE FROM membership_requests WHERE musician_id = %(id)s",
            """DELETE FROM blocks
               WHERE blocker_profile_id = %(id)s OR blocked_profile_id = %(id)s""",
            """UPDATE jampads SET area = '', address = '', lat = 0, lng = 0, hourly_rate = NULL,
                   currency = NULL, capacity = NULL, is_address_public = false
               WHERE profile_id = %(id)s""",
            """UPDATE venues SET address = '', lat = 0, lng = 0, capacity = NULL
               WHERE profile_id = %(id)s""",
            # ZZ is reserved for "unknown country".
            """UPDATE profiles
               SET status = 'deleted', hidden_reasons = '{}', display_name = 'Deleted', bio = '',
                   handle = 'deleted_' || left(replace(id::text, '-', ''), 22),
                   city = '', country = 'ZZ'
               WHERE id = %(id)s""",
        ):
            await conn.execute(statement, {"id": profile_id})
        await publish_status(conn, profile_id)
    await conn.execute("DELETE FROM unavailable_users WHERE user_id = %s", (user_id,))
