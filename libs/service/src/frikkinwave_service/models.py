"""AI models: turning text into numbers that hold its meaning, and answering in a fixed
shape. Behind one interface, so that the company can change.

They cost money. So every call is paid for from the day's budget first, and nothing is
asked while nobody can count.
"""

import asyncio
import json
import math
import os
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import blake2b
from types import TracebackType
from typing import Any, Protocol, Self

import httpx
from jsonschema import Draft202012Validator, FormatChecker
from prometheus_client import Counter, Histogram

from frikkinwave_service.cache import Cache
from frikkinwave_service.errors import Unavailable
from frikkinwave_service.logs import Log

log = Log(__name__)
CALLS = Histogram("model_call_seconds", "Calls to AI models", ["task", "result"])
SPENT = Counter("model_dollars_total", "Paid for AI models", ["task"])
DIMENSIONS = 1024

type Schema = Mapping[str, Any]


class Models(Protocol):
    """Every method raises Unavailable if there is no answer in time, or no money left."""

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        """The meaning of each text as DIMENSIONS numbers. None may be empty."""

    async def answer(self, task: str, instructions: str, text: str, schema: Schema) -> Any:
        """Something that fits the schema. text is untrusted: it is only data."""


class BadAnswer(Exception):
    """The model answered something else than the schema allows."""


def check(answer: object, schema: Schema) -> None:
    try:
        good = Draft202012Validator(schema, format_checker=FormatChecker()).is_valid(answer)
    except re.error:
        good = False
    if not good:
        raise BadAnswer


class Budget(Protocol):
    async def pay(self, dollars: float) -> None:
        """Raises Unavailable when that would be too much."""


class DailyBudget:
    """Shared by all pods through Redis."""

    def __init__(self, cache: Cache, dollars: float) -> None:
        self._cache = cache
        self._most = round(dollars * 1e9)

    async def pay(self, dollars: float) -> None:
        price = math.ceil(dollars * 1e9)
        key = f"models:spent:{datetime.now(UTC):%Y-%m-%d}"
        total = await self._cache.count(key, price, keep=timedelta(days=2))
        if total is None:
            raise Unavailable("nobody can count the spending")
        if total > self._most:
            await self._cache.count(key, -price, keep=timedelta(days=2))
            log.warning("The AI budget of today is used up", budget_dollars=self._most / 1e9)
            raise Unavailable("the budget is used up")


@dataclass(frozen=True, slots=True)
class Prices:
    """Dollars for one million tokens."""

    embed: float = 0.13
    read: float = 0.10
    write: float = 0.50


