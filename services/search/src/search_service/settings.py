import os
from collections.abc import Callable
from dataclasses import dataclass

from frikkinwave_service.cache import Cache
from frikkinwave_service.models import DailyBudget, OpenAi, Pretend


@dataclass(frozen=True, slots=True)
class ModelSettings:
    """pretend costs nothing and understands nothing. openai needs a key."""

    name: str
    key: str
    dollars_a_day: float
    delay: float  # of the pretended one

    @staticmethod
    def from_environment() -> "ModelSettings":
        env = os.environ
        name, key = env.get("MODELS", "pretend"), env.get("OPENAI_KEY", "")
        if name not in {"pretend", "openai"} or (name == "openai" and not key):
            raise ValueError("MODELS must be pretend, or openai together with OPENAI_KEY")
        return ModelSettings(
            name=name,
            key=key,
            dollars_a_day=float(env.get("MODEL_DOLLARS_A_DAY", "0.25")),
            delay=float(env.get("PRETEND_DELAY_MS", "0")) / 1000,
        )

    def open(self, cache: Cache, answer: Callable[[str], object]) -> OpenAi | Pretend:
        if self.name == "openai":
            return OpenAi(self.key, DailyBudget(cache, self.dollars_a_day))
        return Pretend(answer, delay=self.delay)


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
