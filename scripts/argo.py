"""Puts Argo CD into a cluster and tells it what the cluster has to become.

From then on Argo CD reads this repository at GitHub and does the rest by itself. Used for
the throwaway cluster of the checks (cluster.py) and for the cloud (cloud.py).
"""

import json
import subprocess
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import quote

import yaml

ROOT = Path(__file__).parent.parent
DEPLOY = ROOT / "deploy"
REPOSITORY = "https://github.com/uditaditya-tech/frikkinwave-backend.git"

type Values = Mapping[str, Any]


def run(*command: str, give: str | None = None, env: Mapping[str, str] | None = None) -> str:
    done = subprocess.run(
        command, cwd=ROOT, input=give, capture_output=True, text=True, check=False, env=env
    )
    if done.returncode:
        raise SystemExit(f"{' '.join(command[:7])} failed:\n{done.stderr[-3000:]}")
    return done.stdout


def read(path: str) -> Any:
    return yaml.safe_load((DEPLOY / path).read_text())


def belongs(application: Values, name: str) -> bool:
    """The application itself, or one that it made."""
    about = application["metadata"]
    made_by = about.get("annotations", {}).get("argocd.argoproj.io/tracking-id", "")
    return bool(about["name"] == name or made_by.startswith(f"{name}:"))


def as_wanted(application: Values) -> bool:
    """Looked at since its last change, equal to Git, and healthy."""
    status = application.get("status", {})
    sync, spec = status.get("sync", {}), application["spec"]
    return bool(
        sync.get("status") == "Synced"
        and status.get("health", {}).get("status") == "Healthy"
        and sync.get("comparedTo", {}).get("source") == spec["source"]
    )


class Cluster:
    """Every command names the cluster, so no other one can be touched by mistake."""

    def __init__(self, context: str, env: Mapping[str, str] | None = None) -> None:
        self.context = context
        self._env = env

    def kubectl(self, *command: str, give: str | None = None) -> str:
        return run("kubectl", "--context", self.context, *command, give=give, env=self._env)

    def apply(self, *things: Values) -> None:
        self.kubectl("apply", "-f", "-", give=yaml.safe_dump_all(things))

    def ask(self, query: str) -> dict[str, float]:
        """Asks its Prometheus. {"a,b": 1.0}: the values of the labels, and the number."""
        service = "/api/v1/namespaces/platform/services/prometheus-server:80/proxy"
        path = f"{service}/api/v1/query?query={quote(query, safe='')}"
        found = json.loads(self.kubectl("get", "--raw", path))["data"]["result"]
        return {",".join(one["metric"].values()): float(one["value"][1]) for one in found}

    def namespace(self, name: str) -> None:
        self.apply({"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": name}})

    def install_argo(self) -> None:
        argo = read("argocd.yaml")
        command = ["helm", "upgrade", "--install", "argocd", argo["chart"]]
        command += ["--repo", argo["repo"], "--version", argo["version"]]
        command += ["--kube-context", self.context, "-n", "argocd", "--create-namespace"]
        command += ["--wait", "--timeout", "6m", "--values", "-"]
        run(*command, give=yaml.safe_dump(argo["values"]), env=self._env)

    def give(
        self,
        name: str,
        chart: str,
        files: Sequence[str],
        values: Values,
        *,
        revision: str = "",
    ) -> None:
        """The one application that contains the others. files are relative to deploy/.

        Without a revision, it follows its own folder on the branch `releases`, which is a copy
        of deploy/ and says which version runs (decision 0039). Argo CD refuses to read two
        branches of one repository for the same application, so everything is in that folder.
        """
        folder = "deploy" if revision else name
        if not revision:
            files = [*files, "release.yaml"]
        source: dict[str, Any] = {
            "repoURL": REPOSITORY,
            "targetRevision": revision or "releases",
            "path": f"{folder}/charts/{chart}",
            "helm": {
                "releaseName": name,
                "valueFiles": [f"../../{path}" for path in files],
                "valuesObject": values,
            },
        }
        self.apply(
            {
                "apiVersion": "argoproj.io/v1alpha1",
                "kind": "Application",
                "metadata": {
                    "name": name,
                    "namespace": "argocd",
                    "finalizers": ["resources-finalizer.argocd.argoproj.io"],
                },
                "spec": {
                    "source": source,
                    "project": "default",
                    "destination": {
                        "server": "https://kubernetes.default.svc",
                        "namespace": "argocd",
                    },
                    "syncPolicy": {
                        "automated": {"prune": True, "selfHeal": True},
                        "retry": {
                            "limit": 10,
                            "refresh": True,
                            "backoff": {"duration": "5s", "factor": 2},
                        },
                    },
                },
            }
        )

    def remove(self, name: str, minutes: int = 10) -> None:
        """An environment with its disks. One that Kubernetes made would outlive its cluster at
        Google, and cost.
        """
        end = ("--ignore-not-found", f"--timeout={minutes}m")
        self.kubectl("-n", "argocd", "delete", "application", name, *end)
        self.kubectl("delete", "namespace", name, *end)

    def wait(self, name: str, minutes: float) -> None:
        """Until the application and everything in it is as wanted. Says what is slow."""
        started, seen = time.monotonic(), set[str]()
        while True:
            found = json.loads(self.kubectl("-n", "argocd", "get", "applications", "-o", "json"))
            parts = [one for one in found["items"] if belongs(one, name)]
            ready = {one["metadata"]["name"] for one in parts if as_wanted(one)}
            for one in sorted(ready - seen):
                print(f"{one}: ready after {time.monotonic() - started:.0f} s", flush=True)
            seen |= ready
            if name in ready and len(ready) == len(parts):
                return
            if time.monotonic() - started > minutes * 60:
                raise SystemExit(self._why(parts, ready))
            time.sleep(3)

    @staticmethod
    def _why(applications: Sequence[Any], ready: set[str]) -> str:
        lines = ["Not ready in time:"]
        for one in applications:
            if one["metadata"]["name"] in ready:
                continue
            status = one.get("status", {})
            lines.append(f"- {one['metadata']['name']}: {status.get('health', {})}")
            lines += [f"    {found['message'][:500]}" for found in status.get("conditions", [])]
            lines.append(f"    {status.get('operationState', {}).get('message', '')[:500]}")
            lines += [
                f"    {part['kind']} {part['name']}: {part['health'].get('message', '')[:300]}"
                for part in status.get("resources", [])
                if part.get("health", {}).get("status") not in (None, "Healthy")
            ]
        return "\n".join(lines)
