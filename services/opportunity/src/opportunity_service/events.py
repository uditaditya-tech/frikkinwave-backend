"""Facts that Opportunity announces. Never a message, a link or a file."""

from uuid import UUID

from frikkinwave.events.v1.opportunity_pb2 import OpportunityEvent, OpportunityType
from frikkinwave.jobs.v1.media_deletions_pb2 import MediaDeletionJob
from frikkinwave_service.database import Connection
from frikkinwave_service.outbox import announcer

announce = announcer("opportunity")
TYPES = {
    "audition": OpportunityType.OPPORTUNITY_TYPE_AUDITION,
    "jam": OpportunityType.OPPORTUNITY_TYPE_JAM,
}


async def publish(
    conn: Connection, key: UUID, event: OpportunityEvent, user: UUID | None = None, version: int = 0
) -> None:
    """key is the opportunity, or the invite."""
    await announce(
        conn,
        "opportunity.events",
        event,
        aggregate_id=str(key),
        aggregate_version=version,
        actor_user_id=str(user) if user else "",
    )


async def delete_pdfs(conn: Connection, owner: UUID, keys: list[str]) -> None:
    if keys:
        job = MediaDeletionJob(pdf_keys=keys)
        await announce(conn, "media.deletions", job, aggregate_id=str(owner))
