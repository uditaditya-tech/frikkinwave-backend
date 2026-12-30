"""The open browser streams of this pod.

A hint can be lost on the way, for example while Redis is down. So every 20 seconds, and
whenever Redis is back, all connected people's newest numbers are read from Postgres in
one query. Whoever is behind gets the hint after all.
"""

import asyncio
import random
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from time import monotonic
from uuid import UUID

from frikkinwave_service.database import Database, fetch_all
from frikkinwave_service.errors import is_outage
from frikkinwave_service.http import Problem
from frikkinwave_service.live import Subscriber
from frikkinwave_service.logs import Log
from prometheus_client import Gauge

from notification_service.telling import channel

log = Log(__name__)
OPEN = Gauge("open_connections", "Browsers connected to this pod", ["kind"])
# More tabs than anyone needs. Without a limit, one person could use up a pod.
MOST_PER_PERSON = 20


class Stream:
    def __init__(self, seen: int, expires_at: datetime) -> None:
        self.expires_at = expires_at
        self.newest = 0
        self.seen = seen
        self.wake = asyncio.Event()

    def offer(self, seq: int) -> None:
        """Several alerts at once become one hint, so a slow browser piles up nothing."""
        self.newest = max(self.newest, seq)
        if self.newest > self.seen:
            self.wake.set()


class Streams:
    def __init__(self, database: Database, live_url: str, *, look_every: float = 20.0) -> None:
        self.started = asyncio.Event()
        self._database = database
        self._look_every = look_every
        self._streams: dict[UUID, set[Stream]] = {}
        self._look_now = asyncio.Event()
        self._newcomers: set[UUID] | None = set()  # None: look at everyone
        self._subscriber = Subscriber(live_url, restored=self._look_at_everyone)
        self._stopping = False

    # --- One browser ---

    def admit(self, user: UUID) -> None:
        if len(self._streams.get(user, ())) >= MOST_PER_PERSON:
            raise Problem(429, "rate_limited", "Too many open tabs", headers={"Retry-After": "30"})

    async def follow(self, user: UUID, seen: int, expires_at: datetime) -> AsyncIterator[bytes]:
        stream = Stream(seen, expires_at)
        self._streams.setdefault(user, set()).add(stream)

        def hint(data: bytes) -> None:
            stream.offer(int(data))

        OPEN.labels("alerts").inc()
        try:
            yield b": connected\n\n"
            # First listen, then look. The other way round, an alert in between is missed.
            await self._subscriber.listen(channel(user), hint)
            if self._newcomers is not None:
                self._newcomers.add(user)
            self._look_now.set()
            while not self._stopping:
                left = (stream.expires_at - datetime.now(UTC)).total_seconds()
                if left <= 0:
                    return
                try:
                    async with asyncio.timeout(min(20, left)):
                        await stream.wake.wait()
                except TimeoutError:
                    yield b": still here\n\n"
                    continue
                stream.wake.clear()
                if stream.newest > stream.seen:
                    stream.seen = seq = stream.newest
                    yield f'id: {seq}\nevent: notification\ndata: {{"seq": {seq}}}\n\n'.encode()
            # So that not everyone comes back at the same moment.
            yield f"retry: {random.randint(0, 30_000)}\n\n".encode()  # noqa: S311
        finally:
            OPEN.labels("alerts").dec()
            streams = self._streams[user]
            streams.discard(stream)
            if not streams:
                del self._streams[user]
            await asyncio.shield(self._subscriber.stop_listening(channel(user), hint))

    # --- All of them ---

    async def _look(self, users: list[UUID]) -> None:
        try:
            for start in range(0, len(users), 5000):
                async with self._database.replica() as conn:
                    rows = await fetch_all(
                        conn,
                        "SELECT user_id, last_seq FROM recipients WHERE user_id = ANY(%(users)s)",
                        users=users[start : start + 5000],
                    )
                for row in rows:
                    for stream in self._streams.get(row["user_id"], ()):
                        stream.offer(row["last_seq"])
        except Exception as error:
            if not is_outage(error):
                raise
            log.warning("Could not look for missed alerts", error)

    async def _keep_looking(self, stop: asyncio.Event) -> None:
        """Everyone from time to time, and newcomers at once. Those who arrive while a
        query runs share the next one, so a restart does not cause thousands.
        """
        next_round = monotonic() + self._look_every
        while not stop.is_set():
            try:
                async with asyncio.timeout_at(next_round):
                    await self._look_now.wait()
            except TimeoutError:
                self._newcomers = None
            self._look_now.clear()
            newcomers, self._newcomers = self._newcomers, set()
            if newcomers is None:
                next_round = monotonic() + self._look_every
            await self._look(list(self._streams if newcomers is None else newcomers))

    def _look_at_everyone(self) -> None:
        self._newcomers = None
        self._look_now.set()

    async def run(self, stop: asyncio.Event) -> None:
        async def say_goodbye() -> None:
            await stop.wait()
            self._stopping = True
            self._look_now.set()
            for streams in self._streams.values():
                for stream in streams:
                    stream.wake.set()

        self.started.set()
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(self._subscriber.run(stop))
            tasks.create_task(self._keep_looking(stop))
            tasks.create_task(say_goodbye())
