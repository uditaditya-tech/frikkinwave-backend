"""Redis, for things that can be worked out again. It may lose anything at any time, and
when it is down, everything goes on without it, only slower.
"""

import asyncio
from collections.abc import Mapping, Sequence
from datetime import timedelta
from types import TracebackType
from typing import Self

from prometheus_client import Counter
from redis.asyncio import BlockingConnectionPool, Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.exceptions import RedisError

from frikkinwave_service.logs import Log

log = Log(__name__)
LOOKUPS = Counter("cache_lookups_total", "Cache reads by result", ["result"])


class Cache:
    """An empty address turns it off, which is an experiment."""

    def __init__(self, address: str, *, patience: float = 0.1, rest: float = 1.0) -> None:
        self._redis: Redis | None = None
        if address:
            # Under load, requests wait a moment for a connection instead of failing.
            pool = BlockingConnectionPool.from_url(
                address,
                max_connections=50,
                timeout=patience,
                socket_timeout=patience,
                socket_connect_timeout=patience,
                retry=Retry(NoBackoff(), 0),
            )
            self._redis = Redis.from_pool(pool)
        self._rest = rest
        self._resting_until = 0.0

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self, _: type[BaseException] | None, __: BaseException | None, ___: TracebackType | None
    ) -> None:
        if self._redis:
            await self._redis.aclose()

    async def get(self, key: str) -> bytes | None:
        return (await self.get_many([key]))[0]

    async def get_many(self, keys: Sequence[str]) -> list[bytes | None]:
        """In the same order. None for what is not there."""
        nothing: list[bytes | None] = [None] * len(keys)
        if not keys or not self._is_usable():
            return nothing
        assert self._redis is not None  # noqa: S101 - usable
        try:
            values = await self._redis.mget(keys)
        except (RedisError, OSError, TimeoutError) as error:
            self._give_it_a_rest(error)
            return nothing
        found = [value if isinstance(value, bytes) else None for value in values]
        hits = sum(value is not None for value in found)
        LOOKUPS.labels("hit").inc(hits)
        LOOKUPS.labels("miss").inc(len(found) - hits)
        return found

    async def put(self, values: Mapping[str, bytes], *, keep: timedelta) -> None:
        if not values or not self._is_usable():
            return
        assert self._redis is not None  # noqa: S101 - usable
        try:
            async with self._redis.pipeline(transaction=False) as pipe:
                for key, value in values.items():
                    pipe.set(key, value, ex=keep)
                await pipe.execute()
        except (RedisError, OSError, TimeoutError) as error:
            self._give_it_a_rest(error)

    async def count(self, key: str, by: int, *, keep: timedelta) -> int | None:
        """Adds to a number and returns the new total. None if nobody can count now."""
        if not self._is_usable():
            return None
        assert self._redis is not None  # noqa: S101 - usable
        try:
            async with self._redis.pipeline(transaction=True) as pipe:
                pipe.incrby(key, by)
                pipe.expire(key, keep, nx=True)
                total, _ = await pipe.execute()
        except (RedisError, OSError, TimeoutError) as error:
            self._give_it_a_rest(error)
            return None
        return int(total)

    def _is_usable(self) -> bool:
        return self._redis is not None and asyncio.get_running_loop().time() >= self._resting_until

    def _give_it_a_rest(self, error: Exception) -> None:
        """So that a Redis that hangs does not slow down every request."""
        self._resting_until = asyncio.get_running_loop().time() + self._rest
        LOOKUPS.labels("error").inc()
        log.warning("The cache does not answer", error, retry_in_s=self._rest)
