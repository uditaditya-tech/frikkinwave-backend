"""Who is told about what (decision 0012)."""

import asyncio
import random
from datetime import timedelta

import pytest
from frikkinwave.common.v1.types_pb2 import ProfileStatus, Target, TargetType
from frikkinwave.events.v1.auth_pb2 import AuthEvent, UserErased
from frikkinwave.events.v1.chat_pb2 import (
    ChatEvent,
    ConversationAccepted,
    ConversationRead,
    MessageSent,
)
from frikkinwave.events.v1.concert_pb2 import ConcertEvent, PerformerRemovedBy, RemovedPerformer
from frikkinwave.events.v1.opportunity_pb2 import (
    ApplicationReceived,
    ApplicationRejected,
    ApplicationSelected,
    JamInviteAccepted,
    JamInviteSent,
    OpportunityEvent,
    OpportunityType,
)
from frikkinwave.events.v1.profile_pb2 import (
    MemberJoined,
    MemberLeft,
    MemberLeftReason,
    MembershipRequestClosed,
    MembershipRequested,
    MembershipRequestKind,
    MembershipRequestStatus,
    ProfileBlocked,
    ProfileEvent,
    ProfileStatusChanged,
)
from frikkinwave.events.v1.social_pb2 import CommentAdded, FollowAdded, FollowRemoved, SocialEvent
from frikkinwave_service.consumer import EventConsumer
from frikkinwave_service.kafka import Publisher, Record
from notification_service.__main__ import ATTEMPTS
from notification_service.deciding import OTHERS, PROFILES
from notification_service.people import NotYetKnown
from notification_service.telling import CLEAN

from tests.notification.conftest import Concert, World, admin_changed, created, new_id, stamped
from tests.service.conftest import Kafka, until

pytestmark = pytest.mark.anyio
INVITE = MembershipRequestKind.MEMBERSHIP_REQUEST_KIND_INVITE
JOIN = MembershipRequestKind.MEMBERSHIP_REQUEST_KIND_JOIN_REQUEST
PAST = MembershipRequestKind.MEMBERSHIP_REQUEST_KIND_PAST_MEMBER
AUDITION, JAM = OpportunityType.OPPORTUNITY_TYPE_AUDITION, OpportunityType.OPPORTUNITY_TYPE_JAM


def asked(
    world: World, kind: "MembershipRequestKind.ValueType", band: str, musician: str, by: str = ""
) -> ProfileEvent:
    fact = MembershipRequested(
        request_id=new_id(),
        kind=kind,
        band_id=band,
        musician_id=musician,
        musician_user_id=world.users[musician],
    )
    return stamped(ProfileEvent(membership_requested=fact), by=by)


def closed(
    world: World,
    kind: "MembershipRequestKind.ValueType",
    status: str,
    band: str,
    musician: str,
    by: str,
) -> ProfileEvent:
    fact = MembershipRequestClosed(
        request_id=new_id(),
        kind=kind,
        band_id=band,
        musician_id=musician,
        musician_user_id=world.users[musician],
        status=MembershipRequestStatus.Value(f"MEMBERSHIP_REQUEST_STATUS_{status}"),
    )
    return stamped(ProfileEvent(membership_request_closed=fact), by=by)


async def follow(world: World, concert: Concert, *fans: str) -> None:
    target = Target(type=TargetType.TARGET_TYPE_CONCERT, id=concert.id)
    for fan in fans:
        fact = FollowAdded(follower_profile_id=fan, target=target)
        await world.hear(stamped(SocialEvent(follow_added=fact), by=world.users[fan]))


# --- Bands ---


async def test_requests_to_join(world: World) -> None:
    first, second, musician = [await world.profile() for _ in range(3)]
    band = await world.band(first, second)
    await world.hear(asked(world, INVITE, band, musician, by=world.users[first]))
    (alert,) = await world.alerts(musician)
    assert (alert["type"], alert["profile_id"]) == ("band_invite", musician)
    assert alert["actor"] == {"profile_id": band, "display_name": "The Rudes"}
    assert await world.types(second) == [], "an admin's own invite is no news to the band"

    await world.hear(asked(world, JOIN, band, musician, by=world.users[musician]))
    for admin in (first, second):
        (alert,) = await world.alerts(admin)
        assert (alert["type"], alert["profile_id"]) == ("join_request", band)
        assert alert["actor"]["profile_id"] == musician
    await world.hear(asked(world, PAST, band, musician, by=world.users[first]))
    assert await world.types(musician) == ["past_member_request", "band_invite"]


