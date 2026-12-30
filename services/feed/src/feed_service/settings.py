import os
from dataclasses import dataclass
from datetime import timedelta


@dataclass(frozen=True, slots=True)
class FillSettings:
    database_url: str
    kafka_bootstrap: str
    profile_address: str
    social_address: str
    # None: everything is copied, however many followers there are (decision 0010).
    follower_limit: int | None

    @staticmethod
    def from_environment() -> "FillSettings":
        env = os.environ
        limit = env["FOLLOWER_LIMIT"]
        return FillSettings(
            database_url=env["DATABASE_URL"],
            kafka_bootstrap=env["KAFKA_BOOTSTRAP"],
            profile_address=env["PROFILE_ADDRESS"],
            social_address=env["SOCIAL_ADDRESS"],
            follower_limit=None if limit == "unlimited" else int(limit),
        )


@dataclass(frozen=True, slots=True)
class ServeSettings:
    database_url: str
    replica_url: str | None
    cache_url: str  # empty: without a cache, which is an experiment
    issuer: str
    audience: str
    auth_keys_url: str
    profile_address: str
    social_address: str
    # How much newer something from the reader's country counts.
    country_boost: timedelta

    @staticmethod
    def from_environment() -> "ServeSettings":
        env = os.environ
        return ServeSettings(
            database_url=env["DATABASE_URL"],
            replica_url=env.get("REPLICA_DATABASE_URL") or None,
            cache_url=env["CACHE_URL"],
            issuer=env["TOKEN_ISSUER"],
            audience=env["TOKEN_AUDIENCE"],
            auth_keys_url=env["AUTH_KEYS_URL"],
            profile_address=env["PROFILE_ADDRESS"],
            social_address=env["SOCIAL_ADDRESS"],
            country_boost=timedelta(hours=float(env.get("COUNTRY_BOOST_HOURS", "12"))),
        )
