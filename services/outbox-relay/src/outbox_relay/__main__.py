"""One relay runs for each service that publishes events."""

import asyncio
import os
import sys

from frikkinwave_service import logs, runtime, tracing
from frikkinwave_service.database import Database
from frikkinwave_service.kafka import Publisher
from frikkinwave_service.relay import OutboxRelay


async def main() -> bool:
    name = f"outbox-relay-{os.environ['SERVICE_NAME']}"
    logs.configure(name)
    provider = tracing.configure(
        name,
        endpoint=os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"),
        sample_ratio=float(os.environ.get("TRACE_SAMPLE_RATIO", "0.1")),
    )
    try:
        async with Database(os.environ["DATABASE_URL"], connections=2) as database:
            relay = OutboxRelay(database, Publisher(os.environ["KAFKA_BOOTSTRAP"]))
            return await runtime.run(
                relay,
                admin_port=int(os.environ.get("ADMIN_PORT", "9000")),
                drain_delay=0,  # nothing sends requests here
            )
    finally:
        await asyncio.to_thread(provider.shutdown)


if __name__ == "__main__":
    sys.exit(0 if asyncio.run(main()) else 1)
