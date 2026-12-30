"""Tokens signed here stand in for Auth, which is built in step 4."""

import asyncio
import base64
import hashlib
import hmac
import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from fastapi import FastAPI
from frikkinwave_service.errors import Unavailable
from frikkinwave_service.http import HttpServer
from frikkinwave_service.tokens import InvalidToken, KeySet, TokenVerifier, fetch
from jwt.algorithms import ECAlgorithm

from tests.service.conftest import free_port

pytestmark = pytest.mark.anyio
USER, SESSION = uuid.uuid4(), uuid.uuid4()
KEY = ec.generate_private_key(ec.SECP256R1())
CSRF = "from the cookie"


def csrf_hash(value: str = CSRF) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(value.encode()).digest()).rstrip(b"=").decode()


def token(key: object = KEY, *, kid: str = "k1", alg: str = "ES256", **changes: Any) -> str:
    now = datetime.now(UTC)
    claims = {
        "iss": "auth",
        "aud": "api",
        "sub": str(USER),
        "sid": str(SESSION),
        "iat": now,
        "exp": now + timedelta(minutes=15),
        "csrf": csrf_hash(),
    } | changes
    present = {name: value for name, value in claims.items() if value is not None}
    return jwt.encode(present, key, algorithm=alg, headers={"kid": kid})  # type: ignore[arg-type]


def signed_with_the_public_key() -> str:
    """As if it were a shared password. PyJWT refuses to do this, so made by hand."""
    public = KEY.public_key().public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
    body = token(None, alg="none").split(".")[1]
    head = base64.urlsafe_b64encode(b'{"alg":"HS256","kid":"k1"}').rstrip(b"=").decode()
    seal = hmac.digest(public, f"{head}.{body}".encode(), "sha256")
    return f"{head}.{body}." + base64.urlsafe_b64encode(seal).rstrip(b"=").decode()


class Auth:
    """Publishes keys, counts requests and can be switched off."""

    def __init__(self) -> None:
        self.keys = {"k1": KEY}
        self.asked = 0
        self.up = True

    def fetch(self, _url: str) -> bytes:
        self.asked += 1
        if not self.up:
            raise OSError
        return json.dumps(
            {
                "keys": [
                    json.loads(ECAlgorithm.to_jwk(key.public_key()))
                    | {"kid": kid, "alg": "ES256", "use": "sig"}
                    for kid, key in self.keys.items()
                ]
            }
        ).encode()


def verifier(auth: Auth, *, refresh_after: float = 600, at_most_every: float = 30) -> TokenVerifier:
    keys = KeySet(
        "http://auth/.well-known/jwks.json",
        fetch=auth.fetch,
        refresh_after=refresh_after,
        at_most_every=at_most_every,
    )
    return TokenVerifier(keys, issuer="auth", audience="api")


async def test_a_valid_token_names_the_user_and_asks_auth_once() -> None:
    auth = Auth()
    check = verifier(auth)
    for _ in range(20):
        user = await check.verify(token())
    assert (user.id, user.session_id) == (USER, SESSION)
    assert auth.asked == 1
    assert user.csrf_matches(CSRF)
    assert not any(user.csrf_matches(wrong) for wrong in (None, "", "guess", csrf_hash()))


@pytest.mark.parametrize(
    "bad",
    [
        token(exp=datetime.now(UTC) - timedelta(minutes=1)),
        token(iss="someone else"),
        token(aud="another api"),
        token(ec.generate_private_key(ec.SECP256R1())),  # wrongly signed
        token(kid="unknown"),
        token(sub="not an id"),
        *(
            token(KEY, kid="k1", alg="ES256", **{claim: None})
            for claim in ("exp", "sub", "sid", "csrf", "iss", "aud", "iat")
        ),
        signed_with_the_public_key(),
        token(None, alg="none"),
        token()[:-4] + "AAAA",
        "",
        "not.a.token",
    ],
)
async def test_every_other_token_is_refused(bad: str) -> None:
    with pytest.raises(InvalidToken):
        await verifier(Auth()).verify(bad)


async def test_a_new_signing_key_is_found_without_a_restart() -> None:
    auth, new = Auth(), ec.generate_private_key(ec.SECP256R1())
    check = verifier(auth, at_most_every=0)
    await check.verify(token())
    auth.keys["k2"] = new
    assert (await check.verify(token(new, kid="k2"))).id == USER


async def test_made_up_key_names_do_not_flood_auth() -> None:
    auth = Auth()
    check = verifier(auth)
    for number in range(50):
        with pytest.raises(InvalidToken):
            await check.verify(token(kid=f"made-up-{number}"))
    assert auth.asked == 1


async def test_known_keys_keep_working_while_auth_is_down() -> None:
    auth = Auth()
    check = verifier(auth, refresh_after=0, at_most_every=0)
    await check.verify(token())
    auth.up = False
    assert (await check.verify(token())).id == USER
    with pytest.raises(Unavailable):
        await verifier(auth).verify(token())  # a new pod, which has never had a key


async def test_keys_are_fetched_over_the_network() -> None:
    port, stop, app = free_port(), asyncio.Event(), FastAPI()

    @app.get("/keys")
    async def keys() -> object:
        return json.loads(Auth().fetch(""))

    server = HttpServer(app, port=port, host="127.0.0.1")
    running = asyncio.create_task(server.run(stop))
    await server.started.wait()
    check = TokenVerifier(KeySet(f"http://127.0.0.1:{port}/keys"), issuer="auth", audience="api")
    assert (await check.verify(token())).id == USER
    stop.set()
    await running
    with pytest.raises(ValueError, match="http"):
        fetch("file:///etc/passwd")
