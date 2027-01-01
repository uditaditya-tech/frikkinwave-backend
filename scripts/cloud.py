"""Switches everything on at Google Cloud, and off again.

    uv run python -m scripts.cloud up small       the US, one of everything
    uv run python -m scripts.cloud up full        both regions, with copies
    uv run python -m scripts.cloud up small --staging only     a rehearsal, no production
    uv run python -m scripts.cloud up small --staging too      staging first, then production
    uv run python -m scripts.cloud down

It costs money from the first minute, so Terraform shows what it will create and waits for
a "yes". Running a command again carries on where it stopped.

    up:    databases --> clusters --> Argo CD, which does the rest --> load balancer
    down:  load balancer --> wait for the last events --> backups --> clusters --> databases

What is needed first is in infra/README.md.
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import time
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Protocol

import yaml

from scripts.argo import DEPLOY, ROOT, Cluster, Values, run
from scripts.cloud_secrets import CONFIGURATION

PLACES = json.loads((ROOT / "infra/regions.json").read_text())
HOME = next(name for name, place in PLACES.items() if place["home"])
PRIMARIES = ("core", "activity")
KEPT = ROOT / ".secrets"
# From the services that Search listens to. The same as `make resend`.
RESEND = ("profile", "social", "concert", "opportunity", "news")
ENVIRONMENTS = {"no": ["production"], "only": ["staging"], "too": ["staging", "production"]}


class Google(Protocol):
    """Everything that leaves this Mac, so that the tests can pretend it."""

    def gcloud(self, *command: str) -> str: ...
    def terraform(self, part: str, *command: str) -> str: ...
    def set_admin_password(self, instance: str, password: str) -> None: ...
    def cluster(self, name: str) -> Cluster: ...
    def check(self) -> None: ...


def login_helper() -> dict[str, str]:
    """For kubectl, which asks a program next to gcloud who we are: where that program is,
    and that it must not take the login that happens to be active on this Mac.
    """
    beside = Path(shutil.which("gcloud") or "gcloud").resolve().parent
    if not (beside / "gke-gcloud-auth-plugin").exists():
        raise SystemExit("Missing: gcloud components install gke-gcloud-auth-plugin")
    path = f"{beside}{os.pathsep}{os.environ['PATH']}"
    return {"PATH": path, "CLOUDSDK_ACTIVE_CONFIG_NAME": CONFIGURATION}


class RealGoogle:
    def __init__(self, project: str) -> None:
        self._project = project

    def gcloud(self, *command: str) -> str:
        login = ["--configuration", CONFIGURATION, "--project", self._project]
        return run("gcloud", *login, *command)

    def _token(self) -> str:
        return self.gcloud("auth", "print-access-token").strip()

    def terraform(self, part: str, *command: str) -> str:
        found = re.search(r"^TERRAFORM := (\S+)", (ROOT / "Makefile").read_text(), re.M)
        if not found:
            raise SystemExit("The Makefile no longer names the version of Terraform.")
        docker = ["docker", "run", "--rm", "-v", f"{ROOT}:/repo", "-w", f"/repo/infra/{part}"]
        docker += ["-v", "frikkinwave-terraform:/plugins", "-e", "TF_PLUGIN_CACHE_DIR=/plugins"]
        # Names only: everybody on this machine can read the arguments of a program.
        docker += ["-e", "GOOGLE_OAUTH_ACCESS_TOKEN", "-e", "TF_VAR_project"]
        env = os.environ | {"GOOGLE_OAUTH_ACCESS_TOKEN": self._token()}
        image = found[1]
        bucket = f"-backend-config=bucket={self._project}-terraform"
        run(*docker, image, "init", "-input=false", "-lockfile=readonly", bucket, env=env)
        if command[0] == "output":
            return run(*docker, image, *command, env=env)
        # Shows its plan and asks, right here in the terminal.
        done = subprocess.run([*docker, "-it", image, *command], env=env, check=False)
        if done.returncode:
            raise SystemExit(f"Terraform did not finish {part}. Nothing after it was done.")
        return ""

    def check(self) -> None:
        """What would otherwise be missed only after the first hour is paid for."""
        login_helper()
        run("docker", "version")

    def set_admin_password(self, instance: str, password: str) -> None:
        address = f"https://sqladmin.googleapis.com/v1/projects/{self._project}/instances"
        request = urllib.request.Request(  # noqa: S310
            f"{address}/{instance}/users?name=postgres",
            json.dumps({"name": "postgres", "password": password}).encode(),
            {"Authorization": f"Bearer {self._token()}", "Content-Type": "application/json"},
            method="PUT",
        )
        with urllib.request.urlopen(request, timeout=60) as answer:  # noqa: S310
            answer.read()

    def cluster(self, name: str) -> Cluster:
        # A file of its own, so that no other tool on this Mac points to the cloud by mistake.
        KEPT.mkdir(mode=0o700, exist_ok=True)
        env = os.environ | login_helper() | {"KUBECONFIG": str(KEPT / f"kubeconfig-{name}")}
        zone = PLACES[name]["zone"]
        command = ["container", "clusters", "get-credentials", name, "--zone", zone]
        login = ["--configuration", CONFIGURATION, "--project", self._project]
        run("gcloud", *login, *command, "--dns-endpoint", env=env)
        return Cluster(f"gke_{self._project}_{zone}_{name}", env)


def merge(*parts: Values) -> dict[str, Any]:
    """Later parts win. What is inside a dictionary is merged, too."""
    whole: dict[str, Any] = {}
    for part in parts:
        for key, value in part.items():
            old = whole.get(key)
            both = isinstance(old, Mapping) and isinstance(value, Mapping)
            whole[key] = merge(old, value) if both else value  # type: ignore[arg-type]
    return whole


def environment_values(
    region: str,
    environment: str,
    facts: Mapping[str, Any],
    own: Values,
    *,
    project: str,
    grafana: bool,
) -> dict[str, Any]:
    """What is not in Git, because Terraform found it out or because it is ours alone."""
    replicas, inside = facts["replicas"], facts["inside"]
    primaries = {name: {"host": host, "port": 5432} for name, host in facts["databases"].items()}
    bouncers = {f"pgbouncer-{name}": one for name, one in primaries.items()}
    if environment == "production":
        bouncers |= {
            f"pgbouncer-{name}-replica": {
                "host": replicas[f"{name}-{region}"],
                "port": 5432,
                "users": f"pgbouncer-{name}",
            }
            for name in primaries
            if f"{name}-{region}" in replicas
        }
    group = json.dumps({"exposed_ports": {"80": {"name": f"gateway-{environment}"}}})
    values: dict[str, Any] = {
        "secrets": {"project": project},
        "gateway": {"service": {"annotations": {"cloud.google.com/neg": group}}},
        "service": {
            "image": {"registry": facts["images"]},
            "databases": primaries,
            "settings": {"modelAccess": {"googleAccount": facts["models_identity"]["email"]}},
        },
        "data": {"pgbouncer": {"instances": bouncers}},
    }
    if not grafana:
        values["service"]["settings"]["tracesTo"] = ""
    if inside and region == HOME and environment == "production":
        far = [place["pods"] for place in PLACES.values() if not place["home"]]
        values["service"] |= {"insideAddress": inside["auth"], "insideFrom": far}
        values["data"]["redis"] = {"insideAddress": inside["redis-live"], "insideFrom": far}
    elif inside and region != HOME:
        keys = f"http://{inside['auth']}:8000/.well-known/jwks.json"
        live = f"redis://{inside['redis-live']}:6379/0"
        values["service"]["settings"] |= {"authKeysUrl": keys, "liveUrl": live}
        values["gateway"]["keys"] = {"host": inside["auth"]}
    return merge(values, {"service": {"settings": own}})


def settings_of(environment: str, own: Values) -> dict[str, Any]:
    """Our settings for one environment. Staging must not share a place to store files."""
    common = {name: value for name, value in own.items() if name != "staging"}
    if environment != "staging":
        return common
    mine = merge(common, own.get("staging") or {})

    def places(one: Values) -> list[str | None]:
        r2 = one.get("r2") or {}
        return [r2.get("privateBucket"), r2.get("publicBucket"), one.get("mediaUrl")]

    shared = {*places(common)} & {*places(mine)}
    if shared or not all(places(mine)):
        raise SystemExit(
            f"Staging needs its own two buckets and mediaUrl in {KEPT / 'cloud.yaml'}."
            f" {DEPLOY / 'cloud.example.yaml'} shows how. Nothing was switched on."
        )
    return mine


def files(region: str, size: str, environment: str) -> list[str]:
    names = ["small"]
    if environment == "staging":
        names.append("staging")
    elif region != HOME:
        names.append(region)
    elif size == "full":
        names.append("full")
    return ["qdrant.yaml", *(f"environments/{name}.yaml" for name in names)]


def platform_values(region: str, project: str, *, grafana: bool) -> dict[str, Any]:
    server: dict[str, Any] = {"global": {"external_labels": {"region": region}}}
    if grafana:
        only = {"source_labels": ["__name__"], "regex": "kept:.*", "action": "keep"}
        url = "http://alloy.platform.svc:9999/api/v1/metrics/write"
        server["remoteWrite"] = [{"url": url, "write_relabel_configs": [only]}]
    return {
        "project": project,
        "without": [] if grafana else ["alloy"],
        "own": {"prometheus": {"server": server}},
    }


class Cloud:
    def __init__(
        self,
        google: Google,
        project: str,
        *,
        ask: Callable[[str], str] = input,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._google = google
        self._project = project
        self._ask = ask
        self._sleep = sleep

    # --- up

    def up(self, size: str, own: Values, *, staging: str = "no") -> None:
        environments = ENVIRONMENTS[staging]
        self._google.check()
        if size == "full" and "production" not in environments:
            raise SystemExit("Staging alone is always small. Nothing was switched on.")
        settings = {name: settings_of(name, own) for name in environments}
        print("The databases start (a few minutes)", flush=True)
        self._primaries("ALWAYS")
        password = json.loads(self._secret("databases-admin"))["PASSWORD"]
        for name in PRIMARIES:
            self._google.set_admin_password(name, password)

        print("Terraform: clusters and machines", flush=True)
        self._google.terraform("session", "apply", f"-var=size={size}")
        facts = self._outputs("foundation") | self._outputs("session")
        regions = sorted(facts["regions"], key=lambda name: name != HOME)
        grafana = self._has_grafana()
        clusters = {name: self._google.cluster(name) for name in regions}

        def platform(name: str) -> None:
            clusters[name].install_argo()
            values = platform_values(name, self._project, grafana=grafana)
            clusters[name].give("platform", "platform", ["operators.yaml"], values, revision="main")
            clusters[name].wait("platform", minutes=15)

        print(f"Argo CD and the platform: {', '.join(regions)}", flush=True)
        with ThreadPoolExecutor() as pool:
            list(pool.map(platform, regions))

        # Staging before production, so that a mistake shows there first. Production in the US
        # before Mumbai, which fetches the keys of Auth from there.
        wanted = [
            (name, environment)
            for environment in environments
            for name in (regions if environment == "production" else [HOME])
        ]
        for region, environment in wanted:
            print(f"{environment} in {region}", flush=True)
            clusters[region].namespace(environment)
            values = environment_values(
                region,
                environment,
                facts,
                settings[environment],
                project=self._project,
                grafana=grafana,
            )
            clusters[region].give(
                environment,
                "environment",
                files(region, size, environment),
                values,
                revision="main",
                releases=True,
            )
            clusters[region].wait(environment, minutes=20)
            if region == HOME:
                # Qdrant began empty. It is only a copy, and this makes it again.
                for service in RESEND:
                    job = f"resend-{service}-{int(time.time())}"
                    origin = f"--from=cronjob/{service}-resend"
                    clusters[region].kubectl("-n", environment, "create", "job", job, origin)

        print("Terraform: the load balancer", flush=True)
        for region, environment in wanted:
            self._wait_for_group(f"gateway-{environment}", PLACES[region]["zone"])
        live = [region for region, environment in wanted if environment == "production"]
        self._google.terraform("edge", "apply", *edge(live, staging="staging" in environments))
        print("On. Google switches it off at 1am in India, whatever happens.")

    # --- down

    def down(self) -> None:
        on = [one["name"] for one in self._list("container", "clusters", "list")]
        print("Terraform: the load balancer goes first, so nothing new comes in", flush=True)
        # Without a refresh: it would look for lists of pods that may be gone already.
        self._google.terraform("edge", "destroy", "-refresh=false", *edge([HOME], staging=False))

        clusters = {name: self._google.cluster(name) for name in on if name in PLACES}
        if HOME in clusters:
            there = set(clusters[HOME].kubectl("get", "namespaces", "-o", "name").split())
            # Staging's events are made up. They may go.
            if "namespace/production" in there:
                self._wait_for_events(clusters[HOME])
            print("Backups of both databases", flush=True)
            with ThreadPoolExecutor() as pool:
                list(pool.map(self._back_up, PRIMARIES))
        for cluster in clusters.values():
            # A disk or address that Kubernetes made would outlive its cluster, and cost.
            for environment in ("staging", "production"):
                cluster.kubectl(
                    *("-n", "argocd", "delete", "application", environment),
                    *("--ignore-not-found", "--timeout=10m"),
                )
                cluster.kubectl(
                    *("delete", "namespace", environment, "--ignore-not-found", "--timeout=10m")
                )

        print("Terraform: clusters, machines and copies", flush=True)
        self._google.terraform("session", "destroy", "-var=size=full")
        self._primaries("NEVER")
        for place in PLACES.values():
            for name in ("gateway-production", "gateway-staging"):
                if self._has_group(name, place["zone"]):
                    self._google.gcloud(
                        *("compute", "network-endpoint-groups", "delete", name),
                        *("--zone", place["zone"], "--quiet"),
                    )
        self.leftovers()

    def leftovers(self) -> None:
        """What still costs money. Some of it is made by Kubernetes, not by Terraform."""
        found = []
        for what in (
            ("container", "clusters"),
            ("compute", "instances"),
            ("compute", "disks"),
            ("compute", "forwarding-rules"),
        ):
            names = [one["name"] for one in self._list(*what, "list")]
            found += [f"{what[1]}: {name}" for name in names]
        for one in self._list("sql", "instances", "list"):
            if one["settings"]["activationPolicy"] != "NEVER" or one["name"] not in PRIMARIES:
                found.append(f"database still on: {one['name']}")
        if found:
            print("Still there, and paid for:\n" + "\n".join(f"  {one}" for one in found))
        else:
            print("Off. Only the disks of the two databases, images and backups are kept.")

    # --- small parts

    def _list(self, *command: str) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = json.loads(self._google.gcloud(*command, "--format=json"))
        return found

    def _outputs(self, part: str) -> dict[str, Any]:
        found = json.loads(self._google.terraform(part, "output", "-json"))
        return {name: one["value"] for name, one in found.items()}

    def _secret(self, box: str) -> str:
        return self._google.gcloud("secrets", "versions", "access", "latest", "--secret", box)

    def _has_grafana(self) -> bool:
        some = self._list("secrets", "versions", "list", "grafana", "--filter=state=enabled")
        if not some or not json.loads(self._secret("grafana")).get("GRAFANA_TOKEN"):
            print("No login of Grafana Cloud: metrics stay in the cluster, traces are not kept")
            return False
        return True

    def _primaries(self, policy: str) -> None:
        def switch(name: str) -> None:
            self._google.gcloud(
                *("sql", "instances", "patch", name),
                *(f"--activation-policy={policy}", "--quiet"),
            )

        with ThreadPoolExecutor() as pool:
            list(pool.map(switch, PRIMARIES))

    def _back_up(self, name: str) -> None:
        self._google.gcloud("sql", "backups", "create", "--instance", name)

    def _has_group(self, name: str, zone: str) -> bool:
        groups = self._list("compute", "network-endpoint-groups", "list", f"--filter=name={name}")
        return any(one["zone"].endswith(zone) for one in groups)

    def _wait_for_group(self, name: str, zone: str) -> None:
        for _ in range(60):
            if self._has_group(name, zone):
                return
            self._sleep(5)
        raise SystemExit(f"Google has no list of the gateway's pods: {name} in {zone}")

    def _wait_for_events(self, cluster: Cluster) -> None:
        """Kafka's disks go with the cluster, so everything in it has to be handled first."""
        print("Waiting until every event is handled", flush=True)
        quiet = 0
        for _ in range(60):
            quiet = quiet + 1 if waiting(cluster) == 0 else 0
            if quiet == 2:  # twice, because an answer may have made a new event
                return
            self._sleep(5)
        left = f"{waiting(cluster)} events are still waiting and would be lost. Go on? [y/N] "
        if self._ask(left).strip().lower() != "y":
            raise SystemExit("Stopped. The clusters are still on, and cost money.")