async def test_only_an_accepted_request_is_answered(world: World) -> None:
    admin, musician = await world.profile(), await world.profile()
    band = await world.band(admin)
    for status in ("REJECTED", "WITHDRAWN", "EXPIRED", "CANCELLED"):
        await world.hear(closed(world, JOIN, status, band, musician, world.users[admin]))
        await world.hear(closed(world, INVITE, status, band, musician, world.users[musician]))
    assert await world.types(admin) == await world.types(musician) == []
    await world.hear(closed(world, JOIN, "ACCEPTED", band, musician, world.users[admin]))
    assert await world.types(musician) == ["request_accepted"]
    assert await world.types(admin) == [], "they accepted it themselves"
    await world.hear(closed(world, INVITE, "ACCEPTED", band, musician, world.users[musician]))
    (alert,) = await world.alerts(admin)
    assert (alert["type"], alert["payload"]) == ("request_accepted", {"kind": "invite"})


async def test_admin_rights_and_removal(world: World) -> None:
    boss, member = await world.profile(), await world.profile()
    band = await world.band(boss)
    user, by = world.users[member], world.users[boss]
    await world.hear(admin_changed(band, member, user, is_admin=True, by=by))
    (alert,) = await world.alerts(member)
    assert (alert["type"], alert["payload"]) == ("admin_changed", {"is_admin": True})
    # Profile announces both, one after the other.
    left = MemberLeft(
        band_id=band,
        musician_id=member,
        musician_user_id=user,
        reason=MemberLeftReason.MEMBER_LEFT_REASON_REMOVED,
    )
    await world.hear(
        admin_changed(band, member, user, is_admin=False, by=by),
        stamped(ProfileEvent(member_left=left), by=by),
    )
    assert await world.types(member) == ["removed_from_band"]
    # From now on they hear nothing about the band.
    await world.hear(asked(world, JOIN, band, await world.profile()))
    assert await world.types(member) == ["removed_from_band"]
    assert await world.types(boss) == ["join_request"]


async def test_leaving_yourself_is_no_news(world: World) -> None:
    member = await world.profile()
    band = await world.band(member)
    user = world.users[member]
    left = MemberLeft(
        band_id=band,
        musician_id=member,
        musician_user_id=user,
        reason=MemberLeftReason.MEMBER_LEFT_REASON_LEFT,
    )
    await world.hear(
        admin_changed(band, member, user, is_admin=False, by=user),
        stamped(ProfileEvent(member_left=left), by=user),
    )
    assert await world.types(member) == []


async def test_what_is_never_told(world: World) -> None:
    me, other = await world.profile(), await world.profile()
    band = await world.band(me)
    joined = MemberJoined(band_id=band, musician_id=other, musician_user_id=world.users[other])
    follow_me = FollowAdded(
        follower_profile_id=other, target=Target(type=TargetType.TARGET_TYPE_PROFILE, id=me)
    )
    on_concert = CommentAdded(
        comment_id=new_id(),
        target=Target(type=TargetType.TARGET_TYPE_CONCERT, id=new_id()),
        author_profile_id=other,
        target_owner_profile_id=me,
    )
    no = {"application_id": new_id(), "opportunity_id": new_id(), "author_profile_id": other}
    await world.hear(
        stamped(ProfileEvent(member_joined=joined)),
        stamped(
            ProfileEvent(
                profile_blocked=ProfileBlocked(blocker_profile_id=other, blocked_profile_id=me)
            )
        ),
        stamped(SocialEvent(follow_added=follow_me)),
        stamped(SocialEvent(comment_added=on_concert)),
        stamped(
            OpportunityEvent(
                application_rejected=ApplicationRejected(applicant_profile_id=me, type=JAM, **no)
            )
        ),
        stamped(
            OpportunityEvent(
                application_selected=ApplicationSelected(
                    applicant_profile_id=me, type=AUDITION, **no
                )
            )
        ),
    )
    assert await world.types(me) == []


# --- Concerts ---


