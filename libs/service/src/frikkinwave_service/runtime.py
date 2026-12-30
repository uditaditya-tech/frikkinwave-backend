"""Starts a program's parts, answers health checks, and stops without dropping work.

    SIGTERM -> not ready -> short wait -> stop taking work -> finish -> exit

The wait is for Kubernetes: it needs a moment to stop sending requests here.
"""

import asyncio
import signal
from typing import Protocol

from fastapi import FastAPI, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from frikkinwave_service.http import HttpServer
from frikkinwave_service.logs import Log

log = Log(__name__)


class Part(Protocol):
    """Something that works until stop is set, then finishes and returns."""

    started: asyncio.Event

    async def run(self, stop: asyncio.Event) -> None: ...


class _Health:
    ready = False


def _admin(health: _Health) -> FastAPI:
    """On a port of its own that is never reachable from outside."""
    app = FastAPI(openapi_url=None)

    @app.get("/livez")
    async def live() -> Response:
        return Response("ok")

    @app.get("/readyz")
    async def ready() -> Response:
        # Says nothing about the database: if it goes down, removing every pod
        # at once would not help anyone.
        return Response("ok") if health.ready else Response("not ready", 503)

    @app.get("/metrics")
    async def metrics() -> Response:
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    return app


async def run(
    *parts: Part, admin_port: int, drain_delay: float = 5.0, finish_within: float = 20.0
) -> bool:
    """True after a clean stop. False means the program should exit with an error.

    Kubernetes must allow longer than drain_delay + finish_within.
    """
    stop, stop_admin, told_to_stop = asyncio.Event(), asyncio.Event(), asyncio.Event()
    health = _Health()
    loop = asyncio.get_running_loop()
    for number in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(number, told_to_stop.set)

    admin = asyncio.create_task(HttpServer(_admin(health), port=admin_port).run(stop_admin))
    work = [asyncio.create_task(part.run(stop)) for part in parts]
    signalled = asyncio.create_task(told_to_stop.wait())

    async def become_ready() -> None:
        for part in parts:
            await part.started.wait()
        health.ready = True
        log.info("Ready")

    starting = asyncio.create_task(become_ready())

    # Any part that ends by itself has failed.
    await asyncio.wait([signalled, admin, *work], return_when=asyncio.FIRST_COMPLETED)
    starting.cancel()
    health.ready = False
    clean = told_to_stop.is_set()
    if clean:
        log.info("Stopping")
        await asyncio.wait([admin, *work], timeout=drain_delay, return_when=asyncio.FIRST_COMPLETED)
    stop.set()
    if work:
        _, late = await asyncio.wait(work, timeout=finish_within)
        for task in late:
            log.error("Did not finish in time")
            task.cancel()
            clean = False
    stop_admin.set()
    signalled.cancel()
    for result in await asyncio.gather(admin, *work, return_exceptions=True):
        if isinstance(result, Exception):
            log.error("A part failed", result)
            clean = False
    log.info("Stopped")
    return clean