def edge(regions: Sequence[str], *, staging: bool) -> list[str]:
    return [f"-var=regions={json.dumps(list(regions))}", f"-var=staging={json.dumps(staging)}"]


def waiting(cluster: Cluster) -> int:
    """Events in Kafka that some consumer has not handled, and outboxes that are not empty."""
    outboxes = cluster.ask("count(outbox_oldest_unpublished_seconds > 0)")
    lines = cluster.kubectl(
        *("-n", "production", "exec", "kafka-brokers-0", "--"),
        # Its own small memory, or it could push the broker over the limit.
        *("env", "KAFKA_HEAP_OPTS=-Xmx96m", "bin/kafka-consumer-groups.sh"),
        *("--bootstrap-server", "localhost:9092", "--describe", "--all-groups"),
    ).splitlines()
    lag = 0
    for line in lines:
        # GROUP TOPIC PARTITION CURRENT-OFFSET LOG-END-OFFSET LAG ...
        _, _, partition, _, end, behind, *_ = [*line.split(), *[""] * 6]
        if partition.isdigit():
            lag += int(behind if behind.isdigit() else end)  # "-": nothing handled so far
    return lag + int(outboxes.get("", 0))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="what", required=True)
    up = commands.add_parser("up")
    up.add_argument("size", choices=["small", "full"])
    up.add_argument("--staging", choices=ENVIRONMENTS, default="no")
    commands.add_parser("down")
    commands.add_parser("leftovers", help="what still costs money")
    wanted = parser.parse_args()

    # Terraform wants it in this spelling.
    project = os.environ.get("TF_VAR_project")  # noqa: SIM112
    if not project:
        raise SystemExit("TF_VAR_project is missing. infra/README.md says how to begin.")
    cloud = Cloud(RealGoogle(project), project)
    if wanted.what == "up":
        settings = Path(KEPT / "cloud.yaml")
        if not settings.exists():
            raise SystemExit(f"{settings} is missing. {DEPLOY / 'cloud.example.yaml'} shows it.")
        cloud.up(wanted.size, yaml.safe_load(settings.read_text()), staging=wanted.staging)
    elif wanted.what == "down":
        cloud.down()
    else:
        cloud.leftovers()


if __name__ == "__main__":
    main()
