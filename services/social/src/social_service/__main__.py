"""python -m social_service serve | count | resend | migrate"""

import argparse
import asyncio
import os
import sys
from pathlib import Path

from frikkinwave.social.v1.social_service_pb2_grpc import add_SocialServiceServicer_to_server
from frikkinwave_service import migrations, runtime
from frikkinwave_service.cleanup import Cleaner
from frikkinwave_service.consumer import EventConsumer
from frikkinwave_service.database import Database
from frikkinwave_service.http import HttpServer
from frikkinwave_service.kafka import Publisher
from frikkinwave_service.logs import Log
from frikkinwave_service.program import admin_port, program, read_only
from frikkinwave_service.resend import resend
from frikkinwave_service.rpc import GrpcServer, channel
from frikkinwave_service.storage import R2, R2Settings
from frikkinwave_service.tokens import KeySet, TokenVerifier

from social_service import api, counting, posts, reactions, searchable
from social_service.access import Access
from social_service.grpc_api import SocialService
from social_service.settings import Settings

log = Log("social_service")
MIGRATIONS = Path(__file__).with_name("migrations")


async def serve() -> bool:
    settings = Settings.from_environment()
    async with (
        program("social-service"),
        Database(settings.database_url, replica=settings.replica_url) as database,
        channel(settings.profile_address) as profile,
    ):
        verifier = TokenVerifier(
            KeySet(settings.auth_keys_url), issuer=settings.issuer, audience=settings.audience
        )
        grpc_api = SocialService(database)
        r2 = R2Settings.from_environment()
        if r2 is None:
            log.warning("Uploads are off, because R2 is not set up")
        at_home: list[runtime.Part] = [
            EventConsumer(
                "social",
                reactions.TOPICS,
                reactions.react,
                database=database,
                bootstrap=settings.kafka_bootstrap,
            ),
            Cleaner(database, posts.CLEAN),
        ]
        return await runtime.run(
            HttpServer(
                api.create(
                    database,
                    verifier,
                    Access(database, profile),
                    R2(r2) if r2 else None,
                    settings.moderators,
                ),
                port=int(os.environ.get("PORT", "8000")),
            ),
            GrpcServer(
                lambda server: add_SocialServiceServicer_to_server(grpc_api, server),
                port=int(os.environ.get("GRPC_PORT", "50051")),
            ),
            *([] if read_only() else at_home),
            admin_port=admin_port(),
        )


async def count() -> bool:
    async with program("counter-worker"), Database(os.environ["DATABASE_URL"]) as database:
        return await runtime.run(
            EventConsumer(
                "counter-worker",
                counting.TOPICS,
                counting.count,
                database=database,
                bootstrap=os.environ["KAFKA_BOOTSTRAP"],
                batch=int(os.environ.get("COUNT_BATCH", "500")),
            ),
            admin_port=admin_port(),
            drain_delay=0,
        )


async def resend_all() -> bool:
    """Search can then rebuild its index. Harmless at any time."""
    async with (
        program("social-service"),
        Database(os.environ["DATABASE_URL"], connections=1, wait=30) as database,
    ):
        publisher = Publisher(os.environ["KAFKA_BOOTSTRAP"])
        await resend(database, publisher, "social-service", searchable.page)
    return True


async def migrate() -> bool:
    async with program("social-service"):
        await asyncio.to_thread(
            migrations.upgrade, os.environ["MIGRATION_DATABASE_URL"], MIGRATIONS
        )
        log.info("The database is up to date")
    return True


async def main() -> bool:
    parser = argparse.ArgumentParser(prog="social_service")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve", help="the REST and gRPC APIs, and the event consumer")
    commands.add_parser("count", help="counter-worker, which adds up likes and follows")
    commands.add_parser("resend", help="send everything to Search again")
    commands.add_parser("migrate", help="bring the database up to date")
    match parser.parse_args().command:
        case "serve":
            return await serve()
        case "count":
            return await count()
        case "resend":
            return await resend_all()
        case _:
            return await migrate()


if __name__ == "__main__":
    sys.exit(0 if asyncio.run(main()) else 1)
