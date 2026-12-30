import pytest

from scripts.changed_services import affected

SERVICES = ["profile", "auth", "outbox-relay"]


@pytest.mark.parametrize(
    ("changed", "expected"),
    [
        (["services/auth/src/auth_service/api.py"], ["auth"]),
        (["docs/PLAN.md", "tests/auth/test_sessions.py"], []),
        (["services/auth/x", "services/profile/y"], ["auth", "profile"]),
        (["libs/service/src/frikkinwave_service/rpc.py"], ["auth", "outbox-relay", "profile"]),
        (["uv.lock"], ["auth", "outbox-relay", "profile"]),
        (["services/auth-old/x"], []),
    ],
)
def test_only_affected_services_are_built(changed: list[str], expected: list[str]) -> None:
    assert affected(changed, SERVICES) == expected
