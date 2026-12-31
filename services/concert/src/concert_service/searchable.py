"""Everything Search should find, for rebuilding its index."""

from uuid import UUID

from frikkinwave.events.v1.metadata_pb2 import EventMetadata
from frikkinwave.jobs.v1.search_reindex_pb2 import SearchReindexJob
from frikkinwave_service.database import Connection, fetch_all

from concert_service.concerts import snapshot


async def page(conn: Connection, after: UUID, limit: int) -> list[SearchReindexJob]:
    rows = await fetch_all(
        conn,
        """SELECT id, venue_id, title, description, starts_at, time_zone, version, created_at
           FROM concerts
           WHERE id > %(after)s AND status = 'scheduled' AND starts_at > now()
           ORDER BY id LIMIT %(limit)s""",
        after=after,
        limit=limit,
    )
    jobs = []
    for row in rows:
        job = SearchReindexJob(
            metadata=EventMetadata(aggregate_id=str(row["id"]), aggregate_version=row["version"]),
            concert=await snapshot(conn, row),
        )
        job.metadata.occurred_at.FromDatetime(row["created_at"])
        jobs.append(job)
    return jobs
