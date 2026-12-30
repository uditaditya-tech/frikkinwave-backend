"""Run by test_runtime.py: one slow endpoint, and a part that can break."""

import asyncio
import sys

from frikkinwave_service import logs, runtime
from frikkinwave_service.http import HttpServer, create_app

app = create_app("slow")


@app.get("/slow")
async def slow() -> str:
    await asyncio.sleep(1.5)
    return "finished"


class Breaks:
    def __init__(self) -> None:
        self.started = asyncio.Event()

    async def run(self, _stop: asyncio.Event) -> None:
        self.started.set()
        await asyncio.sleep(0.5)
        raise RuntimeError("private words")


async def main(port: int, admin_port: int, mode: str) -> bool:
    logs.configure("slow-program")
    parts: list[runtime.Part] = [HttpServer(app, port=port, host="127.0.0.1")]
    if mode == "breaks":
        parts.append(Breaks())
    return await runtime.run(*parts, admin_port=admin_port, drain_delay=1, finish_within=5)


if __name__ == "__main__":
    sys.exit(0 if asyncio.run(main(int(sys.argv[1]), int(sys.argv[2]), sys.argv[3])) else 1)
