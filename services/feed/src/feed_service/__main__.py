"""python -m feed_service fill | migrate"""

import argparse
import asyncio
import os
import sys
from pathlib import Path

from frikkinwave.jobs.v1.feed_fanout_pb2 import FeedFanoutJob
from frikkinwave_service import migrations, runtime
from frikkinwave_service.consumer import EventConsumer, JobConsumer
from frikkinwave_service.database import Database
from frikkinwave_service.kafka import Publisher
from frikkinwave_service.logs import Log
from frikkinwave_service.program import admin_port, program
from frikkinwave_service.rpc import channel

from feed_service.fanout import FanOut
from feed_service.filling import TOPICS, Filler
from feed_service.items import JOBS
from feed_service.others import Others
from feed_service.settings import FillSettings

log = Log("feed_service")
MIGRATIONS = Path(__file__).with_name("migrations")


async def fill() -> bool:
    settings = FillSettings.from_environment()
    async with (
        program("feed-fanout"),
        Database(settings.database_url) as database,
        channel(settings.profile_address) as profile,
        channel(settings.social_address) as social,
    ):
        others = Others(profile, social)
        filler = Filler(others, settings.follower_limit)
        fan_out = FanOut(database, others, Publisher(settings.kafka_bootstrap).publish)
        return await runtime.run(
            # Two groups, so that a long queue of copies does not hold up new items.
            EventConsumer(
                "feed", TOPICS, filler.fill, database=database, bootstrap=settings.kafka_bootstrap
            ),
            JobConsumer(
                "feed-fanout",
                {JOBS: FeedFanoutJob},
                fan_out.work,
                bootstrap=settings.kafka_bootstrap,
            ),
            admin_port=admin_port(),
            drain_delay=0,
        )


async def migrate() -> bool:
    async with program("feed-service"):
        await asyncio.to_thread(
            migrations.upgrade, os.environ["MIGRATION_DATABASE_URL"], MIGRATIONS
        )
        log.info("The database is up to date")
    return True


async def main() -> bool:
    parser = argparse.ArgumentParser(prog="feed_service")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("fill", help="feed-fanout: makes feed items and copies them to followers")
    commands.add_parser("migrate", help="bring the database up to date")
    match parser.parse_args().command:
        case "fill":
            return await fill()
        case _:
            return await migrate()


if __name__ == "__main__":
    sys.exit(0 if asyncio.run(main()) else 1)
