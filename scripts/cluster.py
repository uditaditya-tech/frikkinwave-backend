"""A throwaway Kubernetes cluster, to try the files in deploy/ before the cloud sees them.

    uv run python -m scripts.cluster up              create it and install everything
    uv run python -m scripts.cluster up releases     or only what the tests of releases need
    uv run python -m scripts.cluster down            delete it

It needs kind, helm and kubectl, and the images that `make images` builds. Argo CD reads
the files from GitHub, as in the cloud, so the last commit has to be pushed.
"""

import argparse
import json
import os
import platform
import secrets
import time
from typing import Any

from scripts.argo import DEPLOY, Cluster, read, run
from scripts.cloud_secrets import FROM_OTHERS, SERVICES, ours

NAME = "frikkinwave-check"
# What to try, and the files in deploy/environments that say what belongs to it.
PARTS = {"everything": ["ci"], "releases": ["ci", "ci-releases"]}
# For Macs with their own chips. The cloud and GitHub have the other kind.
PLUGIN = "https://github.com/argoproj-labs/rollouts-plugin-trafficrouter-gatewayapi/releases/download/v0.18.0/gatewayapi-plugin-linux-arm64"
PLUGIN_SHA = "bf1a49a6bc052d4f1ad68b347bd0c365895f3d10cbe95b04f0ec015a558bf44a"


def made_up_secrets() -> list[dict[str, str]]:
    """What Secret Manager holds in the cloud. R2 comes from the settings, if it is there."""
    boxes = {"databases-admin": {"PASSWORD": secrets.token_hex(24)}}
    for service in SERVICES:
        made = {name: make() for name, make in ours(service).items()}
        # Only the test buckets are real. Everything else in the cluster is pretended.
        others = {
            name: os.environ.get(name, "") if name.startswith("R2_") else ""
            for name in FROM_OTHERS.get(service, [])
        }
        boxes[f"production-{service}"] = made | others
    return [{"key": key, "value": json.dumps(value)} for key, value in boxes.items()]


def own_values() -> dict[str, Any]:
    """What is not in the files: secrets, and the test buckets."""
    r2 = {
        "endpoint": os.environ.get("R2_ENDPOINT", ""),
        "privateBucket": os.environ.get("R2_PRIVATE_BUCKET", ""),
        "publicBucket": os.environ.get("R2_PUBLIC_BUCKET", ""),
    }
    media = os.environ.get("R2_PUBLIC_URL", "")
    return {
        "secrets": {"fake": made_up_secrets()},
        "service": {"settings": {"r2": r2, "mediaUrl": media}},
    }


def pushed_commit() -> str:
    # GitHub fetches only the commit itself, and no branches to look for it in.
    commit = os.environ.get("REVISION") or run("git", "rev-parse", "HEAD").strip()
    if not os.environ.get("REVISION") and not run("git", "branch", "-r", "--contains", commit):
        raise SystemExit("Push the last commit first: Argo CD reads it from GitHub.")
    return commit


def wait_for_databases(cluster: Cluster, seconds: float = 180) -> None:
    """A pod is ready without its database, so that an outage does not remove every pod. But
    here thirty programs start at once, and the first connection can take a while.
    """
    pods = json.loads(cluster.kubectl("-n", "production", "get", "pods", "-o", "json"))["items"]
    need = {
        pod["metadata"]["labels"]["app.kubernetes.io/name"]
        for pod in pods
        # Jobs come and go, and nobody measures them.
        if pod["metadata"]["ownerReferences"][0]["kind"] == "ReplicaSet"
        for one in pod["spec"]["containers"]
        if any(env["name"] == "DATABASE_URL" for env in one.get("env", []))
    }
    query = 'sum by (workload) (database_connections{namespace="production",state="idle"}) > 0'
    started = time.monotonic()
    while missing := need - set(cluster.ask(query)):
        if time.monotonic() - started > seconds:
            raise SystemExit(f"Without a connection to the database: {sorted(missing)}")
        time.sleep(2)
    print(f"{len(need)} programs have reached their database", flush=True)


def up(part: str) -> None:
    environment = [f"environments/{name}.yaml" for name in PARTS[part]]
    services = read(environment[-1]).get("services", SERVICES)
    commit = pushed_commit()
    if NAME not in run("kind", "get", "clusters").split():
        run("kind", "create", "cluster", "--name", NAME, "--config", str(DEPLOY / "ci/kind.yaml"))
    images = [f"frikkinwave/{name}:latest" for name in [*services, "outbox-relay"]]
    run("kind", "load", "docker-image", "--name", NAME, *images)
    print("The cluster has our images", flush=True)

    cluster = Cluster(f"kind-{NAME}")
    cluster.install_argo()
    print("Argo CD is running", flush=True)
    # Looks more often than in the cloud, so that a test does not wait for minutes.
    often = {"scrape_interval": "5s", "scrape_timeout": "4s", "evaluation_interval": "5s"}
    own: dict[str, Any] = {"prometheus": {"server": {"global": often}}}
    if platform.machine() == "arm64":
        plugin = {"name": "argoproj-labs/gatewayAPI", "location": PLUGIN, "sha256": PLUGIN_SHA}
        own["argo-rollouts"] = {"controller": {"trafficRouterPlugins": [plugin]}}
    cluster.give(
        "platform",
        "platform",
        ["operators.yaml"],
        {"own": own, "without": ["alloy"]},
        revision=commit,
    )
    cluster.wait("platform", minutes=8)

    cluster.namespace("production")
    cluster.kubectl("apply", "-n", "production", "-f", str(DEPLOY / "ci/postgres.yaml"))
    # A second run keeps the secrets of the first: the databases know them already.
    old = json.loads(cluster.kubectl("-n", "argocd", "get", "applications", "-o", "json"))["items"]
    values = own_values() | {"revision": commit}
    for one in old:
        if one["metadata"]["name"] == "production":
            values["secrets"] = one["spec"]["source"]["helm"]["valuesObject"]["secrets"]
    files = ["qdrant.yaml", *environment]
    cluster.give("production", "environment", files, values, revision=commit)
    cluster.wait("production", minutes=10)
    wait_for_databases(cluster)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("what", choices=["up", "down"])
    parser.add_argument("part", nargs="?", choices=PARTS, default="everything")
    asked = parser.parse_args()
    if asked.what == "up":
        up(asked.part)
    else:
        run("kind", "delete", "cluster", "--name", NAME)


if __name__ == "__main__":
    main()
