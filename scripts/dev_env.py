"""Create .env with random passwords for local containers, unless it exists."""

import secrets
from pathlib import Path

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
NAMES = ["POSTGRES_PASSWORD", "PGBOUNCER_PASSWORD", *(f"{s.upper()}_DB_PASSWORD" for s in SERVICES)]


def main() -> None:
    path = Path(__file__).parent.parent / ".env"
    try:
        with path.open("x") as file:
            path.chmod(0o600)
            file.write("# Local containers only. Made by scripts/dev_env.py, never committed.\n")
            file.writelines(f"{name}={secrets.token_hex(16)}\n" for name in NAMES)
    except FileExistsError:
        return
    print("Created .env with random local passwords")


if __name__ == "__main__":
    main()
