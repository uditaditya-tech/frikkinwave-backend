import asyncio
import json
import subprocess
import sys
import uuid
from datetime import timedelta
from pathlib import Path

import pytest
from auth_service import accounts, fake_users, sessions
from auth_service.__main__ import MIGRATIONS
from auth_service.api import create
from auth_service.google import Person
from auth_service.keys import SigningKeys
from auth_service.sessions import NewSession
from auth_service.settings import Settings
from cryptography.fernet import Fernet
from frikkinwave.events.v1.moderation_pb2 import ModerationEvent, UserBanDecided, UserBanLifted
from frikkinwave_service import database as library
from frikkinwave_service.consumer import EventConsumer
from frikkinwave_service.kafka import Publisher
from frikkinwave_service.migrations import upgrade
from frikkinwave_service.outbox import announcer
from frikkinwave_service.relay import OutboxRelay
from frikkinwave_service.tokens import InvalidToken, KeySet, TokenVerifier

from tests.auth.conftest import CONTRACT, Browser, new_keys
from tests.auth.test_sign_in import kinds, user_of
from tests.conftest import Database
from tests.service.conftest import Kafka, until
from tests.service.test_events import running

pytestmark = pytest.mark.anyio


async def test_every_endpoint_in_the_contract_exists(db: Database) -> None:
    keys = SigningKeys(new_keys("a", signing="a"), issuer="i", audience="a")
    settings = Settings(
        "", "", "i", "a", Path(), Fernet.generate_key().decode(), "", "", None, "", "", "", "", ""
    )
    assert CONTRACT.missing_or_extra(create(settings, library.Database(db.dsn), keys)) == set()


async def test_refreshing_replaces_both_tokens(service: Browser) -> None:
    await service.sign_in("refresher")
    before = dict(service.cookies)
    await asyncio.sleep(1.1)  # tokens carry whole seconds
    assert (await service.ask("POST", "/v1/auth/refresh")).status == 204
    assert service.cookies["refresh_token"] != before["refresh_token"]
    assert service.cookies["access_token"] != before["access_token"]
    # It works without an access token, which is the usual reason to refresh.
    del service.cookies["access_token"]
    assert (await service.ask("POST", "/v1/auth/refresh")).status == 204
    assert (await service.ask("GET", "/v1/me")).status == 200


async def test_two_tabs_refreshing_at_once_both_stay_signed_in(service: Browser) -> None:
    await service.sign_in("two-tabs")
    for _ in range(15):
        tabs = [service.copy() for _ in range(3)]
        replies = await asyncio.gather(*(tab.ask("POST", "/v1/auth/refresh") for tab in tabs))
        assert [reply.status for reply in replies] == [204, 204, 204]
        replaced = [
            t for t in tabs if t.cookies["refresh_token"] != service.cookies["refresh_token"]
        ]
        assert len(replaced) == 1
        # Browsers share cookies between tabs, so everyone now has the new one.
        service.cookies = replaced[0].cookies


async def test_an_old_refresh_token_ends_the_session(service: Browser, db: Database) -> None:
    await service.sign_in("robbed")
    thief = service.copy()
    await service.ask("POST", "/v1/auth/refresh")
    await service.ask("POST", "/v1/auth/refresh")
    reply = await thief.ask("POST", "/v1/auth/refresh")
    assert (reply.status, reply.code) == (401, "session_ended")
    assert thief.cookies == {}
    assert (await service.ask("POST", "/v1/auth/refresh")).status == 401  # both must sign in

    # The token replaced last is tolerated, but only briefly.
    await service.sign_in("robbed")
    late = service.copy()
    await service.ask("POST", "/v1/auth/refresh")
    db.run("UPDATE sessions SET rotated_at = rotated_at - interval '31 seconds'")
    assert (await late.ask("POST", "/v1/auth/refresh")).status == 401


async def test_another_site_cannot_refresh_or_sign_out(service: Browser) -> None:
    await service.sign_in("target")
    for path in ("/v1/auth/refresh", "/v1/auth/logout", "/v1/auth/logout-all"):
        for headers in ({}, {"X-CSRF-Token": "guess"}):
            reply = await service.ask("POST", path, csrf=False, headers=headers)
            assert (reply.status, reply.code) == (403, "csrf_failed")
            assert reply.set_cookies == ()
    # A strict cookie is not sent from another site. That must not clear the others.
    outside = Browser(service.port, service.google)
    assert (await outside.ask("POST", "/v1/auth/refresh")).set_cookies == ()
    assert (await service.ask("POST", "/v1/auth/refresh")).status == 204


