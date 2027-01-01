"""deploy/ agrees with the contracts and with compose.yaml, so neither is forgotten."""

import json
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from scripts.dashboard import queries
from tests.api import SPECS
from tests.conftest import CONTRACTS
from tests.contracts.test_gateway import INSIDE_ONLY, SERVED_BY

ROOT = CONTRACTS.parent
DEPLOY = ROOT / "deploy"
SERVICES = sorted(path.stem for path in (DEPLOY / "services").glob("*.yaml"))
COMPOSE = yaml.safe_load((ROOT / "compose.yaml").read_text())["services"]


type Json = dict[str, Any]


def render(chart: str, *values: Path) -> list[Json]:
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
    timers |= {name for name in deployed if name.endswith("-resend")}  # by hand: `make resend`
    assert deployed - {renamed.get(name, name) for name in local} <= timers


def test_every_endpoint_reaches_its_service() -> None:
    """Gateway API: an exact path wins, then the longest beginning."""
    matches: list[tuple[str, str, str]] = []
    for route in render("gateway"):
        if route["kind"] == "HTTPRoute":
            for match in route["spec"]["rules"][0]["matches"]:
                # feed-api has a second address, for a new version.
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
    names = {name for found in callers.values() for name in found}
    idle |= {name for name in names if name.endswith(("-migrate", "-resend"))}
    assert {k: v - idle for k, v in callers.items()} == allowed, json.dumps(str(callers))


# --- scaling


def service_file(service: str) -> Json:
    found: Json = yaml.safe_load((DEPLOY / "services" / f"{service}.yaml").read_text())
    return found


def test_scaling_is_that_of_the_plan() -> None:
    plan = (ROOT / "docs/PLAN.md").read_text()
    table = plan.split("## Scaling rules")[1].split("Every number is")[0]
    wanted = {}
    for line in re.findall(r"^\| (`.*)\|$", table, re.MULTILINE):
        names, _, target, limits = [cell.strip() for cell in line.split("|")]
        if (dash := "\N{EN DASH}") in limits and "per publishing" not in limits:
            least, most = map(int, limits.split(dash))
            number = re.search(r"[\d,]+", target)
            assert number
            for name in re.findall(r"`([^`]+)`", names):
                wanted[name] = (least, most, int(number[0].replace(",", "")))
    have = {}
    for service in SERVICES:
        for name, one in service_file(service).get("workloads", {}).items():
            scale = one["scale"]
            by = scale.get("cpu") or scale.get("connections") or scale.get("requests")
            by = 70 if by == 105 else by  # 70% of 150, which docs/MEASUREMENTS.md has
            have[name] = (scale["least"], scale["most"], by or scale["messages"])
    assert have == wanted


def test_waiting_messages_are_counted_where_they_wait() -> None:
    """Every reader has a topic for its dead letters. So the contract says who reads what."""
    topics = yaml.safe_load((CONTRACTS / "kafka/topics.yaml").read_text())["topics"]
    reads: dict[str, set[str]] = {}
    for name in topics:
        if name.endswith(".dlq"):
            topic, reader = name.removesuffix(".dlq").rsplit(".", 1)
            reads.setdefault(reader, set()).add(topic)
    for service in SERVICES:
        for one in service_file(service).get("workloads", {}).values():
            groups = one["scale"].get("lag", {})
            for group, counted in groups.items():
                collection = service_file(service)["env"].get("COLLECTION", "")
                assert reads[group.removesuffix(f"-{collection}")] == set(counted), group
            # A thirteenth reader of twelve partitions would have nothing to do.
            partitions = [topics[topic]["partitions"] for all_ in groups.values() for topic in all_]
            assert one["scale"]["most"] <= max(partitions, default=99)


# --- environments

ENVIRONMENTS = {
    "small": ["small"],
    "full": ["small", "full"],
    "mumbai": ["small", "mumbai"],
    "staging": ["small", "staging"],
    "ci": ["ci"],
    "ci-releases": ["ci", "ci-releases"],
}


def whole(environment: str, tmp_path: Path) -> dict[str, list[Json]]:
    """What Argo CD would make of it: application --> everything in it."""
    names = [f"environments/{name}.yaml" for name in ENVIRONMENTS[environment]]
    found: dict[str, list[Json]] = {}
    for one in render("environment", DEPLOY / "qdrant.yaml", *(DEPLOY / name for name in names)):
        name, source = one["metadata"]["name"].removeprefix("x-"), one["spec"]["source"]
        if "path" not in source:
            found[name] = [source["helm"]["valuesObject"]]
            continue
        chart = ROOT / source["path"]
        own = tmp_path / f"{environment}-{name}.yaml"
        values = source["helm"]["valuesObject"] | ({"project": "x"} if name == "secrets" else {})
        own.write_text(yaml.safe_dump(values))
        files = [chart / path for path in source["helm"].get("valueFiles", [])]
        found[name] = render(chart.name, *files, own)
    return found


