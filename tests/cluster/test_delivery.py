"""Scaling, gradual releases and the numbers of the dashboard, in the throwaway cluster."""

import json
import re
import uuid
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from scripts.argo import Cluster
from scripts.dashboard import queries
from tests.cluster.browser import KUBECTL, PRODUCTION, User, make_users, run, until

CLUSTER = Cluster("kind-frikkinwave-check")
OUTSIDE = [*KUBECTL, "-n", "envoy-gateway-system"]
# Makes a profile for each person, asks for their feeds at a steady pace, and counts the
# answers when it is told to stop.
ASK = """
import asyncio, collections, json, os, signal, time, urllib.request, urllib.error, uuid
from concurrent.futures import ThreadPoolExecutor
address, pace = os.environ["ADDRESS"], float(os.environ["PACE"])
answers = collections.Counter()
def send(url, headers, body=None):
    request = urllib.request.Request(url, body and json.dumps(body).encode(), headers)
    with urllib.request.urlopen(request, timeout=9) as answer: return answer.status, answer.read()
def join(person):
    login = {"Cookie": f"access_token={person['access_token']}",
             "X-CSRF-Token": person["csrf_token"]}
    about = {"type": "musician", "handle": f"c_{uuid.uuid4().hex[:20]}", "display_name": "Visitor",
             "city": "Noida", "country": "IN", "share_to_feed": False}
    url = address.replace("/v1/feed", "/v1/profiles")
    _, made = send(url, login | {"Content-Type": "application/json"}, about)
    return login | {"X-Acting-Profile-Id": json.loads(made)["id"]}
def ask(headers):
    try: status, _ = send(address, headers)
    except urllib.error.HTTPError as error:
        # The gateway answers in its own words, a service with a code.
        said = error.read().decode(errors="replace")[:120] if error.code >= 500 else ""
        when = time.strftime(" %H:%M:%S ", time.gmtime()) if said else ""
        status = f"{error.code}{when}{said}"
    except OSError as error: status = repr(error)[:60]
    answers[str(status)] += 1
async def main():
    loop, stop = asyncio.get_running_loop(), asyncio.Event()
    loop.add_signal_handler(signal.SIGTERM, stop.set)
    with ThreadPoolExecutor(40) as pool:
        people = list(pool.map(join, json.loads(os.environ["PEOPLE"]))) or [{}]
        print("asking", flush=True)
        number, start = 0, loop.time()
        while not stop.is_set():
            pool.submit(ask, people[number % len(people)])
            number += 1
            await asyncio.sleep(max(0, start + number / pace - loop.time()))
    print(json.dumps(answers), flush=True)
asyncio.run(main())
"""


@contextmanager
def visitors(address: str, pace: int, people: list[User]) -> Iterator[Counter[str]]:
    """Inside the cluster, because `kubectl port-forward` is no road for traffic. The counter
    is filled when they have left.
    """
    name, answers = f"visitors-{uuid.uuid4().hex[:6]}", Counter[str]()
    env = {"ADDRESS": address, "PACE": str(pace), "PEOPLE": json.dumps(people)}
    container = {
        "name": name,
        "image": "frikkinwave/auth:latest",
        "imagePullPolicy": "Never",
        "command": ["python", "-c", ASK],
        "env": [{"name": key, "value": value} for key, value in env.items()],
    }
    CLUSTER.apply(
        {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": {"name": name, "namespace": "envoy-gateway-system"},
            "spec": {"restartPolicy": "Never", "containers": [container]},
        }
    )
    try:
        run(*OUTSIDE, "wait", "--for=condition=Ready", f"pod/{name}", "--timeout=60s")
        until("the visitors never came", lambda: "asking" in run(*OUTSIDE, "logs", name))
        yield answers
        run(*OUTSIDE, "exec", name, "--", "python", "-c", "import os; os.kill(1, 15)")
        ended = "--for=jsonpath={.status.phase}=Succeeded"
        run(*OUTSIDE, "wait", ended, f"pod/{name}", "--timeout=60s")
        answers.update(json.loads(run(*OUTSIDE, "logs", name).splitlines()[-1]))
    finally:
        run(*OUTSIDE, "delete", "pod", name, "--now", "--ignore-not-found")


def rollout() -> Any:
    return json.loads(run(*PRODUCTION, "get", "rollout", "feed-api", "-o", "json"))


def weight() -> int:
    """How much of the traffic the new version gets, as the gateway has it."""
    route = json.loads(run(*PRODUCTION, "get", "httproute", "feed-api", "-o", "json"))
    backends = route["spec"]["rules"][0]["backendRefs"]
    return int(next(one["weight"] for one in backends if one["name"].endswith("-canary")))


def version() -> str:
    return str(rollout()["status"]["currentPodHash"])


