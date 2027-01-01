"""The last file, because nothing is left after it."""

import json

from scripts.argo import Cluster
from tests.cluster.browser import run, until


def test_an_environment_goes_with_all_its_disks() -> None:
    """As `make cloud-down` removes it. At Google, a disk that stays behind costs money."""
    cluster = Cluster("kind-frikkinwave-check")
    disks = ["kubectl", "--context", cluster.context, "get", "pv", "-o", "json"]
    assert json.loads(run(*disks))["items"]
    cluster.remove("production", minutes=5)
    until("the disks are gone", lambda: not json.loads(run(*disks))["items"])
