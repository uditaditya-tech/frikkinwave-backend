"""Publishing to Kafka. For the outbox relay, dead letters, and workers that send on
results or further jobs without changing a database.

Services call outbox.announce instead (decision 0004).
"""

import asyncio
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field

from confluent_kafka import KafkaError, KafkaException, Message, Producer

from frikkinwave_service.errors import Unavailable

CLIENT_LOG = logging.getLogger("confluent_kafka")


@dataclass(frozen=True, slots=True)
class Record:
    topic: str
    key: bytes | None
    value: bytes | None
    headers: Mapping[str, bytes] = field(default_factory=dict)


type DeliveryReport = Callable[[KafkaError | None, Message], None]


class Publisher:
    def __init__(self, bootstrap: str, *, give_up_after: float = 10.0) -> None:
        self._give_up_after = give_up_after
        self._settings = {
            "bootstrap.servers": bootstrap,
            "acks": "all",
            # Retries cannot repeat or reorder messages.
            "enable.idempotence": True,
            # No message gives up on its own, or the one behind it could overtake
            # it. _publish gives up on all of them together instead.
            "delivery.timeout.ms": 0,
            "linger.ms": 5,
            "compression.type": "zstd",
        }
        self._producer: Producer | None = None

    async def publish(self, records: Sequence[Record]) -> None:
        """Returns once every record is safely stored. Otherwise raises Unavailable.

        After an error some records may be stored, so send all of them again.
        """
        await asyncio.to_thread(self._publish, records)

    def _publish(self, records: Sequence[Record]) -> None:
        # A producer that failed is thrown away: its place in the sequence is unknown.
        producer, self._producer = self._producer, None
        producer = producer or Producer(self._settings, logger=CLIENT_LOG)
        errors: list[KafkaError] = []

        def delivered(error: KafkaError | None, _message: Message) -> None:
            if error is not None:
                errors.append(error)

        try:
            for record in records:
                self._produce(producer, record, delivered)
            unsent = producer.flush(self._give_up_after)
        except KafkaException as error:
            producer.purge()
            raise Unavailable from error
        if errors or unsent:
            producer.purge()
            raise Unavailable from (KafkaException(errors[0]) if errors else None)
        self._producer = producer

    @staticmethod
    def _produce(producer: Producer, record: Record, delivered: DeliveryReport) -> None:
        while True:
            try:
                producer.produce(
                    record.topic,
                    key=record.key,
                    value=record.value,
                    headers=dict(record.headers),
                    on_delivery=delivered,
                )
            except BufferError:
                producer.poll(0.1)  # the local queue is full, so let some leave
            else:
                producer.poll(0)
                return
