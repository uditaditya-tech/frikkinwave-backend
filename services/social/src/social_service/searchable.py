"""Everything Search should find, for rebuilding its index."""

from uuid import UUID

from frikkinwave.events.v1.metadata_pb2 import EventMetadata
from frikkinwave.jobs.v1.search_reindex_pb2 import SearchReindexJob
from frikkinwave_service.database import Connection, fetch_all

from social_service.posts import as_published, images_of


async def page(conn: Connection, after: UUID, limit: int) -> list[SearchReindexJob]:
    """Posts have no version, so the time decides which copy is newer. A post that is
    being deleted right now can still be read here. 5 seconds less, and the deletion wins.
    """
    rows = await fetch_all(
        conn,
        """SELECT id, author_profile_id, caption, published_at,
                  clock_timestamp() - interval '5 seconds' AS read_at
           FROM posts
           WHERE id > %(after)s AND status = 'published' AND deleted_at IS NULL
           ORDER BY id LIMIT %(limit)s""",
        after=after,
        limit=limit,
    )
    images = await images_of(conn, *(row["id"] for row in rows))
    jobs = []
    for row in rows:
        job = SearchReindexJob(
            metadata=EventMetadata(aggregate_id=str(row["id"])),
            post=as_published(row, images[row["id"]]),
        )
        job.metadata.occurred_at.FromDatetime(row["read_at"])
        jobs.append(job)
    return jobs
