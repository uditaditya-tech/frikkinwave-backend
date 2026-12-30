"""Connection pools for a service's own database."""

from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Any, LiteralString, Self

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

type Connection = AsyncConnection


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
        return self

    async def __aexit__(self, *_: object) -> None:
        await self._primary.close()
        await self._replica.close()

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
