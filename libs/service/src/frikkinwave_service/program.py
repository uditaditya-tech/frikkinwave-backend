"""What every program does before and after its own work."""

import asyncio
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from frikkinwave_service import logs, tracing


@asynccontextmanager
async def program(name: str) -> AsyncIterator[None]:
    """Logs and traces under this name. Traces still in memory are sent at the end."""
    logs.configure(name)
    provider = tracing.configure(
        name,
        endpoint=os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"),
        sample_ratio=float(os.environ.get("TRACE_SAMPLE_RATIO", "0.1")),
    )
    try:
        yield
    finally:
        await asyncio.to_thread(provider.shutdown)


def admin_port() -> int:
    return int(os.environ.get("ADMIN_PORT", "9000"))
