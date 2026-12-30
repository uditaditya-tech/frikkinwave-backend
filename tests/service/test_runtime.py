"""Real programs, stopped with a real SIGTERM as Kubernetes does."""

import asyncio
import json
import os
import signal
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from frikkinwave_service.database import Database

from tests import conftest
from tests.service.conftest import Kafka, ask, free_port, until
from tests.service.test_events import announce, ban

pytestmark = pytest.mark.anyio


@asynccontextmanager
async def program(*arguments: str, **settings: str) -> AsyncIterator[asyncio.subprocess.Process]:
    process = await asyncio.create_subprocess_exec(
        sys.executable, *arguments, env=os.environ | settings, stdout=asyncio.subprocess.PIPE
    )
    try:
        yield process
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


async def answers(port: int, path: str) -> int:
    try:
        return (await ask(port, path)).status
    except OSError:
        return 0


async def ready(port: int) -> bool:
    return await answers(port, "/readyz") == 200


def slow(port: int, admin: int, mode: str) -> tuple[str, ...]:
    return (str(Path(__file__).with_name("slow_program.py")), str(port), str(admin), mode)


async def test_stopping_drains_and_finishes_requests() -> None:
    port, admin = free_port(), free_port()
    async with program(*slow(port, admin, "works")) as process:
        await until(lambda: ready(admin))
        first = asyncio.create_task(ask(port, "/slow"))
        await asyncio.sleep(0.2)
        process.send_signal(signal.SIGTERM)
        await asyncio.sleep(0.3)
        # Told to stop: not ready any more, but still serving those who arrive.
        assert await answers(admin, "/readyz") == 503
        assert await answers(admin, "/livez") == 200
        late = await ask(port, "/slow")
        assert (late.status, (await first).status) == (200, 200)
        assert await asyncio.wait_for(process.wait(), 10) == 0


async def test_a_broken_part_stops_the_program_with_an_error() -> None:
    port, admin = free_port(), free_port()
    async with program(*slow(port, admin, "breaks")) as process:
        output, _ = await asyncio.wait_for(process.communicate(), 20)
        assert process.returncode == 1
    lines = [json.loads(line) for line in output.splitlines()]
    assert "builtins.RuntimeError" in [line.get("error", {}).get("type") for line in lines]
    assert b"private words" not in output


async def test_the_relay_program_moves_events_and_stops_cleanly(
    db: conftest.Database, kafka: Kafka
) -> None:
    db.load("_shared.sql")
    topic, admin = kafka.topic(), free_port()
    async with (
        Database(db.dsn) as database,
        program(
            "-m",
            "outbox_relay",
            SERVICE_NAME="social",
            DATABASE_URL=db.dsn,
            KAFKA_BOOTSTRAP=kafka.bootstrap,
            ADMIN_PORT=str(admin),
        ) as process,
    ):
        await until(lambda: ready(admin))
        async with database.transaction() as conn:
            await announce(conn, topic, ban("a"), aggregate_id="a")
        await until(lambda: len(kafka.read(topic)) == 1)
        assert (
            f'outbox_published_total{{topic="{topic}"}} 1.0' in (await ask(admin, "/metrics")).text
        )
        process.send_signal(signal.SIGTERM)
        assert await asyncio.wait_for(process.wait(), 10) == 0
