"""Locks on things that have no row here, such as another service's profile.

They end with the transaction. Always in the same order, so that two transactions
never wait for each other.
"""

from uuid import UUID

from frikkinwave_service.database import Connection


async def lock_shared(conn: Connection, *ids: UUID) -> None:
    """For writes. They do not wait for each other."""
    for one in sorted(set(ids)):
        await conn.execute(
            "SELECT pg_advisory_xact_lock_shared(hashtextextended(%s, 0))", (str(one),)
        )


async def lock_alone(conn: Connection, *ids: UUID) -> None:
    """For reactions. Waits for every write that has begun."""
    for one in sorted(set(ids)):
        await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (str(one),))