async def test_signing_out_ends_this_session_or_all(service: Browser) -> None:
    phone, laptop, tablet = service, service.copy(), service.copy()
    for browser in (phone, laptop, tablet):
        await browser.sign_in("many-devices")
    kept = phone.copy()
    for _ in range(2):  # repeating is harmless
        phone.cookies = dict(kept.cookies)
        assert (await phone.ask("POST", "/v1/auth/logout")).status == 204
        assert phone.cookies.keys() == {"recent_write"}  # which identifies nobody
    assert (await kept.ask("POST", "/v1/auth/refresh")).status == 401
    stolen = tablet.copy()
    assert (await laptop.ask("POST", "/v1/auth/logout-all")).status == 204
    assert (await stolen.ask("POST", "/v1/auth/refresh")).status == 401


async def test_an_expired_session_cannot_be_refreshed(service: Browser, db: Database) -> None:
    await service.sign_in("sleeper")
    db.run("UPDATE sessions SET expires_at = now() WHERE user_id = %s", user_of(db, "sleeper"))
    assert (await service.ask("POST", "/v1/auth/refresh")).status == 401


async def test_deleting_an_account(service: Browser, db: Database) -> None:
    await service.sign_in("leaver", "leaver@example.com")
    user = user_of(db, "leaver")
    other = service.copy()
    assert (await service.ask("DELETE", "/v1/me")).status == 202
    assert (await other.ask("DELETE", "/v1/me")).status == 202  # again, with a token still valid
    assert other.cookies.keys() == {"recent_write"}
    assert (await service.sign_in("leaver")).endswith("error=account_deleting")

    async with library.Database(db.dsn) as database:

        async def erase() -> int:
            async with database.transaction() as conn:
                return await accounts.erase_due(conn)

        assert await erase() == 0  # not before 30 days
        db.run(
            """UPDATE users SET deletion_requested_at = now() - interval '30 days 1 minute'
               WHERE id = %s""",
            user,
        )
        assert sum(await asyncio.gather(*(erase() for _ in range(5)))) == 1
    assert kinds(db, user) == ["user_registered", "user_deletion_requested", "user_erased"]
    assert db.rows("SELECT email, status FROM users WHERE id = %s", user) == [(None, "deleted")]
    assert db.rows("SELECT 1 FROM sessions WHERE user_id = %s", user) == []
    # The same Google account starts again as somebody new.
    await service.sign_in("leaver")
    assert user_of(db, "leaver") != user


async def test_a_ban_ends_sessions_and_can_be_lifted(
    service: Browser, db: Database, kafka: Kafka
) -> None:
    """The whole way: Social's outbox, Kafka, Auth's consumer and Auth's outbox."""
    await service.sign_in("troll")
    user = user_of(db, "troll")
    topic = kafka.topic()
    kafka.create(accounts.TOPIC)  # the relay waits for a topic that is missing
    announce = announcer("social")
    async with library.Database(db.dsn) as database:

        async def decide(event: ModerationEvent) -> None:
            async with database.transaction() as conn:
                await announce(conn, topic, event, aggregate_id=str(user))

        consumer = EventConsumer(
            f"auth-{topic}",
            {topic: ModerationEvent},
            accounts.moderate,
            database=database,
            bootstrap=kafka.bootstrap,
        )
        async with running(OutboxRelay(database, Publisher(kafka.bootstrap)), consumer):
            await decide(ModerationEvent(user_ban_decided=UserBanDecided(user_id=str(user))))
            await until(lambda: "user_banned" in kinds(db, user))
            assert (await service.ask("GET", "/v1/me")).status == 401
            assert (await service.copy().ask("POST", "/v1/auth/refresh")).status == 401
            assert (await service.sign_in("troll")).endswith("error=account_banned")
            await decide(ModerationEvent(user_ban_lifted=UserBanLifted(user_id=str(user))))
            await until(lambda: "user_unbanned" in kinds(db, user))
    assert (await service.sign_in("troll")) == "https://web.test/feed"


