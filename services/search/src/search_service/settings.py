import os
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class ServeSettings:
    qdrant_url: str
    cache_url: str
    issuer: str
    audience: str
    auth_keys_url: str
    profile_address: str
    patience: float
    searches_a_day: int

    @staticmethod
    def from_environment() -> "ServeSettings":
        env = os.environ
        return ServeSettings(
            qdrant_url=env["QDRANT_URL"],
            cache_url=env["CACHE_URL"],
            issuer=env["TOKEN_ISSUER"],
            audience=env["TOKEN_AUDIENCE"],
            auth_keys_url=env["AUTH_KEYS_URL"],
            profile_address=env["PROFILE_ADDRESS"],
            patience=float(env.get("MODEL_PATIENCE_MS", "1500")) / 1000,
            searches_a_day=int(env.get("MODEL_SEARCHES_A_DAY", "500")),
        )


@dataclass(frozen=True, slots=True)
class IndexSettings:
    qdrant_url: str
    collection: str
    cache_url: str
    kafka_bootstrap: str
    profile_address: str

    @staticmethod
    def from_environment() -> "IndexSettings":
        env = os.environ
        return IndexSettings(
            qdrant_url=env["QDRANT_URL"],
            collection=env["COLLECTION"],
            cache_url=env["CACHE_URL"],
            kafka_bootstrap=env["KAFKA_BOOTSTRAP"],
            profile_address=env["PROFILE_ADDRESS"],
        )
