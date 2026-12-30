"""The cache on a server that hangs. A real Redis is used in tests/feed."""

import asyncio
from collections.abc import AsyncIterator
from datetime import timedelta

import pytest
from frikkinwave_service.cache import Cache

pytestmark = pytest.mark.anyio


@pytest.fixture
async def silent() -> AsyncIterator[int]:
    """Accepts connections and never answers."""

    async def hang(_: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await asyncio.sleep(60)
        finally:
            writer.close()

    server = await asyncio.start_server(hang, "127.0.0.1", 0)
    yield server.sockets[0].getsockname()[1]
    server.close()


async def test_a_cache_that_hangs_costs_one_short_wait(silent: int) -> None:
    async with Cache(f"redis://127.0.0.1:{silent}/0", patience=0.2, rest=60) as cache:
        async with asyncio.timeout(5):
            assert await cache.get("a") is None
        # From now on nobody waits, until it had time to recover.
        async with asyncio.timeout(0.1):
            assert await cache.get_many(["a", "b"]) == [None, None]
            await cache.put({"a": b"1"}, keep=timedelta(minutes=1))


async def test_without_an_address_there_is_no_cache() -> None:
    async with Cache("") as cache:
        await cache.put({"a": b"1"}, keep=timedelta(minutes=1))
        assert await cache.get("a") is None
