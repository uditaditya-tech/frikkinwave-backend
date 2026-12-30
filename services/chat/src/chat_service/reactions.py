"""What Chat does when a profile or a band's admins change."""

from collections.abc import Sequence
from uuid import UUID

from frikkinwave.common.v1.types_pb2 import ProfileStatus
from frikkinwave.events.v1.profile_pb2 import ProfileEvent
from frikkinwave_service.consumer import AfterCommit
from frikkinwave_service.database import Connection
from frikkinwave_service.live import Publisher
from frikkinwave_service.locks import lock_alone

from chat_service.sockets import close_all_of

TOPICS = {"profile.events": ProfileEvent}


class Reactions:
    def __init__(self, live: Publisher) -> None:
        self._live = live

    async def react(self, conn: Connection, events: Sequence[ProfileEvent]) -> AfterCommit:
        changed: set[str] = set()
        for event in events:
            kind = event.WhichOneof("payload")
            if kind == "band_admin_changed":
                changed.add(event.band_admin_changed.musician_user_id)
            elif (
                kind == "profile_status_changed"
                and event.profile_status_changed.status == ProfileStatus.PROFILE_STATUS_DELETED
            ):
                await _erase(conn, UUID(event.profile_status_changed.profile_id))

        async def close() -> None:
            """A removed admin has lost access already, because Profile is asked each time.
            This only tells their browser.
            """
            await self._live.publish(close_all_of(user) for user in changed)

        return close


async def _erase(conn: Connection, profile: UUID) -> None:
    """The text of everything it sent. The other side keeps its own messages."""
    await lock_alone(conn, profile)
    await conn.execute(
        "INSERT INTO deleted_profiles (profile_id) VALUES (%s) ON CONFLICT DO NOTHING", (profile,)
    )
    await conn.execute(
        """UPDATE messages SET body = '', deleted_at = now()
           WHERE conversation_id IN (SELECT id FROM conversations
                                     WHERE profile_low = %(id)s OR profile_high = %(id)s)
             AND sender_profile_id = %(id)s AND deleted_at IS NULL""",
        {"id": profile},
    )
