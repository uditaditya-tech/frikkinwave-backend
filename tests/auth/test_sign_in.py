import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from auth_service.api import safe_path
from cryptography.hazmat.primitives.asymmetric import rsa
from frikkinwave.events.v1.auth_pb2 import AuthEvent

from tests.auth.conftest import Browser, FakeGoogle
from tests.conftest import Database

pytestmark = pytest.mark.anyio


def events(db: Database, user_id: object) -> list[AuthEvent]:
    rows = db.rows(
        "SELECT payload FROM outbox_events WHERE key = %s ORDER BY position", str(user_id)
    )
    return [AuthEvent.FromString(row[0]) for row in rows]


def kinds(db: Database, user_id: object) -> list[str | None]:
    return [event.WhichOneof("payload") for event in events(db, user_id)]


def user_of(db: Database, sub: str) -> uuid.UUID:
    found: uuid.UUID = db.value("SELECT user_id FROM identities WHERE provider_user_id = %s", sub)
    return found


async def test_a_new_person_signs_in(service: Browser, db: Database) -> None:
    assert await service.sign_in("new-person", "new@example.com") == "https://web.test/feed"
    user = user_of(db, "new-person")
    me = await service.ask("GET", "/v1/me")
    assert f'"{user}"' in me.text
    assert "new@example.com" in me.text
    assert me.headers["cache-control"] == "no-store"
    (registered,) = events(db, user)
    assert registered.user_registered.email == "new@example.com"
    assert registered.metadata.actor_user_id == str(user)

    flags = service.attributes
    assert all(flags[name]["secure"] for name in ("access_token", "refresh_token", "csrf_token"))
    assert flags["access_token"]["httponly"]
    assert flags["refresh_token"]["httponly"]
    assert (flags["refresh_token"]["samesite"], flags["refresh_token"]["path"]) == (
        "strict",
        "/v1/auth",
    )
    assert "httponly" not in flags["csrf_token"]  # the web app copies it
    assert flags["csrf_token"]["domain"] == "web.test"
    assert "oauth_flow" not in service.cookies


async def test_two_first_sign_ins_at_once_make_one_user(service: Browser, db: Database) -> None:
    for turn in range(10):
        browsers = [service.copy() for _ in range(4)]
        sub = f"twice-{turn}"
        ends = await asyncio.gather(*(browser.sign_in(sub) for browser in browsers))
        assert set(ends) == {"https://web.test/feed"}
        answers = {(await browser.ask("GET", "/v1/me")).text for browser in browsers}
        assert len(answers) == 1
        assert kinds(db, user_of(db, sub)) == ["user_registered"]
    assert (
        db.value("SELECT count(*) FROM users WHERE id NOT IN (SELECT user_id FROM identities)") == 0
    )


async def test_the_same_person_with_a_new_address_is_the_same_user(
    service: Browser, db: Database
) -> None:
    await service.sign_in("moved", "old@example.com")
    await service.sign_in("moved", "new@example.com")
    await service.sign_in("moved", "new@example.com")
    assert kinds(db, user_of(db, "moved")) == ["user_registered", "user_email_changed"]
    # An address says nothing about who somebody is.
    await service.sign_in("stranger", "new@example.com")
    assert user_of(db, "stranger") != user_of(db, "moved")


async def test_sign_in_only_finishes_in_the_browser_that_began_it(
    service: Browser, google: FakeGoogle
) -> None:
    code, state = google.approve(await service.start(), "victim", "v@example.com")
    stranger = Browser(service.port, google)
    back = f"/v1/auth/google/callback?state={state}&code={code}"
    expired = "https://web.test/sign-in?error=flow_expired"
    assert (await stranger.ask("GET", back)).headers["location"] == expired
    await stranger.start()  # a flow of its own does not help
    assert (await stranger.ask("GET", back)).headers["location"] == expired
    stranger.cookies = {"oauth_flow": "made up"}
    assert (await stranger.ask("GET", back)).headers["location"] == expired
    assert stranger.cookies == {}


async def test_cancelling_is_not_a_failure(service: Browser, google: FakeGoogle) -> None:
    _, state = google.approve(await service.start(), "x", "x@example.com")
    reply = await service.ask("GET", f"/v1/auth/google/callback?state={state}&error=access_denied")
    assert reply.headers["location"].endswith("error=cancelled")


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"aud": "another-app"}, "google_failed"),
        ({"iss": "https://evil.test"}, "google_failed"),
        ({"nonce": "from another sign-in"}, "google_failed"),
        ({"exp": datetime.now(UTC) - timedelta(minutes=1)}, "google_failed"),
        ({"email_verified": False}, "email_unverified"),
        ({"email_verified": "true"}, "email_unverified"),
    ],
)
async def test_a_wrong_answer_from_google_signs_nobody_in(
    service: Browser, google: FakeGoogle, db: Database, change: dict[str, object], code: str
) -> None:
    google.claims = change
    assert await service.sign_in("nobody") == f"https://web.test/sign-in?error={code}"
    assert service.cookies == {}
    assert db.rows("SELECT 1 FROM identities WHERE provider_user_id = 'nobody'") == []


async def test_an_id_token_signed_by_someone_else_is_refused(
    service: Browser, google: FakeGoogle
) -> None:
    google.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    assert (await service.sign_in("forged")).endswith("error=google_failed")


async def test_a_code_works_once(service: Browser, google: FakeGoogle) -> None:
    code, state = google.approve(await service.start(), "once", "o@example.com")
    flow = service.cookies["oauth_flow"]
    back = f"/v1/auth/google/callback?state={state}&code={code}"
    assert (await service.ask("GET", back)).headers["location"] == "https://web.test/feed"
    service.cookies["oauth_flow"] = flow
    assert (await service.ask("GET", back)).headers["location"].endswith("google_failed")


@pytest.mark.parametrize(
    "elsewhere",
    ["https://evil.test", "//evil.test", "/\\evil.test", "evil", "", "/\r\nX: y", "/" + "a" * 500],
)
def test_sign_in_never_leads_to_another_site(elsewhere: str) -> None:
    assert safe_path(elsewhere) == "/"


async def test_return_to_keeps_its_query(service: Browser) -> None:
    end = await service.sign_in("query", back="/bands/kabir%3Ftab%3Dmembers")
    assert end == "https://web.test/bands/kabir?tab=members"
