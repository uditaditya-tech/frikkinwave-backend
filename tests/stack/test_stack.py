"""Checks the running Compose setup. Start it first with `make up`."""

import asyncio
import io
import json
import random
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest
import redis
import websockets
import yaml
from confluent_kafka import Consumer, Producer
from confluent_kafka.admin import AdminClient
from frikkinwave.events.v1.auth_pb2 import AuthEvent, UserDeletionRequested
from frikkinwave.events.v1.metadata_pb2 import EventMetadata
from frikkinwave.events.v1.profile_pb2 import ProfileEvent
from frikkinwave_service.database import Database
from PIL import Image
from qdrant_client import QdrantClient, models

ROOT = Path(__file__).parent.parent.parent
CORE = ["auth", "profile", "social", "concert", "opportunity", "news"]
ACTIVITY = ["feed", "chat", "notification"]
# (service, direct port, PgBouncer port)
SERVICES = [(s, 15432, 16432) for s in CORE] + [(s, 15433, 16433) for s in ACTIVITY]


def password(name: str) -> str:
    lines = (ROOT / ".env").read_text().splitlines()
    return dict(line.split("=", 1) for line in lines if "=" in line)[name]


def connect(service: str, port: int, database: str) -> psycopg.Connection:
    return psycopg.connect(
        host="127.0.0.1",
        port=port,
        user=service,
        password=password(f"{service.upper()}_DB_PASSWORD"),
        dbname=database,
        connect_timeout=5,
    )


@pytest.mark.parametrize(("service", "direct", "pooled"), SERVICES)
def test_service_can_use_its_own_database(service: str, direct: int, pooled: int) -> None:
    for port in (direct, pooled):
        with connect(service, port, service) as conn:
            conn.execute("CREATE TABLE stack_check (id int)")
            conn.execute("DROP TABLE stack_check")
            row = conn.execute("SELECT current_user, current_database()").fetchone()
            assert row == (service, service)


@pytest.mark.parametrize(("service", "direct", "pooled"), SERVICES)
def test_service_cannot_open_another_database(service: str, direct: int, pooled: int) -> None:
    neighbours = CORE if service in CORE else ACTIVITY
    for database in [*(n for n in neighbours if n != service), "postgres"]:
        for port in (direct, pooled):
            with pytest.raises(psycopg.OperationalError, match="permission denied"):
                connect(service, port, database)


def test_wrong_password_is_refused() -> None:
    with pytest.raises(psycopg.OperationalError):
        psycopg.connect(
            host="127.0.0.1", port=16432, user="auth", password=uuid.uuid4().hex, dbname="auth"
        )


@pytest.mark.parametrize(("port", "policy"), [(16379, "allkeys-lru"), (16380, "noeviction")])
def test_redis_answers_with_the_right_eviction_policy(port: int, policy: str) -> None:
    client = redis.Redis(host="127.0.0.1", port=port, decode_responses=True)
    assert client.ping()
    assert client.config_get("maxmemory-policy") == {"maxmemory-policy": policy}


def test_kafka_has_every_topic() -> None:
    wanted = yaml.safe_load((ROOT / "contracts/kafka/topics.yaml").read_text())["topics"]
    admin = AdminClient({"bootstrap.servers": "127.0.0.1:19092"})
    found = admin.list_topics(timeout=10).topics
    assert {name: len(found[name].partitions) for name in wanted if name in found} == {
        name: topic["partitions"] for name, topic in wanted.items()
    }


def search(user: dict[str, str], acting: str, words: str) -> list[str]:
    address = f"http://127.0.0.1:18009/v1/search?q={urllib.parse.quote(words)}"
    return [item["id"] for item in send(user, address, acting=acting)["items"]]


def wait_until_found(
    user: dict[str, str], acting: str, name: str, profile: str, *, expected: bool = True
) -> float:
    """Returns how many seconds it took. Others with a similar name may be found too."""
    start = time.monotonic()
    while (profile in search(user, acting, name)) != expected:
        assert time.monotonic() - start < 20, f"Search never heard of {profile}"
        time.sleep(1)
    return time.monotonic() - start


