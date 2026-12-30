"""Google says who somebody is. Nothing else of Google's is used or kept."""

import asyncio
import base64
import hashlib
import hmac
import json
import secrets
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass

import jwt
from cryptography.fernet import Fernet, InvalidToken
from frikkinwave_service.errors import Unavailable
from frikkinwave_service.logs import Log
from frikkinwave_service.tokens import InvalidToken as UnknownKey
from frikkinwave_service.tokens import KeySet

from auth_service.settings import Settings

log = Log(__name__)
ISSUERS = ["https://accounts.google.com", "accounts.google.com"]
FLOW_LIFE = 600


class GoogleFailed(Exception):
    pass


@dataclass(frozen=True, slots=True)
class Person:
    sub: str
    email: str
    email_verified: bool


@dataclass(frozen=True, slots=True)
class Flow:
    """What this browser must bring back from Google, kept in its oauth_flow cookie."""

    state: str
    nonce: str
    verifier: str
    return_to: str

    @staticmethod
    def begin(return_to: str) -> "Flow":
        state, nonce, verifier = (secrets.token_urlsafe(32) for _ in range(3))
        return Flow(state, nonce, verifier, return_to)


class Google:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._redirect_uri = f"{settings.public_url}/v1/auth/google/callback"
        self._keys = KeySet(settings.google_keys_url)
        self._cipher = Fernet(settings.flow_key)

    @property
    def is_set_up(self) -> bool:
        return bool(self._settings.google_client_id and self._settings.google_client_secret)

    def seal(self, flow: Flow) -> str:
        return self._cipher.encrypt(json.dumps(asdict(flow)).encode()).decode()

    def open(self, cookie: str) -> Flow | None:
        try:
            return Flow(**json.loads(self._cipher.decrypt(cookie, ttl=FLOW_LIFE)))
        except InvalidToken:
            return None

    def address(self, flow: Flow) -> str:
        challenge = hashlib.sha256(flow.verifier.encode()).digest()
        query = {
            "client_id": self._settings.google_client_id,
            "redirect_uri": self._redirect_uri,
            "response_type": "code",
            "scope": "openid email",
            "state": flow.state,
            "nonce": flow.nonce,
            "code_challenge": base64.urlsafe_b64encode(challenge).rstrip(b"=").decode(),
            "code_challenge_method": "S256",
        }
        return f"{self._settings.google_authorize_url}?{urllib.parse.urlencode(query)}"

    async def person(self, code: str, flow: Flow) -> Person:
        try:
            token = await asyncio.to_thread(self._exchange, code, flow.verifier)
            return await self._verify(token, flow.nonce)
        except (
            OSError,  # includes every network and HTTP error
            KeyError,
            TypeError,
            ValueError,
            jwt.InvalidTokenError,
            Unavailable,
            UnknownKey,
        ) as error:
            log.warning("Google sign-in failed", error)
            raise GoogleFailed from error

    def _exchange(self, code: str, verifier: str) -> str:
        form = {
            "client_id": self._settings.google_client_id,
            "client_secret": self._settings.google_client_secret,
            "code": code,
            "code_verifier": verifier,
            "grant_type": "authorization_code",
            "redirect_uri": self._redirect_uri,
        }
        address = self._settings.google_token_url
        with urllib.request.urlopen(  # noqa: S310 - from our own settings
            address, urllib.parse.urlencode(form).encode(), timeout=5
        ) as answer:
            return str(json.loads(answer.read(100_000))["id_token"])

    async def _verify(self, token: str, nonce: str) -> Person:
        claims = jwt.decode(
            token,
            await self._keys.key_for(token),
            algorithms=["RS256"],
            audience=self._settings.google_client_id,
            issuer=ISSUERS,
            leeway=5,
            options={"require": ["iss", "aud", "sub", "iat", "exp", "nonce", "email"]},
        )
        # Ties this answer to the browser that asked.
        if not hmac.compare_digest(str(claims["nonce"]).encode(), nonce.encode()):
            raise jwt.InvalidTokenError
        return Person(
            str(claims["sub"]), str(claims["email"]), claims.get("email_verified") is True
        )
