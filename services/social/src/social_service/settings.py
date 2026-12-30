import os
from dataclasses import dataclass
from uuid import UUID


@dataclass(frozen=True, slots=True)
class Settings:
    database_url: str
    replica_url: str | None
    kafka_bootstrap: str
    issuer: str
    audience: str
    auth_keys_url: str
    profile_address: str
    moderators: frozenset[UUID]

    @staticmethod
    def from_environment() -> "Settings":
        env = os.environ
        return Settings(
            database_url=env["DATABASE_URL"],
            replica_url=env.get("REPLICA_DATABASE_URL") or None,
            kafka_bootstrap=env["KAFKA_BOOTSTRAP"],
            issuer=env["TOKEN_ISSUER"],
            audience=env["TOKEN_AUDIENCE"],
            auth_keys_url=env["AUTH_KEYS_URL"],
            profile_address=env["PROFILE_ADDRESS"],
            moderators=frozenset(
                UUID(one) for one in env.get("MODERATOR_USER_IDS", "").replace(",", " ").split()
            ),
        )
