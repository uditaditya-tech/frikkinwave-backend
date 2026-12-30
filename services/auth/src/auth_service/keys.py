"""Auth's private keys. Everyone else only ever sees the public halves.

The file comes from the secret store:

    {"signing": "key-2", "keys": [{"kid": "key-1", ...}, {"kid": "key-2", ...}]}

To change keys: add the new one, wait until every cache has it (10 minutes), name
it as signing, and remove the old one after its last token has expired (15 more).
"""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import jwt
from cryptography.hazmat.primitives.asymmetric.ec import SECP256R1, EllipticCurvePrivateKey
from jwt.algorithms import ECAlgorithm

from auth_service.sessions import Session

ACCESS_TOKEN_LIFE = timedelta(minutes=15)


class SigningKeys:
    def __init__(self, content: str, *, issuer: str, audience: str) -> None:
        found = json.loads(content)
        keys = {str(key["kid"]): jwt.PyJWK(key, "ES256").key for key in found["keys"]}
        for key in keys.values():
            if not isinstance(key, EllipticCurvePrivateKey) or not isinstance(key.curve, SECP256R1):
                raise ValueError("every signing key must be a private P-256 key")
        self._key_id = str(found["signing"])
        self._key: EllipticCurvePrivateKey = keys[self._key_id]
        self._issuer = issuer
        self._audience = audience
        self.published = {
            "keys": [
                ECAlgorithm.to_jwk(key.public_key(), as_dict=True)
                | {"kid": key_id, "alg": "ES256", "use": "sig"}
                for key_id, key in keys.items()
            ]
        }

    @staticmethod
    def load(file: Path, *, issuer: str, audience: str) -> "SigningKeys":
        return SigningKeys(file.read_text(), issuer=issuer, audience=audience)

    def access_token(self, session: Session, life: timedelta = ACCESS_TOKEN_LIFE) -> str:
        """Never outlives its session."""
        now = datetime.now(UTC)
        return jwt.encode(
            {
                "iss": self._issuer,
                "aud": self._audience,
                "sub": str(session.user_id),
                "sid": str(session.id),
                "iat": now,
                "exp": min(now + life, session.expires_at),
                "csrf": session.csrf_claim,
            },
            self._key,
            algorithm="ES256",
            headers={"kid": self._key_id},
        )
