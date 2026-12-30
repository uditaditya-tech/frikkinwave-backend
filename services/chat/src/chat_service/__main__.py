"""python -m chat_service serve | migrate"""

import argparse
import asyncio
import os
import sys
from pathlib import Path

from frikkinwave_service import migrations, runtime
from frikkinwave_service.cleanup import Cleaner
from frikkinwave_service.consumer import EventConsumer
from frikkinwave_service.database import Database
from frikkinwave_service.http import HttpServer
from frikkinwave_service.live import Publisher
from frikkinwave_service.logs import Log
from frikkinwave_service.program import admin_port, program
from frikkinwave_service.rpc import channel
from frikkinwave_service.tokens import KeySet, TokenVerifier

from chat_service import api, messages
from chat_service.access import Access
from chat_service.reactions import TOPICS, Reactions
from chat_service.settings import Settings
from chat_service.sockets import Sockets

log = Log("chat_service")
MIGRATIONS = Path(__file__).with_name("migrations")


async def serve() -> bool:
    settings = Settings.from_environment()
    async with (
        program("chat"),
        Database(settings.database_url) as database,
        channel(settings.profile_address) as profile,
        Publisher(settings.live_url) as live,
    ):
        verifier = TokenVerifier(
            KeySet(settings.auth_keys_url), issuer=settings.issuer, audience=settings.audience
        )
        sockets = Sockets(settings.live_url)
        app = api.create(
            database, verifier, Access(profile), live, sockets, web_url=settings.web_url
        )
        return await runtime.run(
            sockets,
            HttpServer(app, port=int(os.environ.get("PORT", "8000")), sockets=True),
            EventConsumer(
                "chat",
                TOPICS,
                Reactions(live).react,
                database=database,
                bootstrap=settings.kafka_bootstrap,
            ),
            Cleaner(database, messages.CLEAN),
            admin_port=admin_port(),
        )


async def migrate() -> bool:
    async with program("chat"):
        await asyncio.to_thread(
            migrations.upgrade, os.environ["MIGRATION_DATABASE_URL"], MIGRATIONS
        )
        log.info("The database is up to date")
    return True


async def main() -> bool:
    parser = argparse.ArgumentParser(prog="chat_service")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve", help="chat: the REST API and the sockets")
    commands.add_parser("migrate", help="bring the database up to date")
    if parser.parse_args().command == "serve":
        return await serve()
    return await migrate()


if __name__ == "__main__":
    sys.exit(0 if asyncio.run(main()) else 1)
