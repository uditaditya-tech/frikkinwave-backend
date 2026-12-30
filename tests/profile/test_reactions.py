"""What happens in Profile when Auth, Social or Opportunity announces something."""

import asyncio
import json
import uuid

import grpc
import pytest
from frikkinwave.common.v1.types_pb2 import ProfileStatus, ProfileType
from frikkinwave.events.v1.auth_pb2 import (
    AuthEvent,
    UserBanned,
    UserDeletionRequested,
    UserErased,
    UserUnbanned,
)
from frikkinwave.events.v1.metadata_pb2 import EventMetadata
from frikkinwave.events.v1.moderation_pb2 import (
    ModerationEvent,
    ProfileHideDecided,
    ProfileHideLifted,
)
from frikkinwave.events.v1.opportunity_pb2 import (
    ApplicationSelected,
    OpportunityEvent,
    OpportunityType,
)
from frikkinwave.profile.v1.profile_service_pb2 import (
    BatchCheckBlocksRequest,
    BatchCheckPermissionsRequest,
    BatchGetProfilesRequest,
    BatchListControllersRequest,
    PermissionCheck,
    ProfilePair,
)
from frikkinwave.profile.v1.profile_service_pb2_grpc import ProfileServiceStub
from frikkinwave_service.consumer import EventConsumer
from frikkinwave_service.errors import Unavailable
from frikkinwave_service.kafka import Publisher, Record
from frikkinwave_service.rpc import REFUSE, call, channel
from profile_service import requests
from profile_service.models import CreateRequest
from profile_service.reactions import react

from tests.profile.conftest import HOME, Person, World
from tests.service.conftest import Kafka, until

pytestmark = pytest.mark.anyio


def banned(person: Person) -> AuthEvent:
    return AuthEvent(user_banned=UserBanned(user_id=str(person.user)))


def unbanned(person: Person) -> AuthEvent:
    return AuthEvent(user_unbanned=UserUnbanned(user_id=str(person.user)))


def erased(person: Person) -> AuthEvent:
    return AuthEvent(user_erased=UserErased(user_id=str(person.user)))


def deleting(person: Person) -> AuthEvent:
    return AuthEvent(user_deletion_requested=UserDeletionRequested(user_id=str(person.user)))


def hide(profile: str) -> ModerationEvent:
    return ModerationEvent(profile_hide_decided=ProfileHideDecided(profile_id=profile))


def unhide(profile: str) -> ModerationEvent:
    return ModerationEvent(profile_hide_lifted=ProfileHideLifted(profile_id=profile))


async def status(world: World, profile: str) -> int:
    return (await world.visitor.ask("GET", f"/v1/profiles/{profile}")).status


async def test_a_ban_hides_profiles_and_ends_memberships(world: World) -> None:
    troll, friend, other = [await world.musician() for _ in range(3)]
    venue = (await troll.create("venue"))["id"]
    shared, alone = await world.band(troll, friend), await world.band(troll)
    elsewhere = await world.band(other)
    asked = (await troll.request(troll.musician, "join_request", elsewhere)).body["id"]

    await world.react(banned(troll))
    assert [await status(world, p) for p in (troll.musician, venue)] == [404, 404]
    assert await world.members(shared) == [(friend.musician, True)]
    assert (await world.visitor.get(f"/v1/profiles/{alone}"))["status"] == "inactive"
    assert (await other.answer(elsewhere, asked)).status == 404
    left = next(e.member_left for e in world.events(shared) if e.HasField("member_left"))
    assert left.reason == 4

    # Their token still works for a few minutes. It must not make anything new.
    assert (await troll.get("/v1/me/profiles"))["items"] == []
    new = {"type": "venue", "handle": "sneaky", "display_name": "x", "city": "x", "country": "IN",
           "share_to_feed": True, "venue": HOME}  # fmt: skip
    assert (await troll.ask("POST", "/v1/profiles", new)).status == 401

    await world.react(unbanned(troll))
    assert [await status(world, p) for p in (troll.musician, venue)] == [200, 200]
    assert (friend.musician, True) in await world.members(shared)  # memberships do not return
    assert (await troll.ask("POST", "/v1/profiles", new)).status == 201


async def test_lifting_a_ban_does_not_undo_a_moderator(world: World) -> None:
    person = await world.musician()
    await world.react(hide(person.musician), banned(person), unbanned(person))
    assert await status(world, person.musician) == 404
    await world.react(unhide(person.musician))
    assert await status(world, person.musician) == 200
    changes = [e.profile_status_changed.status for e in world.events(person.musician)[1:]]
    hidden, active = ProfileStatus.PROFILE_STATUS_HIDDEN, ProfileStatus.PROFILE_STATUS_ACTIVE
    assert changes == [hidden, active]
    # A decision about something that does not exist changes nothing.
    await world.react(hide(str(uuid.uuid4())), unhide(person.musician))
    assert await status(world, person.musician) == 200


