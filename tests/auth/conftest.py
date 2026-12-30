"""Auth on a real Postgres, with a stand-in for Google and a stand-in browser."""

import asyncio
import base64
import hashlib
import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, parse_qsl, urlsplit

import jwt
import pytest
from auth_service import api
from auth_service.__main__ import MIGRATIONS
from auth_service.keys import SigningKeys
from auth_service.settings import Settings
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from frikkinwave_service.database import Database
from frikkinwave_service.http import HttpServer
from frikkinwave_service.migrations import upgrade
from jwt.algorithms import ECAlgorithm, RSAAlgorithm

from tests import conftest
from tests.api import Contract
from tests.service.conftest import Reply, anyio_backend, ask, free_port, kafka

__all__ = ["anyio_backend", "kafka"]
CONTRACT = Contract("auth.yaml")
GOOGLE_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(scope="module", autouse=True)
def _tables(db: conftest.Database) -> None:
    upgrade(db.dsn, MIGRATIONS)


class FakeGoogle:
    """Behaves like Google's two endpoints, including the PKCE check."""

    def __init__(self) -> None:
        self.codes: dict[str, dict[str, Any]] = {}
        self.claims: dict[str, object] = {}  # changes to the next ID token
        self.key: object = GOOGLE_KEY
        self.app = FastAPI()
        self.app.post("/token")(self.token)
        self.app.get("/keys")(self.keys)

    def approve(self, address: str, sub: str, email: str) -> tuple[str, str]:
        """The person clicks Allow. Returns what the browser carries back."""
        query = {key: value[0] for key, value in parse_qs(urlsplit(address).query).items()}
        assert query["code_challenge_method"] == "S256"
        code = uuid.uuid4().hex
        self.codes[code] = query | {"sub": sub, "email": email}
        return code, query["state"]

    async def token(self, request: Request) -> Response:
        form = dict(parse_qsl((await request.body()).decode()))
        query = self.codes.pop(form["code"], None)  # a code works once
        challenge = hashlib.sha256(form["code_verifier"].encode()).digest()
        if (
            query is None
            or base64.urlsafe_b64encode(challenge).rstrip(b"=").decode() != query["code_challenge"]
            or form["client_secret"] != "google-secret"  # noqa: S105 - made up
            or form["redirect_uri"] != query["redirect_uri"]
        ):
            return JSONResponse({"error": "invalid_grant"}, 400)
        now = datetime.now(UTC)
        claims = {
            "iss": "https://accounts.google.com",
            "aud": query["client_id"],
            "sub": query["sub"],
            "email": query["email"],
            "email_verified": True,
            "nonce": query["nonce"],
            "iat": now,
            "exp": now + timedelta(hours=1),
        } | self.claims
        signed = jwt.encode(claims, self.key, "RS256", {"kid": "g1"})  # type: ignore[arg-type]
        return JSONResponse({"id_token": signed})

    async def keys(self) -> dict[str, list[dict[str, Any]]]:
        public = RSAAlgorithm.to_jwk(GOOGLE_KEY.public_key(), as_dict=True)
        return {"keys": [public | {"kid": "g1", "alg": "RS256", "use": "sig"}]}


def new_keys(*names: str, signing: str) -> str:
    keys = [
        ECAlgorithm.to_jwk(ec.generate_private_key(ec.SECP256R1()), as_dict=True) | {"kid": name}
        for name in names
    ]
    return json.dumps({"signing": signing, "keys": keys})


class Browser:
    """Keeps cookies by name, and checks every answer against the contract."""

    def __init__(self, port: int, google: FakeGoogle) -> None:
        self.port = port
        self.google = google
        self.cookies: dict[str, str] = {}
        self.attributes: dict[str, dict[str, str]] = {}

    async def ask(
        self, method: str, path: str, *, csrf: bool = True, headers: dict[str, str] | None = None
    ) -> Reply:
        sent = dict(headers or {})
        if self.cookies:
            sent["Cookie"] = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
        if method != "GET" and csrf and "csrf_token" in self.cookies:
            sent.setdefault("X-CSRF-Token", self.cookies["csrf_token"])
        reply = await ask(self.port, path, method=method, headers=sent)
        for line in reply.set_cookies:
            for name, morsel in SimpleCookie(line).items():
                self.attributes[name] = {k: str(v) for k, v in morsel.items() if v}
                if morsel["max-age"] == "0":
                    self.cookies.pop(name, None)
                else:
                    self.cookies[name] = morsel.value
        CONTRACT.check(method, path, reply.status, reply.text)
        return reply

    async def start(self, return_to: str = "/feed") -> str:
        reply = await self.ask("GET", f"/v1/auth/google/start?return_to={return_to}")
        return reply.headers["location"]

    async def sign_in(self, sub: str, email: str = "a@example.com", back: str = "/feed") -> str:
        """Returns where the browser ends up."""
        code, state = self.google.approve(await self.start(back), sub, email)
        reply = await self.ask("GET", f"/v1/auth/google/callback?state={state}&code={code}")
        return reply.headers["location"]

    def copy(self) -> "Browser":
        other = Browser(self.port, self.google)
        other.cookies = dict(self.cookies)
        return other


@pytest.fixture
def google() -> FakeGoogle:
    return FakeGoogle()


@pytest.fixture(scope="session")
def key_file(tmp_path_factory: pytest.TempPathFactory) -> Path:
    file = tmp_path_factory.mktemp("keys") / "signing-keys.json"
    file.write_text(new_keys("k1", signing="k1"))
    return file


@pytest.fixture
async def service(
    db: conftest.Database, google: FakeGoogle, key_file: Path
) -> AsyncIterator[Browser]:
    """A fresh browser pointed at a running Auth."""
    port, google_port, stop = free_port(), free_port(), asyncio.Event()
    settings = Settings(
        database_url=db.dsn,
        kafka_bootstrap="",
        issuer="https://auth.test",
        audience="frikkinwave",
        signing_keys_file=key_file,
        flow_key=Fernet.generate_key().decode(),
        public_url=f"http://127.0.0.1:{port}",
        web_url="https://web.test",
        cookie_domain="web.test",
        google_client_id="google-client",
        google_client_secret="google-secret",  # noqa: S106 - made up
        google_authorize_url="https://accounts.google.test/auth",
        google_token_url=f"http://127.0.0.1:{google_port}/token",
        google_keys_url=f"http://127.0.0.1:{google_port}/keys",
    )
    keys = SigningKeys.load(key_file, issuer=settings.issuer, audience=settings.audience)
    async with Database(db.dsn) as database:
        servers = [
            HttpServer(api.create(settings, database, keys), port=port, host="127.0.0.1"),
            HttpServer(google.app, port=google_port, host="127.0.0.1"),
        ]
        tasks = [asyncio.create_task(server.run(stop)) for server in servers]
        for server in servers:
            await server.started.wait()
        yield Browser(port, google)
        stop.set()
        await asyncio.gather(*tasks)
