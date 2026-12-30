import os
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Settings:
    database_url: str
    kafka_bootstrap: str
    profile_address: str
    live_url: str
    web_url: str
    issuer: str
    audience: str
    auth_keys_url: str

    @staticmethod
    def from_environment() -> "Settings":
        env = os.environ
        return Settings(
            database_url=env["DATABASE_URL"],
            kafka_bootstrap=env["KAFKA_BOOTSTRAP"],
            profile_address=env["PROFILE_ADDRESS"],
            live_url=env["LIVE_URL"],
            web_url=env["WEB_URL"].rstrip("/"),
            issuer=env["TOKEN_ISSUER"],
            audience=env["TOKEN_AUDIENCE"],
            auth_keys_url=env["AUTH_KEYS_URL"],
        )