async def test_a_hidden_band_that_empties_comes_back_inactive(world: World) -> None:
    founder = await world.musician()
    band = await world.band(founder)
    await world.react(hide(band), banned(founder), unhide(band))
    assert (await world.visitor.get(f"/v1/profiles/{band}"))["status"] == "inactive"


async def test_erasing_leaves_nothing_personal(world: World) -> None:
    person, friend = await world.musician(bio="I am Someone"), await world.musician()
    pad = (await person.create("jampad", display_name="Someone's place"))["id"]
    band = await world.band(friend, person)
    video = {"url": "https://youtu.be/dQw4w9WgXcQ", "title": "Someone live", "share_to_feed": True}
    await person.ask("POST", f"/v1/musicians/{person.musician}/videos", video)
    handle = (await world.visitor.get(f"/v1/profiles/{pad}"))["handle"]

    await world.react(deleting(person))
    assert await status(world, pad) == 404
    await world.react(erased(person))
    tables = ("profiles", "jampads", "musicians", "band_members", "membership_requests",
              "profile_videos", "musician_instruments")  # fmt: skip
    for table in tables:
        left = world.db.rows(f"SELECT t::text FROM {table} t")  # noqa: S608
        assert not any("Someone" in row[0] or "Secret" in row[0] for row in left), table
    assert await world.members(band) == [(friend.musician, True)]
    assert world.events(pad)[-1].profile_status_changed.status == 4
    # The handle is free again.
    assert (await friend.create("venue", handle=handle))["handle"] == handle


async def test_a_ban_while_joining_leaves_no_member(world: World) -> None:
    for _ in range(10):
        admin, player = await world.musician(), await world.musician()
        band = await world.band(admin)
        invite = (await admin.request(band, "invite", player.musician)).body["id"]
        results = await asyncio.gather(
            player.answer(player.musician, invite),
            world.react(banned(player)),
            return_exceptions=True,
        )
        if isinstance(results[1], Exception):  # they joined first, so the ban starts again
            await world.react(banned(player))
        count = "SELECT count(*) FROM band_members WHERE musician_id = %s AND left_at IS NULL"
        assert world.db.value(count, player.musician) == 0
        world.events(band)


def selected(band: str, player: Person, admin: Person, *, jam: bool = False) -> OpportunityEvent:
    kind = (
        OpportunityType.OPPORTUNITY_TYPE_JAM if jam else OpportunityType.OPPORTUNITY_TYPE_AUDITION
    )
    return OpportunityEvent(
        metadata=EventMetadata(event_id=str(uuid.uuid4())),
        application_selected=ApplicationSelected(
            application_id=str(uuid.uuid4()),
            type=kind,
            author_profile_id=band,
            applicant_profile_id=player.musician,
            selected_by_user_id=str(admin.user),
        ),
    )


async def test_winning_an_audition_becomes_an_invite(world: World) -> None:
    admin, player, eager, blocked = [await world.musician() for _ in range(4)]
    band = await world.band(admin)
    event = selected(band, player, admin)
    await world.react(event, event, selected(band, player, admin))  # repeats change nothing
    await world.react(selected(band, blocked, admin, jam=True))
    box = "/v1/membership-requests?box=incoming"
    (invite,) = (await player.get(box, acting=player.musician))["items"]
    assert invite["kind"] == "invite"
    assert (await blocked.get(box, acting=blocked.musician))["items"] == []
    assert (await player.answer(player.musician, invite["id"])).status == 200

    # Somebody who had asked to join is simply accepted.
    await eager.request(eager.musician, "join_request", band)
    await world.react(selected(band, eager, admin))
    assert [m for m, _ in await world.members(band)] == [
        admin.musician,
        player.musician,
        eager.musician,
    ]
    await blocked.ask("PUT", f"/v1/blocks/{band}", acting=blocked.musician)
    await world.react(selected(band, blocked, admin))
    assert (await blocked.get(box, acting=blocked.musician))["items"] == []


async def test_events_arrive_through_kafka_from_three_topics(world: World, kafka: Kafka) -> None:
    admin, player, troll = [await world.musician() for _ in range(3)]
    band = await world.band(admin)
    topics = {kafka.topic(): kind for kind in (AuthEvent, ModerationEvent, OpportunityEvent)}
    auth, moderation, opportunity = topics
    consumer = EventConsumer(
        f"profile-{auth}", topics, react, database=world.database, bootstrap=kafka.bootstrap
    )
    ban, hidden, won = banned(troll), hide(band), selected(band, player, admin)
    for event in (ban, hidden):
        event.metadata.event_id = str(uuid.uuid4())
    stop = asyncio.Event()
    task = asyncio.create_task(consumer.run(stop))
    publisher = Publisher(kafka.bootstrap)
    for topic, message in ((opportunity, won), (auth, ban)):
        await publisher.publish([Record(topic, b"k", message.SerializeToString())])
    await until(lambda: "membership_requested" in world.facts(band))
    await until(lambda: "profile_status_changed" in world.facts(troll.musician))
    await publisher.publish([Record(moderation, b"k", hidden.SerializeToString())])
    await until(lambda: "profile_status_changed" in world.facts(band))
    stop.set()
    await task


