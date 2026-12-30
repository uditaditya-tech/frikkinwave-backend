import os
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class DecideSettings:
    database_url: str
    kafka_bootstrap: str
    live_url: str

    @staticmethod
    def from_environment() -> "DecideSettings":
        env = os.environ
        return DecideSettings(env["DATABASE_URL"], env["KAFKA_BOOTSTRAP"], env["LIVE_URL"])


@dataclass(frozen=True, slots=True)
class LiveSettings:
    database_url: str
    replica_url: str | None
    live_url: str
    issuer: str
    audience: str
    auth_keys_url: str

    @staticmethod
    def from_environment() -> "LiveSettings":
        env = os.environ
        return LiveSettings(
            database_url=env["DATABASE_URL"],
            replica_url=env.get("REPLICA_DATABASE_URL") or None,
            live_url=env["LIVE_URL"],
            issuer=env["TOKEN_ISSUER"],
            audience=env["TOKEN_AUDIENCE"],
            auth_keys_url=env["AUTH_KEYS_URL"],
        )
