"""python -m search_service serve | index | prepare | switch

A new model needs a new collection, because the numbers of two models cannot be compared:

    1. COLLECTION=search_v2 prepare
    2. COLLECTION=search_v2 index      beside the old one, with its own place in Kafka
    3. resend, in every service that has something to search
    4. COLLECTION=search_v2 switch     people now search the new one
"""

import argparse
import asyncio
import os
import sys

from frikkinwave_service import runtime
from frikkinwave_service.cache import Cache
from frikkinwave_service.consumer import JobConsumer
from frikkinwave_service.errors import Unavailable
from frikkinwave_service.http import HttpServer
from frikkinwave_service.logs import Log
from frikkinwave_service.models import ModelSettings
from frikkinwave_service.program import admin_port, program
from frikkinwave_service.rpc import channel
from frikkinwave_service.tokens import KeySet, TokenVerifier
from frikkinwave_service.waiting import pause

from search_service import api
from search_service.asking import Asking
from search_service.index import Index
from search_service.indexing import TOPICS, Indexer
from search_service.meaning import Meaning
from search_service.pages import Pages
from search_service.settings import IndexSettings, ServeSettings
from search_service.understanding import Understanding, guess

log = Log("search_service")
NAME = "search-indexer"


async def serve() -> bool:
    settings = ServeSettings.from_environment()
    async with (
        program("search-api"),
        Index(settings.qdrant_url) as index,
        Cache(settings.cache_url) as cache,
        ModelSettings.from_environment().open(cache, guess) as model,
        channel(settings.profile_address) as profile,
    ):
        verifier = TokenVerifier(
            KeySet(settings.auth_keys_url), issuer=settings.issuer, audience=settings.audience
        )
        asking = Asking(profile, cache)
        understanding = Understanding(
            model, cache, patience=settings.patience, searches_a_day=settings.searches_a_day
        )
        pages = Pages(index, cache, asking, understanding)
        return await runtime.run(
            HttpServer(
                api.create(verifier, asking, pages), port=int(os.environ.get("PORT", "8000"))
            ),
            admin_port=admin_port(),
        )


class Cleaner:
    def __init__(self, index: Index) -> None:
        self.started = asyncio.Event()
        self._index = index

    async def run(self, stop: asyncio.Event) -> None:
        self.started.set()
        while not await pause(3600, stop):
            try:
                await self._index.clean()
            except Unavailable as error:
                log.warning("Could not clean the index", error)


async def keep_up() -> bool:
    settings = IndexSettings.from_environment()
    async with (
        program(NAME),
        Index(settings.qdrant_url, settings.collection) as index,
        Cache(settings.cache_url) as cache,
        ModelSettings.from_environment().open(cache, guess) as model,
        channel(settings.profile_address) as profile,
    ):
        return await runtime.run(
            JobConsumer(
                NAME,
                TOPICS,
                Indexer(index, profile).handle,
                bootstrap=settings.kafka_bootstrap,
                # Each collection reads everything once.
                group=f"{NAME}-{settings.collection}",
            ),
            Meaning(index, model),
            Cleaner(index),
            admin_port=admin_port(),
            drain_delay=0,
        )


async def prepare(*, switch: bool) -> bool:
    env = os.environ
    async with (
        program("search-service"),
        Index(env["QDRANT_URL"], env["COLLECTION"], patience=60) as index,
    ):
        if switch:
            await index.switch()
        else:
            await index.prepare(
                shards=int(env.get("QDRANT_SHARDS", "6")), copies=int(env.get("QDRANT_COPIES", "2"))
            )
        log.info("The index is ready", collection=index.collection)
    return True


async def main() -> bool:
    parser = argparse.ArgumentParser(prog="search_service")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve", help="search-api: the REST API")
    commands.add_parser("index", help="search-indexer: keeps the index up to date")
    commands.add_parser("prepare", help="create the collection, if it is not there")
    commands.add_parser("switch", help="let people search this collection")
    match parser.parse_args().command:
        case "serve":
            return await serve()
        case "index":
            return await keep_up()
        case command:
            return await prepare(switch=command == "switch")


if __name__ == "__main__":
    sys.exit(0 if asyncio.run(main()) else 1)
