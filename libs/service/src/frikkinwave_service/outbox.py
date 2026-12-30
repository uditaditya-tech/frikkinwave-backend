"""Saving an event together with the change it announces (decision 0004)."""

import uuid
from typing import Protocol

from google.protobuf.message import Message
from psycopg.pq import TransactionStatus

from frikkinwave_service import tracing
from frikkinwave_service.database import Connection

# Kafka refuses messages over 1 MB. Found by the relay, one would block every
# later event, so it is refused here instead.
MAX_BYTES = 900_000


class Announcer(Protocol):
    async def __call__(
        self,
        conn: Connection,
        topic: str,
        message: Message,
        *,
        aggregate_id: str,
        aggregate_version: int = 0,
        key: str | None = None,
        actor_user_id: str = "",
    ) -> uuid.UUID: ...


def announcer(service: str) -> Announcer:
    """The announce function for one service, whose name goes on every event."""

    async def announce(
        conn: Connection,
        topic: str,
        message: Message,
        *,
        aggregate_id: str,
        aggregate_version: int = 0,
        key: str | None = None,
        actor_user_id: str = "",
    ) -> uuid.UUID:
        """Call it in the transaction that makes the change, holding the row lock
        on the thing that changed. That lock is what keeps its events in order.
        """
        if conn.info.transaction_status != TransactionStatus.INTRANS:
            raise RuntimeError("announce must run inside the change's transaction")
        kind = event_type(message)
        event_id = uuid.uuid4()
        filled = type(message)()
        filled.CopyFrom(message)
        metadata = filled.metadata  # type: ignore[attr-defined]
        metadata.event_id = str(event_id)
        metadata.occurred_at.GetCurrentTime()
        metadata.producer = service
        metadata.aggregate_id = aggregate_id
        metadata.aggregate_version = aggregate_version
        metadata.actor_user_id = actor_user_id
        metadata.traceparent = tracing.outgoing().get("traceparent", "")
        payload = filled.SerializeToString()
        if len(payload) > MAX_BYTES:
            raise ValueError("the event is too large for Kafka")
        await conn.execute(
            """INSERT INTO outbox_events (id, topic, key, type, payload)
               VALUES (%s, %s, %s, %s, %s)""",
            (event_id, topic, key or aggregate_id, kind, payload),
        )
        return event_id

    return announce


def event_type(message: Message) -> str:
    """The fact's name for an *.events message, or the message's name for a job."""
    if "payload" not in message.DESCRIPTOR.oneofs_by_name:
        return str(message.DESCRIPTOR.name)
    fact = message.WhichOneof("payload")
    if fact is None:
        raise ValueError("the event has no payload")
    return str(fact)
