"""One relay runs for each service that publishes events."""

import asyncio
import os
import sys

from frikkinwave_service import runtime
from frikkinwave_service.database import Database
from frikkinwave_service.kafka import Publisher
from frikkinwave_service.program import admin_port, program
from frikkinwave_service.relay import OutboxRelay


async def main() -> bool:
    async with (
        program(f"outbox-relay-{os.environ['SERVICE_NAME']}"),
        Database(os.environ["DATABASE_URL"], connections=2) as database,
    ):
        relay = OutboxRelay(database, Publisher(os.environ["KAFKA_BOOTSTRAP"]))
        # Nothing sends requests here, so there is nothing to drain.
        return await runtime.run(relay, admin_port=admin_port(), drain_delay=0)


if __name__ == "__main__":
    sys.exit(0 if asyncio.run(main()) else 1)
