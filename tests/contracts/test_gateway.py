"""Every endpoint in the contracts is reachable at the one local address."""

import re

import yaml

from tests.api import SPECS
from tests.conftest import CONTRACTS

GATEWAY = CONTRACTS.parent / "tools/local/envoy/envoy.yaml"
SERVED_BY = {
    "feed.yaml": "feed-api",
    "moderation.yaml": "social",
    "notification.yaml": "live",
    "search.yaml": "search-api",
}
# Services fetch the keys from Auth directly.
INSIDE_ONLY = {"/.well-known/jwks.json"}


def routes() -> list[dict[str, dict[str, str]]]:
    listener = yaml.safe_load(GATEWAY.read_text())["static_resources"]["listeners"][0]
    manager = listener["filter_chains"][0]["filters"][0]["typed_config"]
    found: list[dict[str, dict[str, str]]] = manager["route_config"]["virtual_hosts"][0]["routes"]
    return found


def cluster(path: str) -> str | None:
    """The first match counts, as in Envoy."""
    for route in routes():
        match = route["match"]
        prefix = match.get("path_separated_prefix")
        if match.get("path") == path or (prefix and f"{path}/".startswith(f"{prefix}/")):
            return route["route"]["cluster"]
    return None


def test_every_endpoint_reaches_its_service() -> None:
    wrong = {}
    for name, spec in SPECS.items():
        service = SERVED_BY.get(name, name.removesuffix(".yaml"))
        for path in spec["paths"].keys() - INSIDE_ONLY:
            if (found := cluster(re.sub(r"\{\w+\}", "x", path))) != service:
                wrong[path] = found
    assert wrong == {}


def test_keys_and_metrics_stay_inside() -> None:
    assert [cluster(path) for path in (*INSIDE_ONLY, "/metrics", "/readyz")] == [None] * 3
