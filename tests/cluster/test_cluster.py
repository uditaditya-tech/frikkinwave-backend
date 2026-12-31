"""Checks the throwaway Kubernetes cluster. Start it first with `make cluster`.

Everything goes through the gateway, as a browser would.
"""

import asyncio
import io
import json
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections import Counter
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import websockets
from PIL import Image

KUBECTL = ["kubectl", "--context", "kind-frikkinwave-check"]
PRODUCTION = [*KUBECTL, "-n", "production"]
API = "http://127.0.0.1:18100"
WEBSITE = "http://localhost:3000"
User = dict[str, str]


def run(*command: str) -> str:
    done = subprocess.run(command, capture_output=True, text=True, check=False)  # noqa: S603
    assert done.returncode == 0, done.stderr[-2000:]
    return done.stdout


@pytest.fixture(scope="session", autouse=True)
def gateway() -> Iterator[None]:
    forward = subprocess.Popen(  # noqa: S603
        [*KUBECTL, "-n", "envoy-gateway-system", "port-forward", "svc/api-gateway", "18100:80"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 30
        while True:
            try:
                call(None, "/v1/genres")
                break
            except OSError:
                assert time.monotonic() < deadline, "the gateway never answered"
                time.sleep(0.5)
        yield
    finally:
        forward.terminate()
        forward.wait()


def make_users(count: int) -> list[User]:
    first = time.time_ns() // 1_000_000
    command = ["exec", "deploy/auth", "--", "service", "fake-users", "--output", "/dev/stdout"]
    lines = run(*PRODUCTION, *command, "--first", str(first), "--count", str(count))
    return [json.loads(line) for line in lines.splitlines() if '"access_token"' in line]


def call(
    user: User | None,
    path: str,
    body: object = None,
    *,
    method: str = "",
    acting: str = "",
    headers: dict[str, str] | None = None,
) -> Any:
    sent = {"Content-Type": "application/json"} | (headers or {})
    if user:
        sent |= {"Cookie": f"access_token={user['access_token']}"}
        sent |= {"X-CSRF-Token": user["csrf_token"]}
    if acting:
        sent["X-Acting-Profile-Id"] = acting
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(  # noqa: S310
        API + path, data, sent, method=method or ("GET" if body is None else "POST")
    )
    with urllib.request.urlopen(request, timeout=20) as answer:  # noqa: S310
        text = answer.read()
    return json.loads(text) if text else None


def refusal(*args: Any, **more: Any) -> int:
    with pytest.raises(urllib.error.HTTPError) as error:
        call(*args, **more)
    return error.value.code


def make_profile(user: User, kind: str = "musician") -> str:
    body = {
        "type": kind,
        "handle": f"c_{uuid.uuid4().hex[:20]}",
        "display_name": f"Cluster {kind}",
        "city": "Noida",
        "country": "IN",
        "share_to_feed": False,
    }
    return str(call(user, "/v1/profiles", body)["id"])


def until[T](what: str, look: Any, seconds: float = 60) -> Any:
    deadline = time.monotonic() + seconds
    while not (found := look()):
        assert time.monotonic() < deadline, what
        time.sleep(0.3)
    return found


def test_somebody_joins_a_band_through_an_audition_and_a_fan_reads_it() -> None:
    """Every part but News and pictures: over REST, gRPC, Kafka, both databases and Redis."""
    leader, drummer, fan = make_users(3)
    make_profile(leader)
    band, me, reader = make_profile(leader, "band"), make_profile(drummer), make_profile(fan)
    call(fan, f"/v1/follows/profile/{band}", method="PUT", acting=reader)
    post = call(
        leader,
        "/v1/opportunities",
        {
            "client_request_id": str(uuid.uuid4()),
            "type": "audition",
            "title": "Looking for a drummer",
            "closes_at": (datetime.now(UTC) + timedelta(days=2)).isoformat(),
            "share_to_feed": True,
        },
        acting=band,
    )["id"]
    wanted = {"message": "I play drums", "attachments": []}
    sent = call(drummer, f"/v1/opportunities/{post}/applications", wanted, acting=me)["id"]
    call(leader, f"/v1/applications/{sent}/select", method="POST", acting=band)
    box = "/v1/membership-requests"
    (invite,) = until(
        "the invite never came", lambda: call(drummer, f"{box}?box=incoming", acting=me)["items"]
    )
    call(drummer, f"{box}/{invite['id']}/accept", {"share_to_feed": True}, acting=me)
    until(
        "the fan never read of it",
        lambda: [
            one
            for one in call(fan, "/v1/feed", acting=reader)["items"]
            if one["type"] == "member_joined" and one["actor"]["id"] == band
        ],
    )
    until("the alert never came", lambda: call(drummer, "/v1/notifications")["items"])
    until(
        "Search never heard of the band",
        lambda: band in json.dumps(call(fan, "/v1/search?q=Cluster%20band", acting=reader)),
    )


def test_live_alerts_and_chat_stay_open() -> None:
    (user,) = make_users(1)
    make_profile(user)
    cookie = {"Cookie": f"access_token={user['access_token']}"}

    def listen() -> None:
        request = urllib.request.Request(f"{API}/v1/live", headers=cookie)  # noqa: S310
        with urllib.request.urlopen(request, timeout=30) as stream:  # noqa: S310
            started = time.monotonic()
            while time.monotonic() - started < 17:  # other answers end after 15
                assert stream.readline(), "the stream ended"

    async def both() -> None:
        listening = asyncio.create_task(asyncio.to_thread(listen))
        address = f"{API.replace('http', 'ws')}/v1/chat/socket"
        origin = websockets.Origin(WEBSITE)
        async with websockets.connect(address, origin=origin, additional_headers=cookie) as socket:
            await asyncio.sleep(17)
            await asyncio.wait_for(await socket.ping(), 5)
        await listening

    asyncio.run(both())


def test_only_our_website_may_ask_and_the_inside_stays_inside() -> None:
    for origin, allowed in ((WEBSITE, WEBSITE), ("http://localhost:3001", None)):
        request = urllib.request.Request(  # noqa: S310
            f"{API}/v1/genres", headers={"Origin": origin}
        )
        with urllib.request.urlopen(request, timeout=10) as answer:  # noqa: S310
            assert answer.headers["Access-Control-Allow-Origin"] == allowed
    for path in ("/.well-known/jwks.json", "/metrics", "/readyz"):
        assert refusal(None, path) == 404


def test_the_load_balancer_finds_the_gateway() -> None:
    """infra/ names the address of the health check and the port of the pods."""
    with urllib.request.urlopen(f"{API}/healthz", timeout=10) as answer:  # noqa: S310
        assert answer.status == 200
    command = ["-n", "envoy-gateway-system", "get", "svc", "api-gateway", "-o", "json"]
    (port,) = json.loads(run(*KUBECTL, *command))["spec"]["ports"]
    assert port["targetPort"] == 10080


def test_a_bad_token_is_answered_by_the_service() -> None:
    """The website understands only our own answers."""
    bad = {"access_token": "made.up.token", "csrf_token": "x"}
    with pytest.raises(urllib.error.HTTPError) as error:
        call(bad, "/v1/me")
    assert (error.value.code, json.load(error.value)["code"]) == (401, "sign_in_required")


def test_one_busy_person_is_slowed_down_and_nobody_else() -> None:
    busy, calm = make_users(2)

    refused: list[urllib.error.HTTPError] = []

    def ask(user: User | None, path: str, name: str) -> int:
        try:
            call(user, path, headers={"X-Person": name, "Origin": WEBSITE})
        except urllib.error.HTTPError as error:
            refused.append(error)
            return error.code
        return 200

    # The limit is 100 a minute, and a new minute may just begin.
    answers = Counter(ask(busy, "/v1/me", uuid.uuid4().hex) for _ in range(230))
    assert answers[429] >= 30
    assert answers[200] <= 200
    # A browser may read it, and the website knows this code.
    assert json.load(refused[0])["code"] == "rate_limited"
    assert refused[0].headers["Retry-After"] == "60"
    assert refused[0].headers["Access-Control-Allow-Origin"] == WEBSITE
    assert refused[0].headers["Access-Control-Allow-Credentials"] == "true"
    # Nobody can use up somebody else's requests by giving their name.
    assert {ask(None, "/v1/genres", calm["user_id"]) for _ in range(230)} == {200}
    assert call(calm, "/v1/me")["id"] == calm["user_id"]


def test_an_avatar_is_checked_and_shown() -> None:
    """Profile, R2, Kafka and media-worker. The browser uploads straight to R2."""
    (user,) = make_users(1)
    profile = f"/v1/profiles/{make_profile(user)}"
    photo = io.BytesIO()
    Image.new("RGB", (600, 600), "teal").save(photo, "JPEG")
    wanted = {"content_type": "image/jpeg", "size_bytes": len(photo.getvalue())}
    try:
        link = call(user, f"{profile}/avatar-uploads", wanted)
    except urllib.error.HTTPError as error:
        if error.code != 503:
            raise
        pytest.skip("R2 is not set up, so uploads were not tested")
    upload = urllib.request.Request(  # noqa: S310
        link["upload_url"], photo.getvalue(), link["headers"], method="PUT"
    )
    with urllib.request.urlopen(upload, timeout=30) as answer:  # noqa: S310
        assert answer.status == 200
    call(user, f"{profile}/avatar-uploads/{link['upload_id']}/complete", {})
    until("the avatar was never approved", lambda: call(user, profile)["avatar_url"])


def test_a_stranger_in_the_cluster_reaches_nothing() -> None:
    """Of two equal pods, only the one that is labelled as ours gets through."""
    doors = {
        "pgbouncer-core": 6432,
        "redis-live": 6379,
        "redis-cache": 6379,
        "qdrant": 6333,
        "kafka-kafka-bootstrap": 9092,
        "auth": 8000,
    }
    closed = {"profile": 8000, "profile-grpc": 50051, "social-grpc": 50051, "live": 8000}
    code = (
        "import socket,sys\n"
        "for door in sys.argv[1:]:\n"
        "    host, port = door.split(':')\n"
        "    try: socket.create_connection((host, int(port)), 1); print(door, 'open')\n"
        "    except OSError: print(door, 'closed')\n"
    )
    every = [f"{host}:{port}" for host, port in (doors | closed).items()]

    def knock(name: str, labels: str) -> set[str]:
        pod = f"{name}-{uuid.uuid4().hex[:6]}"
        image = ["--image=frikkinwave/auth:latest", "--image-pull-policy=Never"]
        command = ["--command", "--", "python", "-c", code, *every]
        run(*PRODUCTION, "run", pod, f"--labels={labels}", "--restart=Never", *image, *command)
        try:
            ended = "--for=jsonpath={.status.phase}=Succeeded"
            run(*PRODUCTION, "wait", ended, f"pod/{pod}", "--timeout=60s")
            lines = [line.split() for line in run(*PRODUCTION, "logs", pod).splitlines()]
        finally:
            run(*PRODUCTION, "delete", "pod", pod, "--now")
        assert [door for door, _ in lines] == every
        return {door for door, answer in lines if answer == "open"}

    assert knock("stranger", "app=stranger") == set()
    ours = knock("ours", "app.kubernetes.io/part-of=frikkinwave")
    assert ours == {f"{host}:{port}" for host, port in doors.items()}


def test_a_service_cannot_open_the_database_of_another() -> None:
    code = (
        "import os, psycopg\n"
        "for name in ('profile', 'auth'):\n"
        "    url = os.environ['DATABASE_URL'].rsplit('/', 1)[0] + '/' + name\n"
        "    try: psycopg.connect(url).close(); print(name, 'open')\n"
        "    except psycopg.Error as error: print(name, 'closed', error)\n"
    )
    said = run(*PRODUCTION, "exec", "deploy/profile", "--", "python", "-c", code)
    assert "profile open" in said
    assert "auth closed" in said
    assert "permission denied" in said


def test_an_update_loses_no_request() -> None:
    """Profile is replaced while people read it."""
    stop, answers = threading.Event(), Counter[str]()

    def read() -> None:
        while not stop.is_set():
            try:
                call(None, "/v1/genres")
                answers["good"] += 1
            except OSError as error:
                answers[repr(error)[:80]] += 1
            time.sleep(0.02)

    readers = [threading.Thread(target=read) for _ in range(4)]
    for reader in readers:
        reader.start()
    try:
        run(*PRODUCTION, "rollout", "restart", "deployment/profile")
        run(*PRODUCTION, "rollout", "status", "deployment/profile", "--timeout=120s")
        time.sleep(8)  # the old pod is still finishing
    finally:
        stop.set()
        for reader in readers:
            reader.join()
    assert answers["good"] > 200
    assert set(answers) == {"good"}


@pytest.mark.parametrize("name", ["account-erasure-job", "reminder-job", "news-job"])
def test_a_job_runs_to_its_end(name: str) -> None:
    once = f"{name}-{uuid.uuid4().hex[:6]}"
    run(*PRODUCTION, "create", "job", once, f"--from=cronjob/{name}")
    run(*PRODUCTION, "wait", "--for=condition=complete", f"job/{once}", "--timeout=90s")


def test_nothing_had_to_be_restarted() -> None:
    pods = json.loads(run(*PRODUCTION, "get", "pods", "-o", "json"))["items"]
    restarts = {
        pod["metadata"]["name"]: one["restartCount"]
        for pod in pods
        for one in pod["status"].get("containerStatuses", [])
        if one["restartCount"]
    }
    assert restarts == {}