async def test_a_concert_from_start_to_end(world: World) -> None:
    owner, player, fan = [await world.profile() for _ in range(3)]
    band, late = await world.band(player), await world.band(await world.profile())
    by = world.users[owner]
    concert = Concert(owner, band)
    await world.hear(concert.created(by=by))
    (alert,) = await world.alerts(player)
    assert (alert["type"], alert["profile_id"]) == ("concert_added", band)
    assert alert["payload"]["title"] == "Rude night"
    assert alert["payload"]["time_zone"] == "Asia/Kolkata"

    await follow(world, concert, fan, player)
    await world.hear(concert.updated(by=by))  # a description, say
    assert await world.types(fan) == []
    concert.title = "Ruder night"
    concert.bands.append(late)
    await world.hear(concert.updated(by=by, previous_title="Rude night", added_band_ids=[late]))
    (alert,) = await world.alerts(fan)
    assert alert["type"] == "concert_changed"
    assert alert["payload"]["previous_title"] == "Rude night"
    # The player follows it too, but hears it once, as the band.
    assert (await world.alerts(player))[0]["profile_id"] == band
    assert await world.types(player) == ["concert_changed", "concert_added"]
    new = world.db.value("SELECT user_id FROM profile_controllers WHERE profile_id = %s", late)
    types = [alert["type"] for alert in (await world.ask(str(new))).body["items"]]
    assert types == ["concert_added"], "new to the concert, so its old title says nothing"

    await world.hear(concert.reminder())
    for profile in (fan, player, owner):
        assert (await world.types(profile))[0] == "concert_reminder"
    await world.hear(concert.cancelled(by=by))
    assert (await world.types(fan))[0] == (await world.types(player))[0] == "concert_cancelled"
    assert (await world.types(owner))[0] == "concert_reminder", "they cancelled it"


async def test_moved_and_no_longer_followed(world: World) -> None:
    owner, fan, former = [await world.profile() for _ in range(3)]
    concert = Concert(owner)
    await follow(world, concert, fan, former)
    target = Target(type=TargetType.TARGET_TYPE_CONCERT, id=concert.id)
    fact = FollowRemoved(follower_profile_id=former, target=target)
    await world.hear(stamped(SocialEvent(follow_removed=fact)))
    moved = concert.updated()
    moved.concert_updated.previous_starts_at.FromDatetime(concert.starts_at - timedelta(days=1))
    await world.hear(moved)
    (alert,) = await world.alerts(fan)
    assert "previous_starts_at" in alert["payload"]
    assert await world.types(former) == []


async def test_leaving_the_line_up(world: World) -> None:
    owner, player = await world.profile(), await world.profile()
    band = await world.band(player)
    concert = Concert(owner)

    def removed(by: "PerformerRemovedBy.ValueType", user: str) -> ConcertEvent:
        return concert.updated(
            by=user, removed_performers=[RemovedPerformer(band_id=band, removed_by=by)]
        )

    await world.hear(
        removed(PerformerRemovedBy.PERFORMER_REMOVED_BY_VENUE, world.users[owner]),
    )
    assert await world.types(player) == ["concert_removed"]
    assert await world.types(owner) == []
    await world.hear(removed(PerformerRemovedBy.PERFORMER_REMOVED_BY_BAND, world.users[player]))
    await world.hear(removed(PerformerRemovedBy.PERFORMER_REMOVED_BY_SYSTEM, ""))
    assert await world.types(owner) == ["band_withdrew", "band_withdrew"]


async def test_one_person_with_two_bands_hears_about_both(world: World) -> None:
    player = await world.profile()
    bands = [await world.band(player) for _ in range(2)]
    await world.hear(Concert(await world.profile(), *bands).created())
    assert {alert["profile_id"] for alert in await world.alerts(player)} == set(bands)


async def test_a_reminder_that_comes_too_late_is_dropped(world: World) -> None:
    owner = await world.profile()
    await world.hear(Concert(owner, in_days=-1).reminder())
    assert await world.types(owner) == []


# --- Auditions, jams, comments and messages ---


async def test_auditions_and_jams(world: World) -> None:
    me, other = await world.profile(), await world.profile()
    ids = {"application_id": new_id(), "opportunity_id": new_id()}
    sides = {"author_profile_id": other, "applicant_profile_id": me}
    invite = {"inviter_profile_id": other, "invitee_profile_id": me}
    await world.hear(
        stamped(
            OpportunityEvent(
                application_received=ApplicationReceived(
                    author_profile_id=me, applicant_profile_id=other, type=JAM, **ids
                )
            )
        ),
        stamped(
            OpportunityEvent(
                application_rejected=ApplicationRejected(type=AUDITION, **ids, **sides)
            )
        ),
        stamped(
            OpportunityEvent(application_selected=ApplicationSelected(type=JAM, **ids, **sides))
        ),
        stamped(OpportunityEvent(jam_invite_sent=JamInviteSent(invite_id=new_id(), **invite))),
    )
    alerts = await world.alerts(me)
    assert [alert["type"] for alert in alerts] == [
        *("jam_invite", "jam_accepted", "application_rejected", "application_received")
    ]
    assert {alert["actor"]["profile_id"] for alert in alerts} == {other}
    assert alerts[1]["payload"] == {"opportunity_id": ids["opportunity_id"]}
    yes = JamInviteAccepted(invite_id=new_id(), **invite)
    await world.hear(stamped(OpportunityEvent(jam_invite_accepted=yes), by=world.users[me]))
    assert await world.types(other) == ["jam_accepted"]


