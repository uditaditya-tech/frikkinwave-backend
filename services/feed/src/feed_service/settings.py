import os
from dataclasses import dataclass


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
