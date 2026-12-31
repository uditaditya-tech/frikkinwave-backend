"""Everything Search should find, for rebuilding its index."""

from uuid import UUID

from frikkinwave.events.v1.metadata_pb2 import EventMetadata
from frikkinwave.jobs.v1.search_reindex_pb2 import SearchReindexJob
from frikkinwave_service.database import Connection, fetch_all

from profile_service.events import snapshot


async def page(conn: Connection, after: UUID, limit: int) -> list[SearchReindexJob]:
    """Hidden ones too, because they may be shown again. Search marks them."""
    rows = await fetch_all(
        conn,
        """SELECT id, version, created_at FROM profiles
           WHERE id > %(after)s AND status <> 'deleted' ORDER BY id LIMIT %(limit)s""",
        after=after,
        limit=limit,
    )
    jobs = []
    for row in rows:
        # Read after the version. So it can only be newer than it says, never older.
        job = SearchReindexJob(
            metadata=EventMetadata(aggregate_id=str(row["id"]), aggregate_version=row["version"]),
            profile=await snapshot(conn, row["id"]),
        )
        job.metadata.occurred_at.FromDatetime(row["created_at"])
        jobs.append(job)
    return jobs
