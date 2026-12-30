"""python -m notification_service live | decide | migrate"""

import argparse
import asyncio
import os
import sys
from pathlib import Path

from frikkinwave_service import migrations, runtime
from frikkinwave_service.cleanup import repeat_hourly
from frikkinwave_service.consumer import EventConsumer
from frikkinwave_service.database import Database
from frikkinwave_service.http import HttpServer
from frikkinwave_service.live import Publisher
from frikkinwave_service.logs import Log
from frikkinwave_service.program import admin_port, program
from frikkinwave_service.tokens import KeySet, TokenVerifier

from notification_service import api
from notification_service.deciding import OTHERS, PROFILES, Decider
from notification_service.settings import DecideSettings, LiveSettings
from notification_service.streams import Streams
from notification_service.telling import CLEAN

log = Log("notification_service")
MIGRATIONS = Path(__file__).with_name("migrations")
# About 30 seconds in all. An event about a new profile can arrive before the profile's
# own event, through another topic.
ATTEMPTS = 10


class Cleaner:
    def __init__(self, database: Database) -> None:
        self.started = asyncio.Event()
        self._database = database

    async def run(self, stop: asyncio.Event) -> None:
        self.started.set()
        await repeat_hourly(self._database, CLEAN, stop)


async def live() -> bool:
    settings = LiveSettings.from_environment()
    async with (
        program("live"),
        Database(settings.database_url, replica=settings.replica_url) as database,
    ):
        verifier = TokenVerifier(
            KeySet(settings.auth_keys_url), issuer=settings.issuer, audience=settings.audience
        )
        streams = Streams(database, settings.live_url)
        return await runtime.run(
            streams,
            HttpServer(
                api.create(verifier, database, streams), port=int(os.environ.get("PORT", "8000"))
            ),
            admin_port=admin_port(),
        )


async def decide() -> bool:
    settings = DecideSettings.from_environment()
    async with (
        program("notify-worker"),
        Database(settings.database_url) as database,
        Publisher(settings.live_url) as publisher,
    ):
        decider = Decider(publisher)
        return await runtime.run(
            *(
                EventConsumer(
                    name,
                    topics,
                    decider.handle,
                    database=database,
                    bootstrap=settings.kafka_bootstrap,
                    attempts=ATTEMPTS,
                )
                for name, topics in (("notification-profiles", PROFILES), ("notification", OTHERS))
            ),
            Cleaner(database),
            admin_port=admin_port(),
            drain_delay=0,
        )


async def migrate() -> bool:
    async with program("notification-service"):
        await asyncio.to_thread(
            migrations.upgrade, os.environ["MIGRATION_DATABASE_URL"], MIGRATIONS
        )
        log.info("The database is up to date")
    return True


async def main() -> bool:
    parser = argparse.ArgumentParser(prog="notification_service")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("live", help="live: the REST API and the open streams")
    commands.add_parser("decide", help="notify-worker: turns events into alerts")
    commands.add_parser("migrate", help="bring the database up to date")
    match parser.parse_args().command:
        case "live":
            return await live()
        case "decide":
            return await decide()
        case _:
            return await migrate()


if __name__ == "__main__":
    sys.exit(0 if asyncio.run(main()) else 1)