async def test_many_comments_are_one_alert_until_it_is_read(world: World) -> None:
    author, fan = await world.profile(), await world.profile()
    post = Target(type=TargetType.TARGET_TYPE_POST, id=new_id())

    async def comment(by: str) -> None:
        fact = CommentAdded(
            comment_id=new_id(),
            target=post,
            author_profile_id=by,
            body="Private",
            target_owner_profile_id=author,
        )
        await world.hear(stamped(SocialEvent(comment_added=fact), by=world.users[by]))

    await comment(author)
    assert await world.types(author) == []
    await comment(fan)
    await comment(fan)
    (alert,) = await world.alerts(author)
    assert "Private" not in str(alert)
    await world.ask(world.users[author], "POST", "/read", {"up_to_seq": alert["seq"]})
    await comment(fan)
    assert await world.types(author) == ["comment", "comment"]


async def test_messages(world: World) -> None:
    sender, first, second = [await world.profile() for _ in range(3)]
    band = await world.band(first, second)
    conversation = new_id()

    async def send(seq: int, *, request: bool = False) -> None:
        fact = MessageSent(
            conversation_id=conversation,
            seq=seq,
            sender_profile_id=sender,
            recipient_profile_id=band,
            recipient_user_ids=[world.users[first], world.users[second]],
            is_request=request,
        )
        await world.hear(stamped(ChatEvent(message_sent=fact), by=world.users[sender]))

    await send(1, request=True)
    await send(2)
    (alert,) = await world.alerts(first)
    assert (alert["type"], alert["profile_id"]) == ("message_request", band)
    # Reading the chat clears it, for this admin only.
    read = ConversationRead(conversation_id=conversation, user_id=world.users[first])
    await world.hear(stamped(ChatEvent(conversation_read=read), by=world.users[first]))
    await send(3)
    assert await world.types(first) == ["message", "message_request"]
    assert await world.types(second) == ["message_request"]
    yes = ConversationAccepted(
        conversation_id=conversation, requester_profile_id=sender, accepter_profile_id=band
    )
    await world.hear(stamped(ChatEvent(conversation_accepted=yes), by=world.users[first]))
    assert await world.types(sender) == ["message_request_accepted"]


# --- Repeats, races and gone people ---


async def test_many_workers_tell_everyone_once(world: World) -> None:
    """Three workers handle the same big concerts in different orders, twice each."""
    owner = await world.profile()
    fans = [new_id() for _ in range(2500)]
    concerts = [Concert(owner) for _ in range(4)]
    for fan in fans:
        world.users[fan] = new_id()
    world.db.run(
        """INSERT INTO profile_controllers (profile_id, user_id)
           SELECT * FROM unnest(%s::uuid[], %s::uuid[])""",
        fans,
        [world.users[fan] for fan in fans],
    )
    for concert in concerts:
        world.db.run(
            "INSERT INTO concert_followers SELECT %s, unnest(%s::uuid[])", concert.id, fans
        )
    events = [concert.cancelled() for concert in concerts]

    async def work() -> None:
        for event in random.sample(events, len(events)) * 2:
            await world.hear(event, hint=False)

    async with asyncio.timeout(60):
        await asyncio.gather(work(), work(), work())
    rows = world.db.rows(
        """SELECT count(*), count(DISTINCT user_id), min(seq), max(seq) FROM notifications
           WHERE user_id = ANY(%s::uuid[])""",
        [world.users[fan] for fan in fans],
    )
    assert rows == [(4 * 2500, 2500, 1, 4)]


async def test_events_with_several_alerts_never_block_each_other(world: World) -> None:
    """Each concert is played by the same bands, listed in another order."""
    owner = await world.profile()
    players = [await world.profile() for _ in range(6)]
    bands = [await world.band(player) for player in players]
    events = [Concert(owner, *random.sample(bands, len(bands))).created() for _ in range(40)]
    async with asyncio.timeout(30):
        await asyncio.gather(*(world.hear(event, hint=False) for event in events))
    for player in players:
        found = world.db.rows(
            "SELECT count(*), max(seq) - min(seq) FROM notifications WHERE user_id = %s",
            world.users[player],
        )
        assert found == [(40, 39)]