@pytest.fixture(scope="module")
def environments(tmp_path_factory: pytest.TempPathFactory) -> dict[str, dict[str, list[Json]]]:
    folder = tmp_path_factory.mktemp("environments")
    return {name: whole(name, folder) for name in ENVIRONMENTS}


def of_kind(parts: dict[str, list[Json]], *kinds: str) -> dict[str, Json]:
    return {
        one["metadata"]["name"]: one
        for things in parts.values()
        for one in things
        if one.get("kind") in kinds
    }


def test_a_region_that_only_reads(environments: dict[str, dict[str, list[Json]]]) -> None:
    parts = environments["mumbai"]
    pods = of_kind(parts, "Deployment", "Rollout")
    ours = {name for name in pods if not name.startswith(("pgbouncer", "redis"))}
    # The load balancer sends people there for the same services.
    edge = (ROOT / "infra/edge/main.tf").read_text()
    nearby = re.search(r"nearby +=( \[.*\])", edge)
    assert nearby
    assert ours == set(json.loads(nearby[1]))
    assert of_kind(parts, "Job", "CronJob", "Kafka", "KafkaTopic") == {}
    for name in ours:
        env = pods[name]["spec"]["template"]["spec"]["containers"][0]["env"]
        by_name = {one["name"]: one.get("value") for one in env}
        assert by_name["READ_ONLY"] == "true"
        assert "-replica:" in str(by_name["REPLICA_DATABASE_URL"])
    assert of_kind(parts, "HTTPRoute").keys() <= {*ours, "live-open"} | {"open"}


def test_the_code_of_what_only_reads_can_do_so() -> None:
    for service in SERVICES:
        workloads = service_file(service).get("workloads", {})
        code = (ROOT / f"services/{service}/src").glob("*/__main__.py")
        if any(one.get("nearby") and one.get("command") == "serve" for one in workloads.values()):
            text = next(code).read_text()
            consumes = re.search(r"async def serve.*?(?=\nasync def|\Z)", text, re.DOTALL)
            assert consumes
            if "Consumer(" in consumes[0]:
                assert "if read_only()" in consumes[0], service


def test_every_rule_of_the_gateway_has_something_to_rule(
    environments: dict[str, dict[str, list[Json]]],
) -> None:
    """Kubernetes refuses one that points at nothing."""
    for name, parts in environments.items():
        routes = of_kind(parts, "HTTPRoute").keys()
        for rule in of_kind(parts, "BackendTrafficPolicy", "SecurityPolicy").values():
            targets = rule["spec"]["targetRefs"]
            assert targets, (name, rule["metadata"]["name"])
            assert {one["name"] for one in targets if one["kind"] == "HTTPRoute"} <= routes


def test_no_fixed_number_of_pods_where_scaling_is_on(
    environments: dict[str, dict[str, list[Json]]],
) -> None:
    """Or every release would take away the pods that were added."""
    for parts in environments.values():
        scaled = of_kind(parts, "ScaledObject")
        assert scaled
        for name in scaled:
            assert "replicas" not in of_kind(parts, "Deployment", "Rollout")[name]["spec"]


def test_nothing_in_full_exists_once(environments: dict[str, dict[str, list[Json]]]) -> None:
    parts = environments["full"]
    assert of_kind(parts, "KafkaNodePool")["brokers"]["spec"]["replicas"] == 3
    assert parts["qdrant"][0]["replicaCount"] == 3
    least = {
        name: one["spec"]["minReplicaCount"] for name, one in of_kind(parts, "ScaledObject").items()
    }
    assert least["feed-api"] == least["chat"] == least["auth"] == 2


def test_staging_is_free_and_apart(environments: dict[str, dict[str, list[Json]]]) -> None:
    text = yaml.safe_dump_all(environments["staging"].values())
    assert not re.search(r"value: (openai|newsdata|google)$", text, re.MULTILINE)
    assert "production-" not in text
    for one in of_kind(environments["staging"], "Deployment", "Rollout").values():
        for setting in one["spec"]["template"]["spec"]["containers"][0].get("env", []):
            if setting["name"] == "DATABASE_URL":
                assert setting["value"].split("/")[-1].startswith("staging_")


def test_every_number_of_the_dashboard_is_kept() -> None:
    rules = yaml.safe_load((DEPLOY / "operators.yaml").read_text())["operators"]["prometheus"]
    groups = rules["values"]["serverFiles"]["recording_rules.yml"]["groups"]
    kept = {rule["record"] for group in groups for rule in group["rules"]}
    used = set(re.findall(r"kept:\w+", " ".join(queries().values())))
    assert used == kept
