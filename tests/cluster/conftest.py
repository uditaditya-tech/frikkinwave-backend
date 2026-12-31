"""A way in to the throwaway cluster, for as long as the tests run."""

import subprocess
import time
from collections.abc import Iterator

import pytest

from tests.cluster.browser import KUBECTL, call


@pytest.fixture(scope="session", autouse=True)
def gateway() -> Iterator[None]:
    forward = subprocess.Popen(  # noqa: S603
        [*KUBECTL, "-n", "envoy-gateway-system", "port-forward", "svc/api-gateway", "18100:80"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 30
        while True:
            try:
                call(None, "/v1/genres")
                break
            except OSError:
                assert time.monotonic() < deadline, "the gateway never answered"
                time.sleep(0.5)
        yield
    finally:
        forward.terminate()
        forward.wait()