async def test_an_event_that_is_early_waits_for_the_profile(world: World, kafka: Kafka) -> None:
    """The profile and the application come through different topics."""
    topics = {name: kafka.create(f"{name}.{new_id()}") for name in [*PROFILES, *OTHERS]}
    me, user = new_id(), new_id()
    early = ApplicationReceived(
        application_id=new_id(),
        opportunity_id=new_id(),
        type=JAM,
        author_profile_id=me,
        applicant_profile_id=new_id(),
    )
    early_event = stamped(OpportunityEvent(application_received=early))
    with pytest.raises(NotYetKnown):
        await world.hear(early_event)

    publisher = Publisher(kafka.bootstrap)
    stop = asyncio.Event()
    running = [
        asyncio.create_task(
            EventConsumer(
                f"n{new_id()}",
                {topics[name]: kind for name, kind in part.items()},
                world.decider.handle,
                database=world.database,
                bootstrap=kafka.bootstrap,
                attempts=ATTEMPTS,
            ).run(stop)
        )
        for part in (PROFILES, OTHERS)
    ]
    await publisher.publish(
        [Record(topics["opportunity.events"], me.encode(), early_event.SerializeToString())]
    )
    await asyncio.sleep(1.5)
    profile = created(me, "Late", user)
    await publisher.publish(
        [Record(topics["profile.events"], me.encode(), profile.SerializeToString())]
    )
    world.users[me] = user
    await until(
        lambda: world.db.value("SELECT count(*) FROM notifications WHERE user_id = %s", user) == 1
    )
    stop.set()
    await asyncio.gather(*running)


async def test_names_of_hidden_and_deleted_profiles(world: World) -> None:
    me, other = await world.profile(), await world.profile("Secret name")
    invite = JamInviteSent(invite_id=new_id(), inviter_profile_id=other, invitee_profile_id=me)
    await world.hear(stamped(OpportunityEvent(jam_invite_sent=invite)))

    async def become(status: "ProfileStatus.ValueType", version: int) -> object:
        fact = ProfileStatusChanged(profile_id=other, status=status)
        await world.hear(stamped(ProfileEvent(profile_status_changed=fact), version=version))
        return (await world.alerts(me))[0]["actor"]

    assert await become(ProfileStatus.PROFILE_STATUS_HIDDEN, 2) is None
    shown = await become(ProfileStatus.PROFILE_STATUS_ACTIVE, 4)
    assert shown == {"profile_id": other, "display_name": "Secret name"}
    assert await become(ProfileStatus.PROFILE_STATUS_HIDDEN, 3) == shown, "an old event"
    assert await become(ProfileStatus.PROFILE_STATUS_DELETED, 5) is None
    # Known to be gone, so an event about it is not kept waiting.
    back = JamInviteSent(invite_id=new_id(), inviter_profile_id=me, invitee_profile_id=other)
    await world.hear(stamped(OpportunityEvent(jam_invite_sent=back)))
    left = world.db.value("SELECT count(*) FROM known_profiles WHERE display_name = 'Secret name'")
    assert left == 0


async def test_erasing_somebody_leaves_nothing(world: World) -> None:
    me = await world.profile()
    user = world.users[me]
    invite = JamInviteSent(invite_id=new_id(), inviter_profile_id=new_id(), invitee_profile_id=me)
    await world.hear(stamped(OpportunityEvent(jam_invite_sent=invite)))
    await world.hear(stamped(AuthEvent(user_erased=UserErased(user_id=user))))
    for table in ("notifications", "recipients", "profile_controllers"):
        query = f"SELECT count(*) FROM {table} WHERE user_id = %s"  # noqa: S608 - our own names
        assert world.db.conn.execute(query, (user,)).fetchone() == (0,)


async def test_old_alerts_are_deleted(world: World) -> None:
    me = await world.profile()
    for _ in range(2):
        invite = JamInviteSent(
            invite_id=new_id(), inviter_profile_id=new_id(), invitee_profile_id=me
        )
        await world.hear(stamped(OpportunityEvent(jam_invite_sent=invite)))
    world.db.run(
        """UPDATE notifications SET created_at = now() - interval '91 days'
           WHERE user_id = %s AND seq = 1""",
        world.users[me],
    )
    world.db.run(CLEAN)
    assert [alert["seq"] for alert in await world.alerts(me)] == [2]
