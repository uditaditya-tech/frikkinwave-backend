"""Turns events into alerts. Decision 0012 lists who is told about what."""

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from frikkinwave.common.v1.types_pb2 import TargetType
from frikkinwave.events.v1.auth_pb2 import AuthEvent
from frikkinwave.events.v1.chat_pb2 import ChatEvent
from frikkinwave.events.v1.concert_pb2 import ConcertEvent, ConcertSnapshot, PerformerRemovedBy
from frikkinwave.events.v1.opportunity_pb2 import OpportunityEvent, OpportunityType
from frikkinwave.events.v1.profile_pb2 import (
    MemberLeftReason,
    MembershipRequestKind,
    MembershipRequestStatus,
    ProfileEvent,
)
from frikkinwave.events.v1.social_pb2 import SocialEvent
from frikkinwave_service.consumer import AfterCommit
from frikkinwave_service.database import Connection
from frikkinwave_service.live import Publisher
from google.protobuf.message import Message

from notification_service import people
from notification_service.telling import Alert, channel, tell

# Profile's events are read by a consumer of their own. An event about a profile we have
# not heard of yet is tried again, and meanwhile its consumer reads nothing else. In one
# consumer, it would wait for something that it keeps from being read.
PROFILES: dict[str, type[Message]] = {"profile.events": ProfileEvent}
OTHERS: dict[str, type[Message]] = {
    "auth.events": AuthEvent,
    "social.events": SocialEvent,
    "concert.events": ConcertEvent,
    "opportunity.events": OpportunityEvent,
    "chat.events": ChatEvent,
}
INVITES = {
    MembershipRequestKind.MEMBERSHIP_REQUEST_KIND_INVITE: "band_invite",
    MembershipRequestKind.MEMBERSHIP_REQUEST_KIND_PAST_MEMBER: "past_member_request",
}


class Decider:
    def __init__(self, live: Publisher) -> None:
        self._live = live

    async def handle(self, conn: Connection, events: Sequence[Message]) -> AfterCommit:
        newest: dict[UUID, int] = {}
        for event in events:
            newest |= await _Telling(conn, event).run()

        async def hint() -> None:
            await self._live.publish(
                (channel(user), str(seq).encode()) for user, seq in newest.items()
            )

        return hint


