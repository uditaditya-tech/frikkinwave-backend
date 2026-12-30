"""Checks Auth's access tokens without calling Auth (decision 0006).

A valid token says who the user is and nothing about what they may do. Each
service decides that itself, on every request.
"""

import asyncio
import hashlib
import hmac
import json
import urllib.request
import uuid
from base64 import urlsafe_b64encode
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from time import monotonic

import jwt

from frikkinwave_service.errors import Unavailable
from frikkinwave_service.logs import Log

log = Log(__name__)
REQUIRED = ["iss", "aud", "sub", "sid", "iat", "exp", "csrf"]


class InvalidToken(Exception):
    pass


@dataclass(frozen=True, slots=True)
class User:
    id: uuid.UUID
    session_id: uuid.UUID
    csrf_hash: str
    # A connection that stays open must end here, or signing out would not end it.
    expires_at: datetime

    def csrf_matches(self, header: str | None) -> bool:
        """Another site can make the browser send cookies, but cannot read the
        csrf_token cookie to copy it into the header.
        """
        if not header:
            return False
        return hmac.compare_digest(csrf_claim(header).encode(), self.csrf_hash.encode())


def csrf_claim(csrf_token: str) -> str:
    """The csrf claim for a csrf_token cookie. Auth writes it, everyone checks it."""
    digest = hashlib.sha256(csrf_token.encode()).digest()
    return urlsafe_b64encode(digest).rstrip(b"=").decode()


def fetch(url: str) -> bytes:
    if not url.startswith(("http://", "https://")):
        raise ValueError("the key address must be http or https")
    with urllib.request.urlopen(url, timeout=3) as response:  # noqa: S310 - checked above
        content: bytes = response.read(100_000)
        return content


class KeySet:
    """Public keys fetched from an address, cached, and replaced when they change."""

    def __init__(
        self,
        url: str,
        *,
        refresh_after: float = 600,
        at_most_every: float = 30,
        fetch: Callable[[str], bytes] = fetch,
    ) -> None:
        self._url = url
        self._refresh_after = refresh_after
        self._at_most_every = at_most_every
        self._fetch = fetch
        self._keys: dict[str, jwt.PyJWK] = {}
        self._loaded_at = self._tried_at = float("-inf")
        self._loading = asyncio.Lock()

    async def key_for(self, token: str) -> jwt.PyJWK:
        try:
            key_id = jwt.get_unverified_header(token).get("kid")
        except jwt.InvalidTokenError as error:
            raise InvalidToken from error
        known = isinstance(key_id, str) and key_id in self._keys
        if not known or monotonic() - self._loaded_at > self._refresh_after:
            await self._refresh()
        if not self._keys:
            raise Unavailable  # never answered, so nobody can be checked
        if not isinstance(key_id, str) or key_id not in self._keys:
            raise InvalidToken
        return self._keys[key_id]

    async def _refresh(self) -> None:
        """Rate limited, or made-up key IDs would become requests to the other side."""
        async with self._loading:
            if monotonic() - self._tried_at < self._at_most_every:
                return
            self._tried_at = monotonic()
            try:
                found = json.loads(await asyncio.to_thread(self._fetch, self._url))
                keys = {str(key["kid"]): jwt.PyJWK(key) for key in found["keys"]}
            except Exception as error:
                log.warning("Could not fetch signing keys", error)
                return
            if keys:
                self._keys = keys
                self._loaded_at = monotonic()


class TokenVerifier:
    def __init__(self, keys: KeySet, *, issuer: str, audience: str) -> None:
        self._keys = keys
        self._issuer = issuer
        self._audience = audience

    async def verify(self, token: str) -> User:
        key = await self._keys.key_for(token)
        try:
            claims = jwt.decode(
                token,
                key,
                # Never the algorithm the token asks for, or a forger could pick.
                algorithms=["ES256"],
                issuer=self._issuer,
                audience=self._audience,
                leeway=5,
                options={"require": REQUIRED},
            )
            return User(
                uuid.UUID(claims["sub"]),
                uuid.UUID(claims["sid"]),
                str(claims["csrf"]),
                datetime.fromtimestamp(claims["exp"], UTC),
            )
        except (jwt.InvalidTokenError, ValueError, AttributeError) as error:
            raise InvalidToken from error
