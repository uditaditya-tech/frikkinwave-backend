"""python -m concert_service serve | remind | resend | migrate"""

import argparse
import asyncio
import os
import sys
from pathlib import Path

from frikkinwave_service import migrations, runtime
from frikkinwave_service.consumer import EventConsumer
from frikkinwave_service.database import Database
from frikkinwave_service.http import HttpServer
from frikkinwave_service.kafka import Publisher
from frikkinwave_service.logs import Log
from frikkinwave_service.program import admin_port, program
from frikkinwave_service.resend import resend
from frikkinwave_service.rpc import channel
from frikkinwave_service.tokens import KeySet, TokenVerifier

from concert_service import api, reactions, reminders, searchable
from concert_service.access import Access
from concert_service.settings import Settings

log = Log("concert_service")
MIGRATIONS = Path(__file__).with_name("migrations")


async def serve() -> bool:
    settings = Settings.from_environment()
    async with (
        program("concert-service"),
        Database(settings.database_url, replica=settings.replica_url) as database,
        channel(settings.profile_address) as profile,
    ):
        verifier = TokenVerifier(
            KeySet(settings.auth_keys_url), issuer=settings.issuer, audience=settings.audience
        )
        return await runtime.run(
            HttpServer(
                api.create(database, verifier, Access(profile)),
                port=int(os.environ.get("PORT", "8000")),
            ),
            EventConsumer(
                "concert",
                reactions.TOPICS,
                reactions.react,
                database=database,
                bootstrap=settings.kafka_bootstrap,
            ),
            admin_port=admin_port(),
        )


async def remind() -> bool:
    """reminder-job, every few minutes. Stopping halfway is harmless."""
    async with (
        program("reminder-job"),
        Database(os.environ["DATABASE_URL"], connections=1, wait=30) as database,
    ):
        sent = 0
        while True:
            async with database.transaction() as conn:
                if not (count := await reminders.remind(conn)):
                    break
            sent += count
        log.info("Sent reminders", count=sent)
    return True


async def resend_all() -> bool:
    """Search can then rebuild its index. Harmless at any time."""
    async with (
        program("concert-service"),
        Database(os.environ["DATABASE_URL"], connections=1, wait=30) as database,
    ):
        publisher = Publisher(os.environ["KAFKA_BOOTSTRAP"])
        await resend(database, publisher, "concert-service", searchable.page)
    return True


async def migrate() -> bool:
    async with program("concert-service"):
        await asyncio.to_thread(
            migrations.upgrade, os.environ["MIGRATION_DATABASE_URL"], MIGRATIONS
        )
        log.info("The database is up to date")
    return True


async def main() -> bool:
    parser = argparse.ArgumentParser(prog="concert_service")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve", help="the REST API and the event consumer")
    commands.add_parser("remind", help="announce the concerts of the next 24 hours, once each")
    commands.add_parser("resend", help="send everything to Search again")
    commands.add_parser("migrate", help="bring the database up to date")
    match parser.parse_args().command:
        case "serve":
            return await serve()
        case "remind":
            return await remind()
        case "resend":
            return await resend_all()
        case _:
            return await migrate()


if __name__ == "__main__":
    sys.exit(0 if asyncio.run(main()) else 1)