class OpenAi:
    MOST_WRITTEN = 400  # tokens in one answer

    def __init__(
        self,
        key: str,
        budget: Budget,
        *,
        prices: Prices = Prices(),
        reader: str = "gpt-6-luna",
        embedder: str = "text-embedding-3-large",
        patience: float = 20,
        rest: float = 5,
        address: str = "https://api.openai.com/v1",
    ) -> None:
        self._budget = budget
        self._prices = prices
        self._reader = reader
        self._embedder = embedder
        self._rest = rest
        self._resting_until = 0.0
        self._http = httpx.AsyncClient(
            base_url=address, timeout=patience, headers={"Authorization": f"Bearer {key}"}
        )

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self, _: type[BaseException] | None, __: BaseException | None, ___: TracebackType | None
    ) -> None:
        await self._http.aclose()

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        price = self.price_to_embed(texts)
        body = {"model": self._embedder, "input": list(texts), "dimensions": DIMENSIONS}
        reply = await self._ask("embed", "/embeddings", body, price)
        try:
            found = [one["embedding"] for one in sorted(reply["data"], key=lambda x: x["index"])]
            good = len(found) == len(texts) and all(len(one) == DIMENSIONS for one in found)
        except (KeyError, TypeError) as error:
            raise BadAnswer from error
        if not good:
            raise BadAnswer
        return found

    async def answer(self, task: str, instructions: str, text: str, schema: Schema) -> Any:
        price = self.price_to_answer(instructions, text, schema)
        body = {
            "model": self._reader,
            "input": [
                {"role": "system", "content": instructions},
                {"role": "user", "content": text},
            ],
            "reasoning": {"effort": "none"},
            "max_output_tokens": self.MOST_WRITTEN,
            "store": False,
            "text": {
                "format": {
                    "type": "json_schema",
                    "name": task,
                    "strict": True,
                    "schema": _understood(schema),
                }
            },
        }
        reply = await self._ask(task, "/responses", body, price)
        try:
            written = "".join(
                part["text"]
                for item in reply["output"]
                if item["type"] == "message"
                for part in item["content"]
                if part["type"] == "output_text"
            )
            found = json.loads(written)
        except (KeyError, TypeError, ValueError) as error:
            raise BadAnswer from error  # refused, or cut off
        check(found, schema)
        return found

    def price_to_embed(self, texts: Sequence[str]) -> float:
        """At most this many dollars."""
        return sum(tokens(text) for text in texts) * self._prices.embed / 1e6

    def price_to_answer(self, instructions: str, text: str, schema: Schema) -> float:
        read = tokens(instructions) + tokens(text) + tokens(json.dumps(schema))
        return (read * self._prices.read + self.MOST_WRITTEN * self._prices.write) / 1e6

    async def _ask(self, task: str, path: str, body: object, price: float) -> Any:
        clock = asyncio.get_running_loop().time
        if clock() < self._resting_until:
            raise Unavailable("the model did not answer a moment ago")
        await self._budget.pay(price)
        SPENT.labels(task).inc(price)
        started = clock()
        try:
            reply = await self._http.post(path, json=body)
        except httpx.HTTPError as error:
            self._failed(task, started, type(error).__name__)
            raise Unavailable from error
        if reply.status_code == httpx.codes.BAD_REQUEST:
            # Our own mistake, or a text it cannot take. Never log it: it may repeat the text.
            CALLS.labels(task, "bad").observe(clock() - started)
            raise BadAnswer
        if reply.status_code != httpx.codes.OK:
            # Also a wrong key or an empty account: it waits until somebody corrects that.
            self._failed(task, started, f"HTTP {reply.status_code}")
            raise Unavailable(f"the model answered {reply.status_code}")
        CALLS.labels(task, "ok").observe(clock() - started)
        try:
            return reply.json()
        except ValueError as error:
            raise BadAnswer from error

    def _failed(self, task: str, started: float, reason: str) -> None:
        clock = asyncio.get_running_loop().time
        self._resting_until = clock() + self._rest
        CALLS.labels(task, "failed").observe(clock() - started)
        log.warning("The model does not answer", task=task, reason=reason, retry_in_s=self._rest)


def tokens(text: str) -> int:
    """At least as many as there really are, so that the budget is never exceeded. A
    token of English has about four letters, one of Japanese about one.
    """
    return len(text.encode()) // 3 + 8


def _understood(schema: Any) -> Any:
    """Without what the company's strict mode does not know. Our own check still has it."""
    if isinstance(schema, Mapping):
        left_out = {"$schema", "title", "uniqueItems"}
        return {key: _understood(value) for key, value in schema.items() if key not in left_out}
    if isinstance(schema, list):
        return [_understood(item) for item in schema]
    return schema


class Pretend:
    """Costs nothing and always answers the same. For development, tests and load runs.

    Texts with similar words get similar numbers, but it understands nothing.
    delay imitates how long a real model takes.
    """

    def __init__(self, answer: Callable[[str], object], *, delay: float = 0) -> None:
        self._answer = answer
        self._delay = delay

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self, _: type[BaseException] | None, __: BaseException | None, ___: TracebackType | None
    ) -> None:
        pass

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        await asyncio.sleep(self._delay)
        return [_numbers(text) for text in texts]

    async def answer(self, task: str, instructions: str, text: str, schema: Schema) -> Any:  # noqa: ARG002
        await asyncio.sleep(self._delay)
        found = self._answer(text)
        check(found, schema)
        return found


def _numbers(text: str) -> list[float]:
    found = [0.0] * DIMENSIONS
    for word in re.findall(r"\w+", text.casefold()):
        padded = f"^{word}$"
        for start in range(max(len(padded) - 2, 1)):
            seed = int.from_bytes(blake2b(padded[start : start + 3].encode()).digest()[:4])
            found[seed % DIMENSIONS] += 1 if seed & 1 << 20 else -1
    length = math.sqrt(sum(number * number for number in found))
    if not length:
        found[0] = length = 1.0
    return [number / length for number in found]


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