def release(**env: str) -> None:
    """A new version of feed-api: the same image with another setting. Returns when Argo
    Rollouts has seen it.
    """
    before = version()
    template = rollout()["spec"]["template"]["spec"]["containers"][0]
    kept = [one for one in template["env"] if one["name"] not in env]
    new = kept + [{"name": name, "value": value} for name, value in env.items()]
    where = "/spec/template/spec/containers/0/env"
    patch = json.dumps([{"op": "replace", "path": where, "value": new}])
    run(*PRODUCTION, "patch", "rollout", "feed-api", "--type=json", "-p", patch)
    until("nobody saw the new version", lambda: version() != before)


def watch(end: str) -> list[int]:
    """The weights that the new version had until the release ended this way."""
    seen: list[int] = []

    def look() -> bool:
        if (share := weight()) not in seen[-1:]:
            seen.append(share)
        return bool(rollout()["status"].get("phase") == end)

    until(f"the release did not become {end}: {seen}", look, seconds=180)
    return seen


def test_a_release_is_gradual_and_a_bad_one_goes_back() -> None:
    gateway = "http://api-gateway.envoy-gateway-system.svc/v1/feed"
    good = next(
        one["value"]
        for one in rollout()["spec"]["template"]["spec"]["containers"][0]["env"]
        if one["name"] == "DATABASE_URL"
    )
    with visitors(gateway, pace=40, people=make_users(60)) as answers:
        release(TRACE_SAMPLE_RATIO=f"0.1{uuid.uuid4().int % 10**6}")
        seen = watch("Healthy")
        assert [one for one in seen if one][:2] == [10, 50], seen
        until("the new version did not become the usual one", lambda: weight() == 0)
    # A release loses no request: no lost connection, and no refusal by the gateway. But this
    # one machine also runs Kubernetes, and each step keeps it busy. Then Profile can miss its
    # 200 ms, and the feed says so. More than 2% of that would take a release back.
    slow = {what for what in answers if what.startswith("503") and '"try_again"' in what}
    assert set(answers) - slow == {"200"}, answers
    assert sum(answers[what] for what in slow) < 0.02 * sum(answers.values()), answers
    assert answers["200"] > 500

    with visitors(gateway, pace=40, people=make_users(60)) as answers:
        release(DATABASE_URL=good.replace("pgbouncer-activity", "nowhere"))
        seen = watch("Degraded")
        assert max(seen) == 10, seen
        assert until("the traffic did not go back", lambda: weight() == 0, 30)
        why = json.loads(run(*PRODUCTION, "get", "analysisruns", "-o", "json"))["items"]
        assert any(one["status"].get("phase") == "Failed" for one in why)
    # Nine in ten never met the bad version.
    assert 0 < sum(answers.values()) - answers["200"] < 0.15 * sum(answers.values()), answers
    release(DATABASE_URL=good)
    until("the good version is not back", lambda: rollout()["status"]["phase"] == "Healthy", 120)


def test_more_requests_bring_more_pods() -> None:
    pods = [*PRODUCTION, "get", "scaledobject", "search-api", "-o", "json"]
    assert json.loads(run(*pods))["spec"]["maxReplicaCount"] == 2

    def running() -> int:
        found = json.loads(run(*PRODUCTION, "get", "deployment", "search-api", "-o", "json"))
        return int(found["status"].get("readyReplicas", 0))

    # 105 a second for each pod. Without a login they are cheap to answer.
    with visitors("http://search-api.production.svc:8000/v1/search?q=x", 200, []) as answers:
        until("no second pod came", lambda: running() == 2, seconds=120)
    assert set(answers) == {"401"}


def test_every_number_on_the_dashboard_exists() -> None:
    """Also those that are zero. What cannot exist here is named."""
    not_here = {
        "Copies behind their primary",
        "Releases",
        "Slowest 1% of chat frames",
        "Dead letters",
        # The pretended model is not measured.
        "Model calls",
        "Slowest 1% of model calls",
        "Paid in the last hour",
    }
    empty = set()
    for name, query in queries().items():
        asked = query.replace("$namespace", "production").replace("$region", ".*")
        assert "$" not in asked
        if not CLUSTER.ask(asked):
            empty.add(re.sub(r": [^:]*$", "", name))
    assert empty <= not_here


def test_nothing_had_to_be_scaled_by_hand() -> None:
    """Every rule could read its number. CPU needs a part that only Google's clusters have."""
    found = json.loads(run(*PRODUCTION, "get", "scaledobjects", "-o", "json"))["items"]
    unready = {
        one["metadata"]["name"]
        for one in found
        if {"type": "Ready", "status": "True"}.items()
        and not any(
            c["type"] == "Ready" and c["status"] == "True" for c in one["status"]["conditions"]
        )
    }
    assert unready == set()
