"""Deletes rows that are only kept for a while."""

import asyncio
from typing import LiteralString

from frikkinwave_service.database import Database
from frikkinwave_service.errors import is_outage
from frikkinwave_service.logs import Log
from frikkinwave_service.waiting import pause

log = Log(__name__)


async def repeat_hourly(database: Database, delete: LiteralString, stop: asyncio.Event) -> None:
    """delete must remove a limited number of rows, so that locks stay short."""
    while not stop.is_set():
        try:
            while not stop.is_set():
                async with database.transaction() as conn:
                    if not (await conn.execute(delete)).rowcount:
                        break
        except Exception as error:
            if not is_outage(error):
                raise
            log.warning("Clean-up will be tried again in an hour", error)
        await pause(3600, stop)
