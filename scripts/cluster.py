"""A throwaway Kubernetes cluster, to try the files in deploy/ before the cloud sees them.

    uv run python -m scripts.cluster up      create it and install everything
    uv run python -m scripts.cluster down    delete it

It needs kind, helm and kubectl, and the images that `make images` builds. Every command
names the cluster, so no other cluster on this machine can be touched by mistake.
"""

import argparse
import base64
import json
import os
import secrets
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import yaml
from cryptography.hazmat.primitives.asymmetric import ec
from jwt.algorithms import ECAlgorithm

ROOT = Path(__file__).parent.parent
DEPLOY = ROOT / "deploy"
NAME = "frikkinwave-check"
CONTEXT = f"kind-{NAME}"
NAMESPACE = "production"
DATABASES = {
    "core": ["auth", "profile", "social", "concert", "opportunity", "news"],
    "activity": ["feed", "chat", "notification"],
}
# A laptop has to run all of it, too.
AT_ONCE = 4


def run(*command: str, give: str | None = None) -> str:
    done = subprocess.run(
        command, cwd=ROOT, input=give, capture_output=True, text=True, check=False
    )
    if done.returncode:
        raise SystemExit(f"{' '.join(command[:6])} failed:\n{done.stderr[-3000:]}")
    return done.stdout


def kubectl(*command: str, give: str | None = None) -> str:
    return run("kubectl", "--context", CONTEXT, "-n", NAMESPACE, *command, give=give)


def read(path: Path) -> Any:
    return yaml.safe_load(path.read_text())


def install(
    name: str,
    chart: str,
    *layers: dict[str, Any] | Path,
    namespace: str = NAMESPACE,
    repo: str = "",
    version: str = "",
) -> None:
    """Later layers win. Waits until everything in it is ready."""
    started = time.monotonic()
    command = ["helm", "upgrade", "--install", name, chart, "--kube-context", CONTEXT]
    command += ["-n", namespace, "--create-namespace", "--wait", "--timeout", "6m"]
    command += ["--repo", repo] if repo else []
    command += ["--version", version] if version else []
    own: dict[str, Any] = {}
    for layer in layers:
        if isinstance(layer, Path):
            command += ["--values", str(layer)]
        else:
            own = layer  # given last, on standard input
    run(*command, "--values", "-", give=yaml.safe_dump(own))
    print(f"{name}: ready after {time.monotonic() - started:.0f} s", flush=True)


