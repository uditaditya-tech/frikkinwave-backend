"""deploy/ agrees with the contracts and with compose.yaml, so neither is forgotten."""

import json
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.api import SPECS
from tests.conftest import CONTRACTS
from tests.contracts.test_gateway import INSIDE_ONLY, SERVED_BY

ROOT = CONTRACTS.parent
DEPLOY = ROOT / "deploy"
SERVICES = sorted(path.stem for path in (DEPLOY / "services").glob("*.yaml"))
COMPOSE = yaml.safe_load((ROOT / "compose.yaml").read_text())["services"]


def render(chart: str, *values: Path) -> list[dict[str, Any]]:
    command = ["helm", "template", "x", str(DEPLOY / "charts" / chart)]
    for path in values:
        command += ["--values", str(path)]
    text = subprocess.run(command, capture_output=True, text=True, check=True)  # noqa: S603
    return [one for one in yaml.safe_load_all(text.stdout) if one]


def containers(service: str) -> dict[str, dict[str, Any]]:
    """Workload --> its container."""
    found = {}
    for one in render("service", DEPLOY / "services" / f"{service}.yaml"):
        spec = one.get("spec", {})
        template = spec.get("jobTemplate", {}).get("spec", spec).get("template")
        if one["kind"] in ("Deployment", "Rollout", "Job", "CronJob"):
            found[one["metadata"]["name"]] = template["spec"]["containers"][0]
    return found


def test_every_image_has_its_file() -> None:
    images = {path.parent.name for path in ROOT.glob("services/*/pyproject.toml")}
    assert {*SERVICES, "outbox-relay"} == images


@pytest.mark.parametrize("service", SERVICES)
def test_the_same_settings_as_locally(service: str) -> None:
    """Compose is what every test runs with. A setting added there must reach the cloud."""
    wrong = {}
    for name, container in containers(service).items():
        local = {
            f"{service}-{container['args'][0]}" if "args" in container else name,
            name,
            name.removesuffix("-job"),
        } & COMPOSE.keys()
        if not local:
            continue  # the jobs, which have no timer locally
        wanted = set(COMPOSE[local.pop()]["environment"])
        have = {one["name"] for one in container["env"]} - {"DB_PASSWORD"}
        extra = {"PRETEND_DELAY_MS", "COOKIE_DOMAIN", "QDRANT_SHARDS", "QDRANT_COPIES"}
        extra |= {"OPENAI_PROVIDER_ID", "OPENAI_ACCOUNT_ID"}  # instead of the key
        if (wanted ^ have) - extra:
            wrong[name] = sorted((wanted ^ have) - extra)
    assert wrong == {}


def test_every_local_workload_is_deployed() -> None:
    deployed = {name for service in SERVICES for name in containers(service)}
    infrastructure = {name for name, one in COMPOSE.items() if "build" not in one}
    local = COMPOSE.keys() - infrastructure
    renamed = {"news": "news-job"}
    assert {renamed.get(name, name) for name in local} <= deployed
    timers = {"account-erasure-job", "reminder-job", "news-job"}
    assert deployed - {renamed.get(name, name) for name in local} <= timers


def test_every_endpoint_reaches_its_service() -> None:
    """Gateway API: an exact path wins, then the longest beginning."""
    matches: list[tuple[str, str, str]] = []
    for route in render("gateway"):
        if route["kind"] == "HTTPRoute":
            for match in route["spec"]["rules"][0]["matches"]:
                service = route["spec"]["rules"][0]["backendRefs"][0]["name"]
                matches.append((match["path"]["type"], match["path"]["value"], service))

    def answers(path: str) -> str | None:
        fits = [
            (kind == "Exact", len(value), service)
            for kind, value, service in matches
            if path == value or (kind == "PathPrefix" and path.startswith(f"{value}/"))
        ]
        return max(fits)[2] if fits else None

    wrong = {}
    for name, spec in SPECS.items():
        service = SERVED_BY.get(name, name.removesuffix(".yaml"))
        for path in spec["paths"].keys() - INSIDE_ONLY:
            if (found := answers(re.sub(r"\{\w+\}", "x", path))) != service:
                wrong[path] = found
    assert wrong == {}
    assert [answers(path) for path in (*INSIDE_ONLY, "/metrics", "/readyz")] == [None] * 3


def test_every_topic_is_made_with_copies_on_three_brokers(tmp_path: Path) -> None:
    three = tmp_path / "three.yaml"
    three.write_text("kafka: { brokers: 3 }")
    made = render("data", CONTRACTS / "kafka/topics.yaml", three)
    topics = {one["metadata"]["name"]: one["spec"] for one in made if one["kind"] == "KafkaTopic"}
    wanted = yaml.safe_load((CONTRACTS / "kafka/topics.yaml").read_text())["topics"]
    assert topics.keys() == wanted.keys()
    assert {one["replicas"] for one in topics.values()} == {3}
    kafka = next(one for one in made if one["kind"] == "Kafka")
    assert kafka["spec"]["kafka"]["config"]["min.insync.replicas"] == 2


def test_who_may_call_over_grpc_is_who_does() -> None:
    """The network rules are held to the addresses that the services really use."""
    callers: dict[str, set[str]] = {"profile": set(), "social": set()}
    allowed: dict[str, set[str]] = {}
    for service in SERVICES:
        for name, container in containers(service).items():
            for target in callers:
                address = f"{target.upper()}_ADDRESS"
                if any(one["name"] == address for one in container["env"]):
                    callers[target].add(name)
        for one in render("service", DEPLOY / "services" / f"{service}.yaml"):
            if one["kind"] == "NetworkPolicy" and one["metadata"]["name"] in callers:
                rule = next(r for r in one["spec"]["ingress"] if r["ports"] == [{"port": "grpc"}])
                allowed[one["metadata"]["name"]] = {
                    peer["podSelector"]["matchLabels"]["app.kubernetes.io/name"]
                    for peer in rule["from"]
                }
    # They have the address in their settings, but never call.
    idle = {"counter-worker", "reminder-job", "search-prepare", "chat-migrate"}
    idle |= {name for names in callers.values() for name in names if name.endswith("-migrate")}
    assert {k: v - idle for k, v in callers.items()} == allowed, json.dumps(str(callers))