async def test_a_ban_never_misses_a_sign_in_at_the_same_moment(db: Database) -> None:
    """Sign-in is stopped halfway, where a ban would find no session to end yet."""
    person = Person("racer", "racer@example.com", email_verified=True)
    async with library.Database(db.dsn) as database:
        await accounts.sign_in(database, person)
        user = user_of(db, "racer")
        ban = ModerationEvent(user_ban_decided=UserBanDecided(user_id=str(user)))

        async def moderate() -> None:
            async with database.transaction() as conn:
                await accounts.moderate(conn, [ban])

        start, banning = sessions.start, []

        async def slow_start(conn: library.Connection, user_id: uuid.UUID) -> NewSession:
            banning.append(asyncio.create_task(moderate()))
            await asyncio.sleep(0.5)
            return await start(conn, user_id)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(sessions, "start", slow_start)
            await accounts.sign_in(database, person)
        await asyncio.gather(*banning)
    live = "SELECT count(*) FROM sessions WHERE user_id = %s AND revoked_at IS NULL"
    assert db.value(live, user) == 0
    assert kinds(db, user)[-1] == "user_banned"


async def test_a_new_signing_key_takes_over(service: Browser) -> None:
    published = json.loads((await service.ask("GET", "/.well-known/jwks.json")).text)
    assert all("d" not in key for key in published["keys"])  # never the private half

    both = SigningKeys(new_keys("old", "new", signing="new"), issuer="i", audience="a")
    assert [key["kid"] for key in both.published["keys"]] == ["old", "new"]


async def test_fake_users_get_working_tokens(
    service: Browser, db: Database, key_file: Path, tmp_path: Path
) -> None:
    keys = SigningKeys.load(key_file, issuer="https://auth.test", audience="frikkinwave")
    output = tmp_path / "tokens.jsonl"
    async with library.Database(db.dsn) as database:
        for _ in range(2):  # the second time adds nobody
            await fake_users.write_tokens(
                database, keys, first=5, count=3, life=timedelta(hours=2), output=output
            )
    assert db.value("SELECT count(*) FROM users WHERE is_synthetic") == 3
    assert output.stat().st_mode & 0o777 == 0o600
    lines = [json.loads(line) for line in output.read_text().splitlines()]
    assert [line["user_id"] for line in lines] == [
        str(fake_users.fake_user_id(n)) for n in (5, 6, 7)
    ]
    service.cookies = {name: lines[0][name] for name in ("access_token", "csrf_token")}
    assert lines[0]["user_id"] in (await service.ask("GET", "/v1/me")).text
    assert (await service.ask("POST", "/v1/auth/logout-all")).status == 204


async def test_other_services_accept_auths_tokens(service: Browser, db: Database) -> None:
    await service.sign_in("everywhere")
    address = f"http://127.0.0.1:{service.port}/.well-known/jwks.json"
    token = service.cookies["access_token"]
    verifier = TokenVerifier(KeySet(address), issuer="https://auth.test", audience="frikkinwave")
    user = await verifier.verify(token)
    assert user.id == user_of(db, "everywhere")
    assert user.csrf_matches(service.cookies["csrf_token"])
    other = TokenVerifier(KeySet(address), issuer="https://auth.test", audience="another")
    with pytest.raises(InvalidToken):
        await other.verify(token)


def test_two_pods_can_migrate_at_once(postgres: str) -> None:
    import psycopg

    with psycopg.connect(postgres, autocommit=True) as admin:
        admin.execute("DROP DATABASE IF EXISTS migrated_twice")
        admin.execute("CREATE DATABASE migrated_twice")
    address = postgres.rsplit("/", 1)[0] + "/migrated_twice"
    code = (
        "import sys, pathlib; from frikkinwave_service.migrations import upgrade; "
        "upgrade(sys.argv[1], pathlib.Path(sys.argv[2]))"
    )
    pods = [
        subprocess.Popen([sys.executable, "-c", code, address, str(MIGRATIONS)])  # noqa: S603
        for _ in range(4)
    ]
    assert [pod.wait(60) for pod in pods] == [0, 0, 0, 0]
    upgrade(address, MIGRATIONS)
