"""python -m news_service run | remove | resend | migrate"""

import argparse
import asyncio
import os
import sys
from contextlib import nullcontext
from pathlib import Path
from uuid import UUID

from frikkinwave_service import migrations
from frikkinwave_service.cache import Cache
from frikkinwave_service.database import Database
from frikkinwave_service.errors import Unavailable
from frikkinwave_service.kafka import Publisher
from frikkinwave_service.logs import Log
from frikkinwave_service.models import ModelSettings
from frikkinwave_service.program import program
from frikkinwave_service.resend import resend

from news_service import searchable, stories
from news_service.articles import MadeUp, NewsData
from news_service.collecting import collect, only_run
from news_service.labels import guess

log = Log("news_service")
MIGRATIONS = Path(__file__).with_name("migrations")


def articles() -> NewsData | None:
    """None for made-up ones."""
    env = os.environ
    name, key = env.get("NEWS_FROM", "pretend"), env.get("NEWSDATA_KEY", "")
    if name not in {"pretend", "newsdata"} or (name == "newsdata" and not key):
        raise ValueError("NEWS_FROM must be pretend, or newsdata together with NEWSDATA_KEY")
    return NewsData(key) if name == "newsdata" else None


async def run() -> bool:
    """news-job. Stopping halfway is harmless."""
    real = articles()
    async with (
        program("news-job"),
        Cache(os.environ["CACHE_URL"], patience=2) as cache,
        ModelSettings.from_environment().open(cache, guess) as model,
        real or nullcontext(),
        only_run(os.environ["DATABASE_URL"]) as conn,
    ):
        if conn is None:
            log.info("Another run is still at it")
            return True
        try:
            result = await collect(conn, real or MadeUp(), model)
        except Unavailable as error:
            log.error("The model is away. The next run continues", error)
            return False
        log.info("Collected news", **{name.replace(" ", "_"): n for name, n in result.items()})
    return True


async def remove(story: UUID) -> bool:
    async with (
        program("news-service"),
        Database(os.environ["DATABASE_URL"], connections=1, wait=30) as database,
        database.transaction() as conn,
    ):
        is_removed = await stories.remove(conn, story)
        log.info("Removed" if is_removed else "There is no such story", story_id=str(story))
    return is_removed


async def resend_all() -> bool:
    """Search can then rebuild its index. Harmless at any time."""
    async with (
        program("news-service"),
        Database(os.environ["DATABASE_URL"], connections=1, wait=30) as database,
    ):
        publisher = Publisher(os.environ["KAFKA_BOOTSTRAP"])
        await resend(database, publisher, "news-service", searchable.page)
    return True


async def migrate() -> bool:
    async with program("news-service"):
        await asyncio.to_thread(
            migrations.upgrade, os.environ["MIGRATION_DATABASE_URL"], MIGRATIONS
        )
        log.info("The database is up to date")
    return True


async def main() -> bool:
    parser = argparse.ArgumentParser(prog="news_service")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("run", help="news-job: collect once, every 30 minutes")
    taking_down = commands.add_parser("remove", help="take a story down everywhere")
    taking_down.add_argument("story", type=UUID)
    commands.add_parser("resend", help="send everything to Search again")
    commands.add_parser("migrate", help="bring the database up to date")
    args = parser.parse_args()
    match args.command:
        case "run":
            return await run()
        case "remove":
            return await remove(args.story)
        case "resend":
            return await resend_all()
        case _:
            return await migrate()


if __name__ == "__main__":
    sys.exit(0 if asyncio.run(main()) else 1)