def made_up_secrets() -> list[dict[str, Any]]:
    """What Secret Manager holds in the cloud. R2 comes from the settings, if it is there."""
    passwords = {s: secrets.token_hex(16) for group in DATABASES.values() for s in group}
    key = ECAlgorithm.to_jwk(ec.generate_private_key(ec.SECP256R1()), as_dict=True)
    r2 = {n: os.environ.get(n, "") for n in ("R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY")}
    more: dict[str, dict[str, str]] = {
        "auth": {
            "FLOW_KEY": base64.urlsafe_b64encode(secrets.token_bytes(32)).decode(),
            "GOOGLE_CLIENT_ID": "",
            "GOOGLE_CLIENT_SECRET": "",
            "SIGNING_KEYS": json.dumps({"signing": "ci-1", "keys": [key | {"kid": "ci-1"}]}),
        },
        "profile": r2,
        "social": r2,
        "opportunity": r2,
        "media-worker": r2 | {"GOOGLE_VISION_KEY": ""},
        "news": {"NEWSDATA_KEY": "", "OPENAI_KEY": ""},
        "search": {"OPENAI_KEY": ""},
    }
    entries = {name: {"DB_PASSWORD": password} for name, password in passwords.items()}
    for name, values in more.items():
        entries[name] = entries.get(name, {}) | values
    for group, names in DATABASES.items():
        lines = [f'"{name}" "{passwords[name]}"\n' for name in names]
        entries[f"pgbouncer-{group}"] = {"userlist.txt": "".join(lines)}
    entries["postgres"] = {f"{s.upper()}_DB_PASSWORD": p for s, p in passwords.items()} | {
        "POSTGRES_PASSWORD": secrets.token_hex(16),
        "PGBOUNCER_PASSWORD": secrets.token_hex(16),
    }
    return [
        {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": name}, "stringData": values}
        for name, values in entries.items()
    ]


def up() -> None:
    environment = read(DEPLOY / "environments/ci.yaml")
    services = sorted(path.stem for path in (DEPLOY / "services").glob("*.yaml"))
    if NAME not in run("kind", "get", "clusters").split():
        run("kind", "create", "cluster", "--name", NAME, "--config", str(DEPLOY / "ci/kind.yaml"))
    images = [f"frikkinwave/{name}:latest" for name in [*services, "outbox-relay"]]
    run("kind", "load", "docker-image", "--name", NAME, *images)
    print("The cluster has our images", flush=True)

    operators = read(DEPLOY / "operators.yaml")["operators"]
    with ThreadPoolExecutor(AT_ONCE) as pool:
        for job in [
            pool.submit(
                install,
                name,
                one["chart"],
                one.get("values", {}),
                namespace=one["namespace"],
                repo=one.get("repo", ""),
                version=one["version"],
            )
            for name, one in operators.items()
        ]:
            job.result()

    made = {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": NAMESPACE}}
    run("kubectl", "--context", CONTEXT, "apply", "-f", "-", give=yaml.safe_dump(made))
    if "auth" not in kubectl("get", "secrets", "-o", "name").replace("secret/", "").split():
        kubectl("apply", "-f", "-", give=yaml.safe_dump_all(made_up_secrets()))
    init = {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": "postgres-init"},
        "data": {"init.sh": (ROOT / "tools/local/postgres/init.sh").read_text()},
    }
    kubectl("apply", "-f", "-", give=yaml.safe_dump(init))
    kubectl("apply", "-f", str(DEPLOY / "ci/postgres.yaml"))

    qdrant = read(DEPLOY / "qdrant.yaml")
    with ThreadPoolExecutor(AT_ONCE) as pool:
        jobs = [
            pool.submit(
                install,
                "data",
                str(DEPLOY / "charts/data"),
                ROOT / "contracts/kafka/topics.yaml",
                environment["data"],
            ),
            pool.submit(
                install,
                "qdrant",
                qdrant["chart"],
                qdrant["values"] | environment["qdrant"],
                repo=qdrant["repo"],
                version=qdrant["version"],
            ),
            pool.submit(install, "gateway", str(DEPLOY / "charts/gateway"), environment["gateway"]),
        ]
        for job in jobs:
            job.result()
    kubectl("wait", "--for=condition=Ready", "kafka/kafka", "--timeout=5m")
    kubectl("wait", "--for=condition=Ready", "kafkatopics", "--all", "--timeout=2m")
    kubectl("rollout", "status", "deployment/postgres-core", "--timeout=2m")
    kubectl("rollout", "status", "deployment/postgres-activity", "--timeout=2m")

    settings = environment["service"]
    settings["settings"]["r2"] = {
        "endpoint": os.environ.get("R2_ENDPOINT", ""),
        "privateBucket": os.environ.get("R2_PRIVATE_BUCKET", ""),
        "publicBucket": os.environ.get("R2_PUBLIC_BUCKET", ""),
    }
    settings["settings"]["mediaUrl"] = os.environ.get("R2_PUBLIC_URL", "")
    chart = str(DEPLOY / "charts/service")
    with ThreadPoolExecutor(AT_ONCE) as pool:
        for job in [
            pool.submit(install, name, chart, DEPLOY / f"services/{name}.yaml", settings)
            for name in services
        ]:
            job.result()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("what", choices=["up", "down"])
    if parser.parse_args().what == "up":
        up()
    else:
        run("kind", "delete", "cluster", "--name", NAME)


if __name__ == "__main__":
    main()
