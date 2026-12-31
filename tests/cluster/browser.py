"""Talks to the throwaway cluster through its gateway, as a browser would."""

import json
import subprocess
import time
import urllib.error
import urllib.request
import uuid
from typing import Any

import pytest

KUBECTL = ["kubectl", "--context", "kind-frikkinwave-check"]
PRODUCTION = [*KUBECTL, "-n", "production"]
API = "http://127.0.0.1:18100"
WEBSITE = "http://localhost:3000"
User = dict[str, str]


def run(*command: str) -> str:
    done = subprocess.run(command, capture_output=True, text=True, check=False)  # noqa: S603
    assert done.returncode == 0, done.stderr[-2000:]
    return done.stdout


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