def test_a_new_band_is_found_within_seconds_and_after_a_rebuild() -> None:
    user, name = make_fake_user(), f"Zebra{uuid.uuid4().hex[:12]}"
    me = make_profile(user)["id"]
    band = make_profile(user, "band", display_name=name)["id"]
    assert wait_until_found(user, me, name, band) < 10

    qdrant = QdrantClient(url="http://127.0.0.1:16333", timeout=10)
    qdrant.delete("search", models.PointIdsList(points=[band]), wait=True)
    assert band not in search(user, me, name)
    subprocess.run(
        ["docker", "compose", "run", "--rm", "--no-deps", "-T", "profile", "resend"],  # noqa: S607
        cwd=ROOT,
        capture_output=True,
        check=True,
    )
    wait_until_found(user, me, name, band)


def test_two_news_jobs_at_once_publish_a_story_once() -> None:
    """Made-up articles: two publishers report one tour, and a third writes about parking."""
    command = "docker compose run --rm --no-deps -T news run"
    jobs = [
        subprocess.Popen(command.split(), cwd=ROOT, stderr=subprocess.PIPE)  # noqa: S603
        for _ in range(2)
    ]
    for job in jobs:
        _, said = job.communicate(timeout=60)
        assert job.returncode == 0, said.decode()[-500:]
    user = make_fake_user()
    me = make_profile(user)["id"]
    words = urllib.parse.quote(f"Nowhere Band tour {datetime.now(UTC).date()}")
    address = f"http://127.0.0.1:18009/v1/search?kinds=news&q={words}"
    deadline = time.monotonic() + 30
    while not (found := send(user, address, acting=me)["items"]):
        assert time.monotonic() < deadline, "the story never reached Search"
        time.sleep(0.2)
    today = [one for one in found if str(datetime.now(UTC).date()) in one["title"]]
    assert len(today) == 1
    with connect("news", 15432, "news") as conn:
        rows = conn.execute(
            """SELECT count(DISTINCT a.source_id) FROM news_articles a
               JOIN news_stories s ON s.id = a.story_id WHERE s.id = %s""",
            (today[0]["id"],),
        ).fetchall()
    assert rows == [(2,)]


def test_shared_library_works_through_pgbouncer() -> None:
    """Many tasks share few connections, and each query is prepared and reused."""
    secret = password("SOCIAL_DB_PASSWORD")

    async def main() -> None:
        address = f"postgresql://social:{secret}@127.0.0.1:16432/social"
        async with Database(address, connections=5) as database:

            async def work(number: int) -> None:
                for _ in range(20):
                    async with database.transaction() as conn:
                        row = await (await conn.execute("SELECT %s::int + 1", (number,))).fetchone()
                        assert row == (number + 1,)

            await asyncio.gather(*(work(number) for number in range(20)))
            with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
                async with database.replica() as conn:
                    await conn.execute("CREATE TABLE refused (id int)")

    asyncio.run(main())


