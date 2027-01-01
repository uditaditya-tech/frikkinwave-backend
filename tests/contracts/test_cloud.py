"""`make cloud-up` and `make cloud-down` against a pretended Google: what happens, and in
which order. Nothing here leaves this machine.
"""

import json
from typing import Any

import pytest
import yaml

from scripts import cloud
from scripts.argo import DEPLOY, Cluster

FACTS: dict[str, dict[str, Any]] = {
    "foundation": {
        "images": "us-central1-docker.pkg.dev/a-project/images",
        "databases": {"core": "10.0.0.2", "activity": "10.0.0.3"},
        "models_identity": {"email": "models@a-project.iam.gserviceaccount.com", "sub": "1"},
    },
    "small": {"regions": {"us": "us-central1-a"}, "replicas": {}, "inside": {}},
    "full": {
        "regions": {"mumbai": "asia-south1-a", "us": "us-central1-a"},
        "replicas": {
            "core-us": "10.0.0.4",
            "activity-us": "10.0.0.5",
            "core-mumbai": "10.0.1.4",
            "activity-mumbai": "10.0.1.5",
        },
        "inside": {"redis-live": "10.10.0.9", "auth": "10.10.0.10"},
    },
}


class Google:
    """Remembers what it was asked, in order."""

    def __init__(self) -> None:
        self.did: list[str] = []
        self.size = "small"
        self.databases = "NEVER"
        self.clusters: set[str] = set()
        self.lag = [7, 0, 3, 0, 0]
        self.environments = ["production"]
        self.edge: tuple[str, ...] = ()
        self.given: dict[tuple[str, str], dict[str, Any]] = {}

    def gcloud(self, *command: str) -> str:
        words = " ".join(command)
        if words.startswith("sql instances patch"):
            self.databases = command[4].split("=")[1]
            self.did.append(f"{command[3]} {self.databases}")
            return ""
        if words.startswith("sql backups create"):
            self.did.append(f"backup {command[-1]}")
            return ""
        if "access latest" in words:
            assert command[-1] == "databases-admin"
            return '{"PASSWORD": "very-secret"}'
        if words.startswith("container clusters list"):
            return json.dumps([{"name": name} for name in self.clusters])
        if words.startswith("compute network-endpoint-groups delete"):
            self.did.append(f"delete {command[3]}")
            return ""
        if words.startswith("compute network-endpoint-groups list"):
            zones = [cloud.PLACES[name]["zone"] for name in ("us", *self.clusters)]
            return json.dumps([{"zone": f".../{zone}"} for zone in zones])
        if words.startswith("sql instances list"):
            state = {"settings": {"activationPolicy": self.databases}}
            return json.dumps([{"name": name} | state for name in cloud.PRIMARIES])
        return "[]"

    def terraform(self, part: str, *command: str) -> str:
        self.edge = command if part == "edge" else self.edge
        if command[0] == "output":
            facts = FACTS["foundation" if part == "foundation" else self.size]
            return json.dumps({name: {"value": value} for name, value in facts.items()})
        self.did.append(f"terraform {part} {command[0]}")
        if part == "session":
            regions = FACTS[self.size]["regions"]
            self.clusters = set(regions) if command[0] == "apply" else set()
        return ""

    def set_admin_password(self, instance: str, password: str) -> None:
        assert password == "very-secret"  # noqa: S105
        assert self.databases == "ALWAYS"
        self.did.append(f"password {instance}")

    def check(self) -> None:
        assert self.did == []  # before anything costs money

    def cluster(self, name: str) -> Cluster:
        return PretendCluster(name, self)


class PretendCluster(Cluster):
    def __init__(self, name: str, google: Google) -> None:
        super().__init__(name)
        self._google = google

    def kubectl(self, *command: str, give: str | None = None) -> str:
        if give is not None:
            for thing in yaml.safe_load_all(give):
                if thing["kind"] == "Application":
                    name = thing["metadata"]["name"]
                    self._google.given[self.context, name] = thing["spec"]
                    self._google.did.append(f"{name} in {self.context}")
        elif "delete" in command:
            self._google.did.append(f"delete {command[-3]} in {self.context}")
        elif "create" in command:
            self._google.did.append(command[-1].split("/")[1])
        elif "--all-groups" in command:
            self._google.did.append("look at Kafka")
            left = self._google.lag.pop(0)
            return (
                "\nGROUP TOPIC PARTITION CURRENT-OFFSET LOG-END-OFFSET LAG CONSUMER-ID\n"
                f"feed social.events 0 5 {5 + left} {left} x\n"
                "feed profile.events 1 - 0 - -\n"
            )
        elif "namespaces" in command:
            return "\n".join(f"namespace/{name}" for name in self._google.environments)
        elif "--raw" in command:
            return '{"data": {"result": []}}'
        return ""

    def install_argo(self) -> None:
        self._google.did.append(f"argo in {self.context}")

    def wait(self, name: str, minutes: float) -> None:  # noqa: ARG002
        self._google.did.append(f"{name} ready in {self.context}")


def machine(google: Google, answer: str = "") -> cloud.Cloud:
    return cloud.Cloud(google, "a-project", ask=lambda _: answer, sleep=lambda _: None)


def own() -> Any:
    return yaml.safe_load((DEPLOY / "cloud.example.yaml").read_text())


def values(google: Google, region: str, environment: str) -> dict[str, Any]:
    found: dict[str, Any] = google.given[region, environment]["source"]["helm"]["valuesObject"]
    return found