class _Telling:
    """One event."""

    def __init__(self, conn: Connection, event: Any) -> None:
        self._conn = conn
        self._event = event
        self._id = UUID(event.metadata.event_id)
        # Nobody is told about something they did themselves.
        actor = event.metadata.actor_user_id
        self._told: set[UUID] = {UUID(actor)} if actor else set()
        self._alerts: list[tuple[Alert, dict[UUID, UUID]]] = []

    async def run(self) -> dict[UUID, int]:
        """The people told, and their newest number."""
        event = self._event
        if isinstance(event, ProfileEvent):
            await people.learn(self._conn, event)
            await self._profile(event)
        elif isinstance(event, ConcertEvent):
            await self._concert(event)
        elif isinstance(event, OpportunityEvent):
            await self._opportunity(event)
        elif isinstance(event, SocialEvent):
            await self._social(event)
        elif isinstance(event, ChatEvent):
            await self._chat(event)
        elif isinstance(event, AuthEvent) and event.WhichOneof("payload") == "user_erased":
            await people.erase_user(self._conn, UUID(event.user_erased.user_id))
        return await tell(self._conn, self._id, self._alerts)

    def _tell(self, alert: Alert, users: dict[UUID, UUID], *, once: bool = False) -> None:
        """once: leave out whoever this event has already told something else."""
        actor = self._event.metadata.actor_user_id
        skip = self._told if once else ({UUID(actor)} if actor else set())
        chosen = {user: profile for user, profile in users.items() if user not in skip}
        self._alerts.append((alert, chosen))
        self._told |= set(chosen)

    async def _tell_profile(self, alert: Alert, *profiles: str) -> None:
        self._tell(alert, await people.who_runs(self._conn, [UUID(one) for one in profiles]))

    # --- Bands ---

    async def _profile(self, event: ProfileEvent) -> None:
        match event.WhichOneof("payload"):
            case "membership_requested":
                asked = event.membership_requested
                request, band, musician = (
                    UUID(asked.request_id),
                    UUID(asked.band_id),
                    UUID(asked.musician_id),
                )
                if asked.kind == MembershipRequestKind.MEMBERSHIP_REQUEST_KIND_JOIN_REQUEST:
                    alert = Alert("join_request", "membership_request", request, musician)
                    await self._tell_profile(alert, asked.band_id)
                elif asked.kind in INVITES:
                    alert = Alert(INVITES[asked.kind], "membership_request", request, band)
                    self._tell(alert, {UUID(asked.musician_user_id): musician})
            case "membership_request_closed":
                closed = event.membership_request_closed
                if closed.status != MembershipRequestStatus.MEMBERSHIP_REQUEST_STATUS_ACCEPTED:
                    return
                kind = MembershipRequestKind.Name(closed.kind)
                payload = {"kind": kind.removeprefix("MEMBERSHIP_REQUEST_KIND_").lower()}
                request, band, musician = (
                    UUID(closed.request_id),
                    UUID(closed.band_id),
                    UUID(closed.musician_id),
                )
                if closed.kind == MembershipRequestKind.MEMBERSHIP_REQUEST_KIND_JOIN_REQUEST:
                    alert = Alert("request_accepted", "membership_request", request, band, payload)
                    self._tell(alert, {UUID(closed.musician_user_id): musician})
                else:
                    alert = Alert(
                        "request_accepted", "membership_request", request, musician, payload
                    )
                    await self._tell_profile(alert, closed.band_id)
            case "band_admin_changed":
                admin = event.band_admin_changed
                band = UUID(admin.band_id)
                alert = Alert("admin_changed", "band", band, band, {"is_admin": admin.is_admin})
                self._tell(alert, {UUID(admin.musician_user_id): UUID(admin.musician_id)})
            case "member_left":
                left = event.member_left
                if left.reason != MemberLeftReason.MEMBER_LEFT_REASON_REMOVED:
                    return
                user, band = UUID(left.musician_user_id), UUID(left.band_id)
                # A removed admin was just told that they are no longer admin. One
                # alert is enough.
                await self._conn.execute(
                    """DELETE FROM notifications WHERE user_id = %s AND type = 'admin_changed'
                         AND subject_id = %s AND read_at IS NULL""",
                    (user, band),
                )
                alert = Alert("removed_from_band", "band", band, band)
                self._tell(alert, {user: UUID(left.musician_id)})

    # --- Concerts ---

    async def _concert(self, event: ConcertEvent) -> None:
        kind = str(event.WhichOneof("payload"))
        concert: ConcertSnapshot = getattr(event, kind).concert
        venue, bands = UUID(concert.venue_id), list(concert.performer_band_ids)
        if concert.starts_at.ToDatetime(UTC) <= datetime.now(UTC):
            return  # we were down for a while, and it is over
        match kind:
            case "concert_created":
                await self._each_band("concert_added", concert, bands)
            case "concert_updated":
                updated = event.concert_updated
                await self._each_band("concert_added", concert, updated.added_band_ids)
                for removed in updated.removed_performers:
                    if removed.removed_by == PerformerRemovedBy.PERFORMER_REMOVED_BY_VENUE:
                        await self._each_band("concert_removed", concert, [removed.band_id])
                    else:
                        alert = _about(concert, "band_withdrew", UUID(removed.band_id))
                        await self._tell_profile(alert, concert.venue_id)
                before: dict[str, Any] = {}
                if updated.previous_title:
                    before["previous_title"] = updated.previous_title
                if updated.HasField("previous_starts_at"):
                    before["previous_starts_at"] = _time(updated.previous_starts_at)
                if before:
                    await self._everyone(
                        _about(concert, "concert_changed", venue, before), concert, bands
                    )
            case "concert_cancelled":
                await self._everyone(_about(concert, "concert_cancelled", venue), concert, bands)
            case "concert_reminder_due":
                alert = _about(concert, "concert_reminder", venue)
                await self._everyone(alert, concert, [*bands, concert.venue_id])

    async def _each_band(self, kind: str, concert: ConcertSnapshot, bands: Sequence[str]) -> None:
        """One alert per band, because one person may run two of them."""
        for band in bands:
            await self._tell_profile(_about(concert, kind, UUID(concert.venue_id)), band)

    async def _everyone(self, alert: Alert, concert: ConcertSnapshot, profiles: list[str]) -> None:
        users = await people.followers(self._conn, UUID(concert.id))
        # Someone who plays there hears about it as the band, not as a fan.
        users |= await people.who_runs(self._conn, [UUID(one) for one in profiles])
        self._tell(alert, users, once=True)

    # --- Auditions and jams ---

    async def _opportunity(self, event: OpportunityEvent) -> None:
        match event.WhichOneof("payload"):
            case "application_received":
                got = event.application_received
                alert = _application("application_received", got, got.applicant_profile_id)
                await self._tell_profile(alert, got.author_profile_id)
            case "application_selected":
                chosen = event.application_selected
                # For an audition, the band's invite follows and tells them.
                if chosen.type == OpportunityType.OPPORTUNITY_TYPE_JAM:
                    alert = _application("jam_accepted", chosen, chosen.author_profile_id)
                    await self._tell_profile(alert, chosen.applicant_profile_id)
            case "application_rejected":
                refused = event.application_rejected
                # A declined jam stays silent (decision 0025).
                if refused.type == OpportunityType.OPPORTUNITY_TYPE_AUDITION:
                    alert = _application("application_rejected", refused, refused.author_profile_id)
                    await self._tell_profile(alert, refused.applicant_profile_id)
            case "jam_invite_sent":
                sent = event.jam_invite_sent
                alert = Alert(
                    "jam_invite", "jam_invite", UUID(sent.invite_id), UUID(sent.inviter_profile_id)
                )
                await self._tell_profile(alert, sent.invitee_profile_id)
            case "jam_invite_accepted":
                yes = event.jam_invite_accepted
                alert = Alert(
                    "jam_accepted", "jam_invite", UUID(yes.invite_id), UUID(yes.invitee_profile_id)
                )
                await self._tell_profile(alert, yes.inviter_profile_id)

    # --- Comments, and who follows a concert ---

    async def _social(self, event: SocialEvent) -> None:
        match event.WhichOneof("payload"):
            case "comment_added":
                comment = event.comment_added
                if comment.target.type != TargetType.TARGET_TYPE_POST:
                    return
                post = UUID(comment.target.id)
                alert = Alert(
                    "comment",
                    "post",
                    post,
                    UUID(comment.author_profile_id),
                    collapse_key=f"comments:{post}",
                )
                await self._tell_profile(alert, comment.target_owner_profile_id)
            case "follow_added":
                fact = event.follow_added
                if fact.target.type == TargetType.TARGET_TYPE_CONCERT:
                    await self._conn.execute(
                        """INSERT INTO concert_followers (concert_id, profile_id)
                           VALUES (%s, %s) ON CONFLICT DO NOTHING""",
                        (UUID(fact.target.id), UUID(fact.follower_profile_id)),
                    )
            case "follow_removed":
                gone = event.follow_removed
                await self._conn.execute(
                    "DELETE FROM concert_followers WHERE concert_id = %s AND profile_id = %s",
                    (UUID(gone.target.id), UUID(gone.follower_profile_id)),
                )

    # --- Messages ---

    async def _chat(self, event: ChatEvent) -> None:
        match event.WhichOneof("payload"):
            case "message_sent":
                sent = event.message_sent
                conversation = UUID(sent.conversation_id)
                alert = Alert(
                    "message_request" if sent.is_request else "message",
                    "conversation",
                    conversation,
                    UUID(sent.sender_profile_id),
                    collapse_key=_conversation(sent.conversation_id),
                )
                profile = UUID(sent.recipient_profile_id)
                self._tell(alert, {UUID(user): profile for user in sent.recipient_user_ids})
            case "conversation_accepted":
                yes = event.conversation_accepted
                alert = Alert(
                    "message_request_accepted",
                    "conversation",
                    UUID(yes.conversation_id),
                    UUID(yes.accepter_profile_id),
                )
                await self._tell_profile(alert, yes.requester_profile_id)
            case "conversation_read":
                read = event.conversation_read
                await self._conn.execute(
                    """UPDATE notifications SET read_at = now()
                       WHERE user_id = %s AND collapse_key = %s AND read_at IS NULL""",
                    (UUID(read.user_id), _conversation(read.conversation_id)),
                )


def _conversation(conversation: str) -> str:
    return f"conversation:{UUID(conversation)}"


def _time(stamp: Any) -> str:
    return str(stamp.ToDatetime(UTC).isoformat())


def _about(
    concert: ConcertSnapshot, kind: str, actor: UUID, more: dict[str, Any] | None = None
) -> Alert:
    payload = {
        "title": concert.title,
        "starts_at": _time(concert.starts_at),
        "time_zone": concert.time_zone,
    }
    return Alert(kind, "concert", UUID(concert.id), actor, payload | (more or {}))


def _application(kind: str, fact: Any, actor: str) -> Alert:
    payload = {"opportunity_id": fact.opportunity_id}
    return Alert(kind, "application", UUID(fact.application_id), UUID(actor), payload)