def make_fake_user(number: int | None = None) -> dict[str, str]:
    command = "docker compose exec -T auth service fake-users --count 1 --output /dev/stdout"
    made = subprocess.run(  # noqa: S603 - fixed words and a number
        [*command.split(), "--first", str(number or random.randrange(10**12))],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    user: dict[str, str] = json.loads(made.stdout.splitlines()[0])
    return user


def send(
    user: dict[str, str],
    url: str,
    body: object = None,
    *,
    method: str | None = None,
    acting: str = "",
) -> dict[str, Any]:
    request = urllib.request.Request(  # noqa: S310
        url,
        data=None if body is None else json.dumps(body).encode(),
        headers={
            "Content-Type": "application/json",
            "Cookie": f"access_token={user['access_token']}",
            "X-CSRF-Token": user["csrf_token"],
            **({"X-Acting-Profile-Id": acting} if acting else {}),
        },
        method=method,
    )
    with urllib.request.urlopen(request, timeout=10) as answer:  # noqa: S310
        found: dict[str, Any] = json.loads(answer.read() or b"{}")
        return found


def make_profile(user: dict[str, str], kind: str = "musician", **more: object) -> dict[str, Any]:
    profile: dict[str, object] = {
        "type": kind,
        "handle": uuid.uuid4().hex[:20],
        "display_name": "Stack test",
        "city": "Noida",
        "country": "IN",
        "share_to_feed": False,
    }
    return send(user, "http://127.0.0.1:18002/v1/profiles", profile | more)


def wait_for_event(topic: str, key: str) -> bytes:
    reader = Consumer(
        {
            "bootstrap.servers": "127.0.0.1:19092",
            "group.id": uuid.uuid4().hex,
            "auto.offset.reset": "earliest",
        }
    )
    try:
        reader.subscribe([topic])
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            message = reader.poll(1)
            if message and message.key() == key.encode():
                return message.value() or b""
        pytest.fail(f"{topic} never carried {key}")
    finally:
        reader.close()


def test_auth_works_from_its_image_to_kafka() -> None:
    """A fake user is made inside the image, signs in, and is announced."""
    user = make_fake_user()
    assert send(user, "http://127.0.0.1:18001/v1/me")["id"] == user["user_id"]
    wait_for_event("auth.events", user["user_id"])


def test_profile_trusts_auth_and_hears_from_it() -> None:
    """Auth's token works at Profile. Deleting the account hides the profile."""
    user = make_fake_user()
    made = make_profile(user)
    event = ProfileEvent.FromString(wait_for_event("profile.events", made["id"]))
    assert event.profile_created.profile.owner_user_id == user["user_id"]

    announced = AuthEvent(
        metadata=EventMetadata(event_id=str(uuid.uuid4())),
        user_deletion_requested=UserDeletionRequested(user_id=user["user_id"]),
    )
    producer = Producer({"bootstrap.servers": "127.0.0.1:19092"})
    producer.produce("auth.events", announced.SerializeToString(), user["user_id"].encode())
    assert producer.flush(10) == 0
    deadline = time.monotonic() + 30
    while send(user, "http://127.0.0.1:18002/v1/me/profiles")["items"]:
        assert time.monotonic() < deadline, "Profile never hid the deleted account"
        time.sleep(0.2)


def test_an_avatar_goes_from_the_browser_to_the_public_address() -> None:
    """Profile, R2, Kafka and media-worker together."""
    user = make_fake_user()
    profiles = "http://127.0.0.1:18002/v1/profiles"
    me = make_profile(user)["id"]
    photo = io.BytesIO()
    Image.new("RGB", (900, 600), "teal").save(photo, "JPEG")
    wanted = {"content_type": "image/jpeg", "size_bytes": len(photo.getvalue())}
    try:
        link = send(user, f"{profiles}/{me}/avatar-uploads", wanted)
    except urllib.error.HTTPError as error:
        if error.code != 503:
            raise
        pytest.skip("R2 is not set up, so uploads were not tested")
    upload = urllib.request.Request(  # noqa: S310
        link["upload_url"], photo.getvalue(), link["headers"], method="PUT"
    )
    with urllib.request.urlopen(upload, timeout=30) as answer:  # noqa: S310
        assert answer.status == 200
    send(user, f"{profiles}/{me}/avatar-uploads/{link['upload_id']}/complete", {})
    deadline = time.monotonic() + 60
    while (address := send(user, f"{profiles}/{me}")["avatar_url"]) is None:
        assert time.monotonic() < deadline, "the avatar was never approved"
        time.sleep(0.5)
    # Cloudflare refuses Python's own name.
    shown = urllib.request.Request(address, headers={"User-Agent": "stack-test"})  # noqa: S310
    with urllib.request.urlopen(shown, timeout=30) as answer:  # noqa: S310
        assert Image.open(io.BytesIO(answer.read())).size == (256, 256)


def test_a_follow_is_counted_and_a_block_ends_it() -> None:
    """Social asks Profile over gRPC, counter-worker counts, and Social hears of the
    block through Kafka.
    """
    fan, star = make_fake_user(), make_fake_user()
    me, them = make_profile(fan)["id"], make_profile(star)["id"]
    social = "http://127.0.0.1:18003/v1"

    def followers() -> int:
        found = send(fan, f"{social}/engagement?target=profile:{them}")
        return int(found["items"][0]["follower_count"])

    def wait_for(count: int) -> None:
        deadline = time.monotonic() + 30
        while followers() != count:
            assert time.monotonic() < deadline, f"the count never became {count}"
            time.sleep(0.2)

    send(fan, f"{social}/follows/profile/{them}", method="PUT", acting=me)
    wait_for(1)
    blocks = f"http://127.0.0.1:18002/v1/blocks/{me}"
    send(star, blocks, method="PUT", acting=them)
    wait_for(0)
    with pytest.raises(urllib.error.HTTPError) as refused:
        send(fan, f"{social}/follows/profile/{them}", method="PUT", acting=me)
    assert refused.value.code == 409


def test_a_moderator_hides_a_reported_profile_and_shows_it_again() -> None:
    """Social decides, Profile hides, and Social hears of it. Then all of it back."""
    author, fan = make_fake_user(), make_fake_user()
    moderator = make_fake_user(10**12)  # listed in .env by scripts/dev_env.py
    name = f"Lynx{uuid.uuid4().hex[:12]}"
    profile, reader = make_profile(author, display_name=name)["id"], make_profile(fan)["id"]
    wait_until_found(fan, reader, name, profile)
    social = "http://127.0.0.1:18003/v1"

    def wait_until_hidden(expected: bool) -> None:
        deadline = time.monotonic() + 30
        while True:
            try:
                send(fan, f"http://127.0.0.1:18002/v1/profiles/{profile}")
                hidden = False
            except urllib.error.HTTPError as error:
                if error.code != 404:
                    raise
                hidden = True
            if hidden == expected:
                return
            assert time.monotonic() < deadline, "Profile never heard of the decision"
            time.sleep(0.2)

    send(
        fan, f"{social}/reports", {"target_type": "profile", "target_id": profile, "reason": "spam"}
    )
    cursor = ""
    while True:
        page = send(moderator, f"{social}/moderation/cases?limit=100{cursor}")
        found = [case["id"] for case in page["items"] if case["target_id"] == profile]
        if found:
            break
        cursor = f"&cursor={page['next_cursor']}"
    decision = {"action": "hide_profile"}
    action = send(moderator, f"{social}/moderation/cases/{found[0]}/decide", decision)
    wait_until_hidden(True)
    wait_until_found(fan, reader, name, profile, expected=False)
    send(moderator, f"{social}/moderation/actions/{action['id']}/undo", {"note": "a test"})
    wait_until_hidden(False)
    wait_until_found(fan, reader, name, profile)


def make_venue(user: dict[str, str]) -> str:
    place = {"address": "1 Test Street", "lat": 28.5, "lng": 77.3}
    return str(make_profile(user, "venue", venue=place)["id"])


def in_hours(hours: int) -> str:
    return (datetime.now(UTC) + timedelta(hours=hours)).isoformat()


def test_a_concert_can_be_followed_and_gets_one_reminder() -> None:
    owner, drummer, fan = make_fake_user(), make_fake_user(), make_fake_user()
    venue = make_venue(owner)
    make_profile(drummer)
    band = make_profile(drummer, "band")["id"]
    reader = make_profile(fan)["id"]
    concerts = "http://127.0.0.1:18004/v1/concerts"
    body = {
        "client_request_id": str(uuid.uuid4()),
        "title": "Stack test",
        "starts_at": in_hours(48),
        "time_zone": "Asia/Kolkata",
        "performer_band_ids": [band],
        "share_to_feed": False,
    }
    concert = send(owner, concerts, body, acting=venue)["id"]

    # Social hears of the concert through Kafka.
    follow = f"http://127.0.0.1:18003/v1/follows/concert/{concert}"
    deadline = time.monotonic() + 30
    while True:
        try:
            send(fan, follow, method="PUT", acting=reader)
            break
        except urllib.error.HTTPError as error:
            if error.code != 404 or time.monotonic() > deadline:
                raise
            time.sleep(0.2)

    with connect("concert", 16432, "concert") as conn:
        conn.execute(
            "UPDATE concerts SET starts_at = now() + interval '20 hours' WHERE id = %s", (concert,)
        )
    remind = "docker compose exec -T concert service remind"
    for _ in range(2):
        subprocess.run(remind.split(), cwd=ROOT, capture_output=True, check=True)  # noqa: S603
    with connect("concert", 16432, "concert") as conn:
        row = conn.execute(
            "SELECT version, reminded_for = starts_at FROM concerts WHERE id = %s", (concert,)
        ).fetchone()
    assert row == (2, True)

    send(drummer, f"{concerts}/{concert}/withdraw", method="POST", acting=band)
    assert send(fan, f"{concerts}/{concert}")["performer_band_ids"] == []


def test_an_audition_ends_in_band_membership() -> None:
    """Opportunity, R2, media-worker, Kafka and Profile together."""
    leader, drummer, stranger = make_fake_user(), make_fake_user(), make_fake_user()
    make_profile(leader)
    band = make_profile(leader, "band")["id"]
    me, other = (make_profile(user)["id"] for user in (drummer, stranger))
    v1 = "http://127.0.0.1:18005/v1"
    body = {
        "client_request_id": str(uuid.uuid4()),
        "type": "audition",
        "title": "Looking for a drummer",
        "closes_at": in_hours(48),
        "share_to_feed": False,
    }
    post = send(leader, f"{v1}/opportunities", body, acting=band)["id"]

    page = io.BytesIO()
    Image.new("RGB", (300, 400), "white").save(page, "PDF")
    pdf = page.getvalue()
    wanted = {"file_name": "My songs.pdf", "size_bytes": len(pdf)}
    try:
        link = send(drummer, f"{v1}/pdf-uploads", wanted, acting=me)
    except urllib.error.HTTPError as error:
        if error.code != 503:
            raise
        pytest.skip("R2 is not set up, so applying with a PDF was not tested")
    upload = urllib.request.Request(  # noqa: S310
        link["upload_url"], pdf, link["headers"], method="PUT"
    )
    with urllib.request.urlopen(upload, timeout=30) as answer:  # noqa: S310
        assert answer.status == 200
    mine = f"{v1}/pdf-uploads/{link['upload_id']}"
    send(drummer, f"{mine}/complete", method="POST", acting=me)
    deadline = time.monotonic() + 60
    while send(drummer, mine, acting=me)["status"] != "approved":
        assert time.monotonic() < deadline, "the PDF was never approved"
        time.sleep(0.5)

    attachments = [{"kind": "pdf", "upload_id": link["upload_id"]}]
    sent = send(
        drummer,
        f"{v1}/opportunities/{post}/applications",
        {"message": "I play drums", "attachments": attachments},
        acting=me,
    )
    download = f"{v1}/attachments/{sent['attachments'][0]['id']}/download"
    with pytest.raises(urllib.error.HTTPError, match="404"):
        send(stranger, download, acting=other)
    saved = urllib.request.Request(  # noqa: S310
        send(leader, download, acting=band)["url"], headers={"User-Agent": "stack-test"}
    )
    with urllib.request.urlopen(saved, timeout=30) as answer:  # noqa: S310
        assert answer.read() == pdf
        assert answer.headers["Content-Disposition"].startswith("attachment")

    send(leader, f"{v1}/applications/{sent['id']}/select", method="POST", acting=band)
    requests = "http://127.0.0.1:18002/v1/membership-requests"
    deadline = time.monotonic() + 30
    while not (items := send(drummer, f"{requests}?box=incoming", acting=me)["items"]):
        assert time.monotonic() < deadline, "Profile never made the invite"
        time.sleep(0.2)
    (invite,) = items
    send(drummer, f"{requests}/{invite['id']}/accept", {"share_to_feed": True}, acting=me)
    members = send(drummer, f"http://127.0.0.1:18002/v1/bands/{band}/members")["items"]
    assert me in str(members)
    joined = open_feed(drummer, me, "member_joined", band)
    assert joined["member_joined"]["musician"]["id"] == me

    # Nothing about the file or the message reached the logs.
    read_logs = "docker compose logs --since 5m opportunity media-worker profile"
    logs = subprocess.run(  # noqa: S603
        read_logs.split(),
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    for private in ("My songs", "I play drums", "X-Amz-Signature", f"pdfs/{link['upload_id']}"):
        assert private not in logs


def open_feed(user: dict[str, str], profile: str, wanted: str, actor: str) -> dict[str, Any]:
    """Opens the feed until this item is in it, because of a follow or as one's own."""
    deadline = time.monotonic() + 30
    while True:
        page = send(user, "http://127.0.0.1:18006/v1/feed", acting=profile)
        for item in page["items"]:
            if (item["type"], item["reason"]) != (wanted, "following"):
                continue
            if item["actor"]["id"] == actor:
                assert page["partial"] is False
                found: dict[str, Any] = item
                return found
        assert time.monotonic() < deadline, f"{wanted} never reached the feed"
        time.sleep(0.2)


def test_a_shared_audition_reaches_a_follower() -> None:
    """Opportunity, Social, Profile, Kafka, Redis and both parts of Feed together."""
    leader, fan = make_fake_user(), make_fake_user()
    make_profile(leader)
    band, me = make_profile(leader, "band")["id"], make_profile(fan)["id"]
    send(fan, f"http://127.0.0.1:18003/v1/follows/profile/{band}", method="PUT", acting=me)
    body = {
        "client_request_id": str(uuid.uuid4()),
        "type": "audition",
        "title": "Looking for a drummer",
        "closes_at": in_hours(48),
        "share_to_feed": True,
    }
    post = send(leader, "http://127.0.0.1:18005/v1/opportunities", body, acting=band)["id"]
    item = open_feed(fan, me, "audition", band)
    assert item["audition"]["opportunity_id"] == post


def hint(user: dict[str, str], after: Callable[[], object]) -> int:
    """Opens the live stream, does something, and waits for the number of the new alert."""
    request = urllib.request.Request(
        "http://127.0.0.1:18007/v1/live",
        headers={"Cookie": f"access_token={user['access_token']}"},
    )
    with urllib.request.urlopen(request, timeout=30) as stream:  # noqa: S310
        assert stream.readline() == b": connected\n"
        after()
        for line in stream:
            if line.startswith(b"data: "):
                return int(json.loads(line[6:])["seq"])
    pytest.fail("The stream ended without a hint")


async def talk_over_sockets(leader: dict[str, str], drummer: dict[str, str], ids: list[str]) -> int:
    """The leader answers, the drummer reads it. Returns the number of the last message."""
    band, me, conversation = ids

    def open_socket(user: dict[str, str]) -> websockets.connect:
        return websockets.connect(
            "ws://127.0.0.1:18008/v1/chat/socket",
            origin=websockets.Origin("http://localhost:3000"),
            additional_headers={"Cookie": f"access_token={user['access_token']}"},
        )

    async with asyncio.timeout(20), open_socket(leader) as theirs, open_socket(drummer) as mine:
        frame = {
            "type": "send",
            "acting_profile_id": band,
            "conversation_id": conversation,
            "client_message_id": str(uuid.uuid4()),
            "body": "Friday at eight?",
        }
        await theirs.send(json.dumps(frame))
        assert json.loads(await theirs.recv())["type"] == "ack"
        got = json.loads(await mine.recv())
        assert (got["type"], got["profile_id"]) == ("message", me)
        assert got["message"]["body"] == "Friday at eight?"
        return int(got["message"]["seq"])


def test_a_band_invites_a_musician_and_they_chat() -> None:
    """Profile, Chat, Kafka, notify-worker, Redis and live together."""
    leader, drummer = make_fake_user(), make_fake_user()
    make_profile(leader)
    band = make_profile(leader, "band", display_name="The Rudes")["id"]
    me = make_profile(drummer)["id"]
    body = {"kind": "invite", "target_profile_id": me}
    seq = hint(
        drummer,
        lambda: send(leader, "http://127.0.0.1:18002/v1/membership-requests", body, acting=band),
    )
    alerts = "http://127.0.0.1:18007/v1/notifications"
    found = send(drummer, f"{alerts}?min_seq={seq}")
    assert found["unread_count"] == 1
    (alert,) = found["items"]
    assert (alert["type"], alert["profile_id"]) == ("band_invite", me)
    assert alert["actor"] == {"profile_id": band, "display_name": "The Rudes"}

    message = {"to_profile_id": band, "client_message_id": str(uuid.uuid4()), "body": "Thanks!"}
    talk = "http://127.0.0.1:18008/v1"
    sent: dict[str, Any] = {}
    seq = hint(leader, lambda: sent.update(send(drummer, f"{talk}/messages", message, acting=me)))
    (alert,) = send(leader, f"{alerts}?min_seq={seq}")["items"]
    conversation = sent["conversation_id"]
    assert (alert["type"], alert["subject_id"]) == ("message_request", conversation)

    last = asyncio.run(talk_over_sockets(leader, drummer, [band, me, conversation]))
    assert last == 2
    # Answering was reading, so the leader's alert goes. The drummer gets one and reads it.
    read = f"{talk}/conversations/{conversation}/read"
    deadline = time.monotonic() + 30
    while send(leader, alerts)["unread_count"] or send(drummer, alerts)["unread_count"] != 2:
        assert time.monotonic() < deadline, "the alerts never followed the chat"
        time.sleep(0.2)
    send(drummer, read, {"seq": last}, method="PUT", acting=me)
    while send(drummer, alerts)["unread_count"] != 1:
        assert time.monotonic() < deadline, "reading never cleared the alert"
        time.sleep(0.2)


WEBSITE = "http://localhost:3000"


def through_the_gateway(path: str, method: str = "GET", **headers: str) -> Any:
    request = urllib.request.Request(
        f"http://localhost:18000{path}", headers=headers, method=method
    )
    # Live alerts say something every 20 seconds.
    return urllib.request.urlopen(request, timeout=30)  # noqa: S310


def test_only_our_website_may_call_the_gateway() -> None:
    """The browser asks first, before it sends a write from another address."""
    asking = {
        "Access-Control-Request-Method": "PATCH",
        "Access-Control-Request-Headers": "content-type,x-acting-profile-id,x-csrf-token",
    }
    with through_the_gateway("/v1/profiles/x", "OPTIONS", Origin=WEBSITE, **asking) as answer:
        assert answer.headers["Access-Control-Allow-Origin"] == WEBSITE
        assert answer.headers["Access-Control-Allow-Credentials"] == "true"
        assert "PATCH" in answer.headers["Access-Control-Allow-Methods"]
        allowed = answer.headers["Access-Control-Allow-Headers"].lower()
        assert all(name in allowed for name in asking["Access-Control-Request-Headers"].split(","))
    with through_the_gateway("/v1/genres", Origin=WEBSITE) as answer:
        assert answer.headers["Access-Control-Allow-Origin"] == WEBSITE
    with through_the_gateway("/v1/genres", Origin="http://localhost:3001") as answer:
        assert answer.headers["Access-Control-Allow-Origin"] is None
    with pytest.raises(urllib.error.HTTPError, match="404"):
        through_the_gateway("/.well-known/jwks.json")


def test_live_alerts_and_chat_stay_open_through_the_gateway() -> None:
    user = make_fake_user()
    make_profile(user)
    cookie = f"access_token={user['access_token']}"

    def listen() -> None:
        with through_the_gateway("/v1/live", Cookie=cookie) as stream:
            assert stream.headers["Content-Type"].startswith("text/event-stream")
            started = time.monotonic()
            while time.monotonic() - started < 17:  # Envoy ends other answers after 15
                assert stream.readline(), "the stream ended"

    async def chat() -> None:
        async with websockets.connect(
            "ws://localhost:18000/v1/chat/socket",
            origin=websockets.Origin(WEBSITE),
            additional_headers={"Cookie": cookie},
        ) as socket:
            await asyncio.sleep(17)
            await asyncio.wait_for(await socket.ping(), 5)

    async def both() -> None:
        await asyncio.gather(asyncio.to_thread(listen), chat())

    asyncio.run(both())


def test_the_demo_adds_everything_once_and_welcomes_you() -> None:
    me = make_fake_user()
    mine = make_profile(me)

    def demo() -> str:
        done = subprocess.run(  # noqa: S603 - fixed words and a handle made here
            ["uv", "run", "python", "-m", "scripts.demo", "--me", mine["handle"]],  # noqa: S607
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
        return done.stdout

    assert "has invited you" in demo()
    assert "Added 0 new things" in demo()

    requests = "http://localhost:18000/v1/membership-requests"
    (invite,) = send(me, f"{requests}?box=incoming", acting=mine["id"])["items"]
    accept = f"{requests}/{invite['id']}/accept"
    send(me, accept, {"share_to_feed": False}, acting=mine["id"])
    assert "You are an admin" in demo()
    profiles = send(me, "http://localhost:18000/v1/me/profiles")["items"]
    (band,) = [one for one in profiles if one["type"] == "band"]
    assert band["display_name"] == "Monsoon Riot"
    # Leaves again, so that the demo looks as before.
    members = f"http://localhost:18000/v1/bands/{band['id']}/members/{mine['id']}"
    send(me, members, method="DELETE", acting=mine["id"])