def test_small() -> None:
    google = Google()
    machine(google).up("small", own())
    did = google.did
    assert set(did[:2]) == {"core ALWAYS", "activity ALWAYS"}
    assert did[2:7] == [
        "password core",
        "password activity",
        "terraform session apply",
        "argo in us",
        "platform in us",
    ]
    assert did[7:10] == ["platform ready in us", "production in us", "production ready in us"]
    assert did[10:15] == [f"{name}-resend" for name in cloud.RESEND]
    assert did[15:] == ["terraform edge apply"]

    got = values(google, "us", "production")
    assert got["data"]["pgbouncer"]["instances"].keys() == {"pgbouncer-core", "pgbouncer-activity"}
    assert got["service"]["settings"]["mediaUrl"] == own()["mediaUrl"]
    assert got["service"]["settings"]["tracesTo"] == ""  # no Grafana, no traces
    # Everything about it comes from one folder on the branch of releases, and nothing from
    # main: Argo CD refuses two branches, and a merge must not change production.
    spec = google.given["us", "production"]
    assert "sources" not in spec
    assert spec["source"]["targetRevision"] == "releases"
    assert spec["source"]["path"] == "production/charts/environment"
    assert spec["source"]["helm"]["valueFiles"][-1] == "../../release.yaml"


def test_full_with_staging() -> None:
    google = Google()
    google.size = "full"
    machine(google).up("full", own(), staging="too")
    order = [one for one in google.did if one.startswith(("production ready", "staging ready"))]
    assert order == [
        "staging ready in us",
        "production ready in us",
        "production ready in mumbai",
    ]
    us, far = values(google, "us", "production"), values(google, "mumbai", "production")
    bouncers = far["data"]["pgbouncer"]["instances"]
    assert bouncers["pgbouncer-core-replica"] == {
        "host": "10.0.1.4",
        "port": 5432,
        "users": "pgbouncer-core",
    }
    # Somebody who just changed something reads from the primary, wherever they are.
    assert bouncers["pgbouncer-core"]["host"] == "10.0.0.2"
    assert us["service"]["insideAddress"] in far["service"]["settings"]["authKeysUrl"]
    assert us["data"]["redis"]["insideAddress"] in far["service"]["settings"]["liveUrl"]
    assert us["service"]["insideFrom"] == [cloud.PLACES["mumbai"]["pods"]]
    assert "insideAddress" not in far["service"]
    staging = values(google, "us", "staging")
    assert "gateway-staging" in str(staging["gateway"])
    assert staging["data"]["pgbouncer"]["instances"].keys() == {
        "pgbouncer-core",
        "pgbouncer-activity",
    }


def test_a_rehearsal_touches_nothing_of_production() -> None:
    google = Google()
    machine(google).up("small", own(), staging="only")
    assert ("us", "production") not in google.given
    assert google.edge[1:] == ("-var=regions=[]", "-var=staging=true")
    settings = values(google, "us", "staging")["service"]["settings"]
    assert settings["r2"] == {
        "endpoint": own()["r2"]["endpoint"],
        "privateBucket": "frikkinwave-staging-private",
        "publicBucket": "frikkinwave-staging-public",
    }
    assert settings["mediaUrl"] == own()["staging"]["mediaUrl"]
    assert "staging" not in settings

    google.environments = ["staging"]
    google.did.clear()
    machine(google).down()
    assert "look at Kafka" not in google.did
    assert "terraform session destroy" in google.did


@pytest.mark.parametrize(
    "theirs",
    [
        None,
        {"mediaUrl": "https://other.example.com"},  # the buckets would be production's
        {"r2": {"privateBucket": "a", "publicBucket": "b"}},
        {"r2": {"privateBucket": "a", "publicBucket": ""}, "mediaUrl": "https://other.example.com"},
    ],
)
def test_staging_without_its_own_storage_never_starts(theirs: dict[str, Any] | None) -> None:
    google = Google()
    with pytest.raises(SystemExit, match="Nothing was switched on"):
        machine(google).up("small", own() | {"staging": theirs}, staging="too")
    assert google.did == []


def test_staging_alone_is_small() -> None:
    google = Google()
    with pytest.raises(SystemExit, match="always small"):
        machine(google).up("full", own(), staging="only")
    assert google.did == []


def test_down_loses_nothing(capsys: pytest.CaptureFixture[str]) -> None:
    google = Google()
    google.size, google.clusters, google.databases = "full", {"us", "mumbai"}, "ALWAYS"
    machine(google).down()
    did = google.did
    # A single quiet moment is not enough.
    assert did[:6] == ["terraform edge destroy", *["look at Kafka"] * 5]
    assert set(did[6:8]) == {"backup core", "backup activity"}
    assert did.index("terraform session destroy") > max(
        i for i, one in enumerate(did) if "production in" in one
    )
    assert did.index("core NEVER") > did.index("terraform session destroy")
    assert "delete gateway-production" in did
    assert "Off." in capsys.readouterr().out


def test_down_asks_before_events_are_lost() -> None:
    google = Google()
    google.clusters, google.lag = {"us"}, [4] * 100
    with pytest.raises(SystemExit, match="still on"):
        machine(google, "n").down()
    assert "terraform session destroy" not in google.did


def test_it_says_what_is_left(capsys: pytest.CaptureFixture[str]) -> None:
    google = Google()
    google.clusters, google.databases = {"us"}, "ALWAYS"
    machine(google).leftovers()
    shown = capsys.readouterr().out
    assert "clusters: us" in shown
    assert "database still on: core" in shown
