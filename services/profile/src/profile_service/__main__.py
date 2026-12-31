"""python -m profile_service serve | resend | migrate"""

import argparse
import asyncio
import os
import sys
from pathlib import Path

from frikkinwave.profile.v1.profile_service_pb2_grpc import add_ProfileServiceServicer_to_server
from frikkinwave_service import migrations, runtime
from frikkinwave_service.consumer import EventConsumer
from frikkinwave_service.database import Database
from frikkinwave_service.http import HttpServer
from frikkinwave_service.kafka import Publisher
from frikkinwave_service.logs import Log
from frikkinwave_service.program import admin_port, program, read_only
from frikkinwave_service.resend import resend
from frikkinwave_service.rpc import GrpcServer
from frikkinwave_service.storage import R2, R2Settings
from frikkinwave_service.tokens import KeySet, TokenVerifier

from profile_service import api, searchable
from profile_service.grpc_api import ProfileService
from profile_service.reactions import TOPICS, react
from profile_service.settings import Settings

log = Log("profile_service")
MIGRATIONS = Path(__file__).with_name("migrations")


async def serve() -> bool:
    settings = Settings.from_environment()
    async with (
        program("profile-service"),
        Database(settings.database_url, replica=settings.replica_url) as database,
    ):
        verifier = TokenVerifier(
            KeySet(settings.auth_keys_url), issuer=settings.issuer, audience=settings.audience
        )
        grpc_api = ProfileService(database)
        r2 = R2Settings.from_environment()
        if r2 is None:
            log.warning("Uploads are off, because R2 is not set up")
        at_home: list[runtime.Part] = [
            EventConsumer(
                "profile", TOPICS, react, database=database, bootstrap=settings.kafka_bootstrap
            ),
        ]
        return await runtime.run(
            HttpServer(
                api.create(database, verifier, R2(r2) if r2 else None),
                port=int(os.environ.get("PORT", "8000")),
            ),
            GrpcServer(
                lambda server: add_ProfileServiceServicer_to_server(grpc_api, server),
                port=int(os.environ.get("GRPC_PORT", "50051")),
            ),
            *([] if read_only() else at_home),
            admin_port=admin_port(),
        )


async def resend_all() -> bool:
    """Search can then rebuild its index. Harmless at any time."""
    async with (
        program("profile-service"),
        Database(os.environ["DATABASE_URL"], connections=1, wait=30) as database,
    ):
        publisher = Publisher(os.environ["KAFKA_BOOTSTRAP"])
        await resend(database, publisher, "profile-service", searchable.page)
    return True


async def migrate() -> bool:
    async with program("profile-service"):
        await asyncio.to_thread(
            migrations.upgrade, os.environ["MIGRATION_DATABASE_URL"], MIGRATIONS
        )
        log.info("The database is up to date")
    return True


async def main() -> bool:
    parser = argparse.ArgumentParser(prog="profile_service")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve", help="the REST and gRPC APIs, and the event consumer")
    commands.add_parser("resend", help="send everything to Search again")
    commands.add_parser("migrate", help="bring the database up to date")
    match parser.parse_args().command:
        case "serve":
            return await serve()
        case "resend":
            return await resend_all()
        case _:
            return await migrate()


if __name__ == "__main__":
    sys.exit(0 if asyncio.run(main()) else 1)
