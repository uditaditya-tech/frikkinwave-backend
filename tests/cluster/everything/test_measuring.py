"""The numbers of the dashboard, and those that scaling goes by."""

import json
import re

from scripts.argo import Cluster
from scripts.dashboard import queries
from tests.cluster.browser import PRODUCTION, run

CLUSTER = Cluster("kind-frikkinwave-check")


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
