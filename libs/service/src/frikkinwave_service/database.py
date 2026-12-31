"""Connection pools for a service's own database."""

import asyncio
from collections import Counter
from collections.abc import AsyncIterator, Iterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Any, LiteralString, Self
from weakref import WeakSet

import psycopg
from prometheus_client import REGISTRY, Gauge, Metric
from prometheus_client.core import GaugeMetricFamily
from prometheus_client.registry import Collector
from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool, PoolTimeout

type Connection = AsyncConnection
# A quiet primary sends nothing, and then the newest change is old without any lag.
LAG_QUERY = """
SELECT CASE WHEN pg_last_wal_receive_lsn() = pg_last_wal_replay_lsn() THEN 0
            ELSE extract(epoch FROM now() - pg_last_xact_replay_timestamp()) END
"""
LAG = Gauge("replica_lag_seconds", "How far the copy for reading is behind")


class Database:
    """Works through PgBouncer, which lends a connection for one transaction.

    So never rely on anything that outlives a transaction: SET, LISTEN,
    temporary tables or session advisory locks.
    """

    def __init__(
        self, primary: str, *, replica: str | None = None, connections: int = 10, wait: float = 2.0
    ) -> None:
        self._primary = self._pool(primary, connections, wait)
        self._replica = self._pool(replica, connections, wait) if replica else self._primary
        self._measuring: asyncio.Task[None] | None = None
        _POOLS.open.add(self)

    @staticmethod
    def _pool(address: str, connections: int, wait: float) -> AsyncConnectionPool:
        return AsyncConnectionPool(
            address,
            min_size=1,
            max_size=connections,
            timeout=wait,
            kwargs={"autocommit": True, "connect_timeout": 5},
            # One round trip each time, so a restarted database costs no request.
            check=AsyncConnectionPool.check_connection,
            open=False,
        )

    async def __aenter__(self) -> Self:
        # Does not wait: a service may start before its database does.
        await self._primary.open(wait=False)
        await self._replica.open(wait=False)
        if self._replica is not self._primary:
            self._measuring = asyncio.create_task(self._measure_lag())
        return self

    async def __aexit__(self, *_: object) -> None:
        if self._measuring:
            self._measuring.cancel()
        await self._primary.close()
        await self._replica.close()

    async def _measure_lag(self) -> None:
        while True:
            try:
                async with self._replica.connection() as conn:
                    row = await (await conn.execute(LAG_QUERY)).fetchone()
                LAG.set(float(row[0]) if row and row[0] is not None else 0)
            except (psycopg.Error, PoolTimeout):
                LAG.set(float("nan"))  # not known, which is not the same as no lag
            await asyncio.sleep(10)

    def connections(self) -> Iterator[tuple[str, str, int]]:
        """Which database, what for, and how many."""
        pools = {"primary": self._primary, "replica": self._replica}
        for name, pool in pools.items():
            if name == "replica" and pool is self._primary:
                continue
            now = pool.get_stats()
            idle = now.get("pool_available", 0)
            yield name, "used", now.get("pool_size", 0) - idle
            yield name, "idle", idle
            yield name, "waited_for", now.get("requests_waiting", 0)

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[Connection]:
        """Every write, and every read that must be up to date."""
        async with self._primary.connection() as conn, conn.transaction():
            yield conn

    @asynccontextmanager
    async def replica(self) -> AsyncIterator[Connection]:
        """Reads that may be a little old. Cannot write, even without a replica."""
        async with self._replica.connection() as conn, conn.transaction():
            await conn.execute("SET TRANSACTION READ ONLY")
            yield conn

    def reader(self, *, fresh: bool) -> AbstractAsyncContextManager[Connection]:
        """The nearest replica, unless this person has just changed something."""
        return self.transaction() if fresh else self.replica()


class _Pools(Collector):
    """Asks every pool when Prometheus does."""

    def __init__(self) -> None:
        self.open = WeakSet[Database]()

    def collect(self) -> Iterator[Metric]:
        found = GaugeMetricFamily(
            "database_connections", "To the database, by use", labels=["database", "state"]
        )
        total = Counter[tuple[str, str]]()
        for database in list(self.open):
            for name, state, count in database.connections():
                total[name, state] += count
        for labels, count in total.items():
            found.add_metric(labels, count)
        yield found


_POOLS = _Pools()
REGISTRY.register(_POOLS)


async def fetch_all(
    conn: Connection, query: LiteralString, **values: object
) -> list[dict[str, Any]]:
    """Rows as dictionaries. Values are named in the query, as %(name)s."""
    async with conn.cursor(row_factory=dict_row) as cursor:
        await cursor.execute(query, values)
        return await cursor.fetchall()


async def fetch_one(
    conn: Connection, query: LiteralString, **values: object
) -> dict[str, Any] | None:
    async with conn.cursor(row_factory=dict_row) as cursor:
        await cursor.execute(query, values)
        return await cursor.fetchone()
