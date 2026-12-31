"""Create random secrets for local containers. Adds what is missing, changes nothing."""

import base64
import json
import os
import secrets
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric import ec
from jwt.algorithms import ECAlgorithm

ROOT = Path(__file__).parent.parent
SERVICES = [
    "auth",
    "profile",
    "social",
    "concert",
    "opportunity",
    "news",
    "feed",
    "chat",
    "notification",
]
PASSWORDS = [
    "POSTGRES_PASSWORD",
    "PGBOUNCER_PASSWORD",
    *(f"{s.upper()}_DB_PASSWORD" for s in SERVICES),
]

BY_HAND = [
    "GOOGLE_CLIENT_ID",
    "GOOGLE_CLIENT_SECRET",
    "R2_ENDPOINT",
    "R2_ACCESS_KEY_ID",
    "R2_SECRET_ACCESS_KEY",
    "R2_PUBLIC_URL",
    "R2_TEST_ACCESS_KEY_ID",
    "R2_TEST_SECRET_ACCESS_KEY",
    "R2_TEST_PUBLIC_URL",
    "GOOGLE_VISION_KEY",
    "OPENAI_API_KEY",
    "NEWSDATA_API_KEY",
]

# Fake user 1000000000000, so that `make test-stack` can decide about reports. Add your
# own user ID behind it, separated by a comma, to moderate locally.
TEST_MODERATOR = "7ed841c0-6203-5864-b4df-2991dde20b3d"


def main() -> None:
    wanted = {name: secrets.token_hex(16) for name in PASSWORDS}
    wanted["AUTH_FLOW_KEY"] = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode()
    # Filled in by hand. Without them everything runs except the real Google sign-in,
    # and uploads. The README says where each one comes from.
    wanted |= dict.fromkeys(BY_HAND, "")
    wanted["MODERATOR_USER_IDS"] = TEST_MODERATOR

    path = ROOT / ".env"
    if not path.exists():
        path.touch(mode=0o600)
        path.write_text("# Local containers only. Made by scripts/dev_env.py, never committed.\n")
    text = path.read_text()
    present = {line.partition("=")[0] for line in text.splitlines()}
    missing = {name: value for name, value in wanted.items() if name not in present}
    if missing:
        ending = "" if text.endswith("\n") else "\n"
        with path.open("a") as file:
            file.write(ending + "".join(f"{name}={value}\n" for name, value in missing.items()))
        print(f"Added {len(missing)} local settings to .env")

    # A folder only this user can open. The file itself is readable, because the
    # container that mounts it runs as somebody else.
    folder = ROOT / ".secrets"
    folder.mkdir(mode=0o700, exist_ok=True)
    keys = folder / "signing-keys.json"
    if not keys.exists():
        key = ECAlgorithm.to_jwk(ec.generate_private_key(ec.SECP256R1()), as_dict=True)
        content = {"signing": "local-1", "keys": [key | {"kid": "local-1"}]}
        descriptor = os.open(keys, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        with os.fdopen(descriptor, "w") as file:
            json.dump(content, file)
        print("Created a local signing key")


if __name__ == "__main__":
    main()
