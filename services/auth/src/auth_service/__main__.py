"""python -m auth_service serve | migrate | erase | fake-users"""

import argparse
import asyncio
import os
import sys
from datetime import timedelta
from pathlib import Path

from frikkinwave.events.v1.moderation_pb2 import ModerationEvent
from frikkinwave_service import migrations, runtime
from frikkinwave_service.consumer import EventConsumer
from frikkinwave_service.database import Database
from frikkinwave_service.http import HttpServer
from frikkinwave_service.logs import Log
from frikkinwave_service.program import admin_port, program

from auth_service import accounts, api, fake_users
from auth_service.keys import SigningKeys
from auth_service.settings import Settings

log = Log("auth_service")
MIGRATIONS = Path(__file__).with_name("migrations")
FORGET_SESSIONS = """DELETE FROM sessions WHERE id IN (
    SELECT id FROM sessions WHERE expires_at < now() - interval '1 day' LIMIT 5000)"""


def signing_keys(settings: Settings) -> SigningKeys:
    return SigningKeys.load(
        settings.signing_keys_file, issuer=settings.issuer, audience=settings.audience
    )


async def serve() -> bool:
    settings = Settings.from_environment()
    async with program("auth-service"), Database(settings.database_url) as database:
        return await runtime.run(
            HttpServer(
                api.create(settings, database, signing_keys(settings)),
                port=int(os.environ.get("PORT", "8000")),
            ),
            EventConsumer(
                "auth",
                {"moderation.events": ModerationEvent},
                accounts.moderate,
                database=database,
                bootstrap=settings.kafka_bootstrap,
            ),
            admin_port=admin_port(),
        )


async def migrate() -> bool:
    async with program("auth-service"):
        await asyncio.to_thread(
            migrations.upgrade, os.environ["MIGRATION_DATABASE_URL"], MIGRATIONS
        )
        log.info("The database is up to date")
    return True


async def erase() -> bool:
    """account-erasure-job, once a day. Stopping halfway is harmless."""
    async with (
        program("account-erasure-job"),
        Database(os.environ["DATABASE_URL"], connections=1, wait=30) as database,
    ):
        erased = 0
        while True:
            async with database.transaction() as conn:
                if not (count := await accounts.erase_due(conn)):
                    break
            erased += count
        while True:
            async with database.transaction() as conn:
                if not (await conn.execute(FORGET_SESSIONS)).rowcount:
                    break
        log.info("Erased accounts", count=erased)
    return True


async def make_fake_users(options: argparse.Namespace) -> bool:
    settings = Settings.from_environment()
    async with (
        program("fake-users"),
        Database(settings.database_url, connections=1, wait=30) as database,
    ):
        await fake_users.write_tokens(
            database,
            signing_keys(settings),
            first=options.first,
            count=options.count,
            life=timedelta(minutes=options.minutes),
            output=options.output,
        )
    return True


async def main() -> bool:
    parser = argparse.ArgumentParser(prog="auth_service")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve", help="the API, and the consumer of bans")
    commands.add_parser("migrate", help="bring the database up to date")
    commands.add_parser("erase", help="erase accounts whose 30 days are over")
    fake = commands.add_parser("fake-users", help="accounts and tokens for load tests")
    fake.add_argument("--first", type=int, default=0)
    fake.add_argument("--count", type=int, required=True)
    fake.add_argument("--minutes", type=int, default=120, help="how long the tokens work")
    fake.add_argument("--output", type=Path, required=True)
    options = parser.parse_args()
    match options.command:
        case "serve":
            return await serve()
        case "migrate":
            return await migrate()
        case "erase":
            return await erase()
        case _:
            return await make_fake_users(options)


if __name__ == "__main__":
    sys.exit(0 if asyncio.run(main()) else 1)