async def test_answers_to_other_services(world: World) -> None:
    admin, member, stranger = [await world.musician() for _ in range(3)]
    band = await world.band(admin, member)
    pad = (await admin.create("jampad"))["id"]
    unknown = str(uuid.uuid4())
    await stranger.ask("PUT", f"/v1/blocks/{band}", acting=stranger.musician)
    async with channel(f"127.0.0.1:{world.grpc_port}") as connection:
        stub = ProfileServiceStub(connection)

        async def allowed(*, stale: bool) -> list[tuple[bool, int]]:
            checks = [
                PermissionCheck(user_id=str(who.user), profile_id=what)
                for who, what in (
                    (admin, band), (member, band), (member, member.musician), (stranger, unknown),
                    (admin, pad), (stranger, pad),
                )
            ]  # fmt: skip
            request = BatchCheckPermissionsRequest(checks=checks, allow_stale=stale)
            answer = await call(stub.BatchCheckPermissions, request, deadline=2, on_failure=REFUSE)
            return [(result.allowed, result.profile_type) for result in answer.results]

        kinds = ProfileType
        assert (
            await allowed(stale=False)
            == await allowed(stale=True)
            == [
                (True, kinds.PROFILE_TYPE_BAND),
                (False, kinds.PROFILE_TYPE_BAND),
                (True, kinds.PROFILE_TYPE_MUSICIAN),
                (False, kinds.PROFILE_TYPE_UNSPECIFIED),
                (True, kinds.PROFILE_TYPE_JAMPAD),
                (False, kinds.PROFILE_TYPE_JAMPAD),
            ]
        )

        pairs = [
            ProfilePair(first_profile_id=a, second_profile_id=b)
            for a, b in ((band, stranger.musician), (stranger.musician, band), (band, pad))
        ]
        blocks = await call(
            stub.BatchCheckBlocks, BatchCheckBlocksRequest(pairs=pairs), deadline=2,
            on_failure=REFUSE,
        )  # fmt: skip
        assert [result.blocked for result in blocks.results] == [True, True, False]

        controllers = await call(
            stub.BatchListControllers,
            BatchListControllersRequest(profile_ids=[band, unknown, pad, band]),
            deadline=2,
            on_failure=REFUSE,
        )
        one = [str(admin.user)]
        assert [list(result.user_ids) for result in controllers.results] == [one, [], one, one]

        found = await call(
            stub.BatchGetProfiles, BatchGetProfilesRequest(profile_ids=[pad, unknown, band]),
            deadline=2, on_failure=REFUSE,
        )  # fmt: skip
        by_id = {profile.id: profile for profile in found.profiles}
        assert by_id.keys() == {pad, band}
        assert by_id[pad].location.latitude == 28.57  # rounded: it may be a home
        assert "Secret" not in str(found)

        for wrong in ([], ["x"], [band] * 201):
            with pytest.raises(grpc.aio.AioRpcError) as caught:
                await call(
                    stub.BatchGetProfiles, BatchGetProfilesRequest(profile_ids=wrong),
                    deadline=2, on_failure=REFUSE,
                )  # fmt: skip
            assert caught.value.code() is grpc.StatusCode.INVALID_ARGUMENT

        await world.react(banned(admin))
        assert (await allowed(stale=False))[0] == (False, kinds.PROFILE_TYPE_BAND)
    assert json.dumps(await world.members(band)) == json.dumps([[member.musician, True]])


async def test_a_request_sent_just_before_a_ban_does_not_survive_it(world: World) -> None:
    """The request is saved while the ban is already running."""
    admin, player = await world.musician(), await world.musician()
    band = await world.band(admin)
    body = CreateRequest(kind="join_request", target_profile_id=uuid.UUID(band))
    async with world.database.transaction() as conn:
        await requests.create(conn, player.user, uuid.UUID(player.musician), body)
        ban = asyncio.create_task(world.react(banned(player)))
        await asyncio.wait([ban], timeout=0.5)
        assert not ban.done()  # it waits for the request
    with pytest.raises(Unavailable):  # the consumer then tries again
        await ban
    await world.react(banned(player))
    pending = "SELECT count(*) FROM membership_requests WHERE band_id = %s AND status = 'pending'"
    assert world.db.value(pending, band) == 0
