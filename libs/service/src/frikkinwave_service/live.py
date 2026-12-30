"""Tells every pod that holds a connection of a certain person, through Redis.

    any pod --publish--> Redis --> each pod where somebody listens --> their connections

Redis keeps nothing. While it is down, or if a pod stops at the wrong moment, a message
is lost. So the message is only a hint: the truth is in Postgres, and whoever uses this
must have a way to notice what was missed.
"""

import asyncio
from collections.abc import Callable, Collection, Iterable
from time import monotonic
from types import TracebackType
from typing import Any, Self

from prometheus_client import Counter, Gauge
from redis.asyncio import BlockingConnectionPool, Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.exceptions import RedisError

from frikkinwave_service.logs import Log
from frikkinwave_service.waiting import Backoff, pause

log = Log(__name__)
OPEN = Gauge("open_connections", "Browsers connected to this pod", ["kind"])
SENT = Counter("live_messages_total", "Live messages by result", ["result"])
FAILURES = (RedisError, OSError, TimeoutError)

type Listener = Callable[[bytes], None]


class Publisher:
    def __init__(self, address: str, *, patience: float = 0.5) -> None:
        self._redis = Redis.from_pool(
            BlockingConnectionPool.from_url(
                address,
                max_connections=20,
                timeout=patience,
                socket_timeout=patience,
                socket_connect_timeout=patience,
                retry=Retry(NoBackoff(), 0),
            )
        )

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self, _: type[BaseException] | None, __: BaseException | None, ___: TracebackType | None
    ) -> None:
        await self._redis.aclose()

    async def publish(self, messages: Iterable[tuple[str, bytes]]) -> None:
        """Never fails, because what it announces is already saved."""
        waiting = list(messages)
        for start in range(0, len(waiting), 1000):
            part = waiting[start : start + 1000]
            try:
                async with self._redis.pipeline(transaction=False) as pipe:
                    for name, data in part:
                        pipe.publish(name, data)
                    await pipe.execute()
            except FAILURES as error:
                SENT.labels("lost").inc(len(waiting) - start)
                log.warning("Live messages were lost", error, count=len(waiting) - start)
                return
            SENT.labels("sent").inc(len(part))

    async def who_listens(self, names: Collection[str]) -> set[str]:
        """Those with an open connection on any pod. Nobody, if Redis does not answer."""
        if not names:
            return set()
        try:
            found = await self._redis.pubsub_numsub(*names)
        except FAILURES as error:
            log.warning("Could not see who is connected", error)
            return set()
        return {str(name, "utf-8") for name, count in found if count and isinstance(name, bytes)}


class Subscriber:
    """One connection to Redis for the whole pod, however many people listen.

    restored is called whenever messages may have been missed.
    """

    def __init__(
        self,
        address: str,
        *,
        restored: Callable[[], None],
        ask_every: float = 5.0,
        give_up_after: float = 15.0,
    ) -> None:
        self.started = asyncio.Event()
        self._address = address
        self._restored = restored
        self._ask_every = ask_every
        self._give_up_after = give_up_after
        self._listeners: dict[str, set[Listener]] = {}
        self._confirmed: dict[str, asyncio.Event] = {}
        self._line: Any = None  # redis-py leaves its PubSub without types
        self._changing = asyncio.Lock()

    async def listen(self, name: str, listener: Listener, *, wait: float = 1.0) -> None:
        """Returns once Redis has confirmed, so that nothing published later is missed.
        If Redis does not answer, it is caught up on when restored is called.
        """
        self._listeners.setdefault(name, set()).add(listener)
        await self._bring_up_to_date(name)
        if confirmed := self._confirmed.get(name):
            try:
                async with asyncio.timeout(wait):
                    await confirmed.wait()
            except TimeoutError:
                log.warning("Redis did not confirm a subscription")

    async def stop_listening(self, name: str, listener: Listener) -> None:
        listeners = self._listeners.get(name, set())
        listeners.discard(listener)
        if not listeners:
            self._listeners.pop(name, None)
        await self._bring_up_to_date(name)

    async def _bring_up_to_date(self, name: str) -> None:
        """Compares again under the lock, because people come and go while we wait."""
        async with self._changing:
            if self._line is None:
                return
            try:
                if name in self._listeners and name not in self._confirmed:
                    self._confirmed[name] = asyncio.Event()
                    await self._line.subscribe(name)
                elif name not in self._listeners and name in self._confirmed:
                    del self._confirmed[name]
                    await self._line.unsubscribe(name)
            except FAILURES as error:
                # run notices the same thing and connects again.
                log.warning("Could not change a subscription", error)

    async def run(self, stop: asyncio.Event) -> None:
        backoff = Backoff(longest=5)
        # Ready even without Redis. Then hints come late, but everything else works.
        self.started.set()
        while not stop.is_set():
            client = Redis.from_url(
                self._address, socket_connect_timeout=2, retry=Retry(NoBackoff(), 0)
            )
            try:
                async with client.pubsub() as line:
                    await self._connect(line)
                    self._restored()
                    backoff.reset()
                    await self._read(line, stop)
            except FAILURES as error:
                log.warning("Lost the connection for live messages", error)
            finally:
                async with self._changing:
                    self._line = None
                    self._confirmed.clear()
                await client.aclose()
            if not stop.is_set():
                await pause(backoff.next(), stop)

    async def _connect(self, line: Any) -> None:
        async with self._changing:
            await line.connect()
            names = list(self._listeners)
            self._confirmed = {name: asyncio.Event() for name in names}
            for start in range(0, len(names), 1000):
                await line.subscribe(*names[start : start + 1000])
            self._line = line

    async def _read(self, line: Any, stop: asyncio.Event) -> None:
        heard = asked = monotonic()
        while not stop.is_set():
            now = monotonic()
            if now - heard > self._give_up_after:
                raise TimeoutError
            if now - asked > self._ask_every:
                asked = now
                async with self._changing:
                    await line.ping()
            if not line.subscribed:
                await pause(0.05, stop)  # nobody is connected, so there is nothing to hear
                heard = monotonic()
                continue
            message = await line.get_message(timeout=1.0)
            if message is None:
                continue
            heard = monotonic()
            self._handle(message)

    def _handle(self, message: dict[str, Any]) -> None:
        name = (message["channel"] or b"").decode()
        if message["type"] == "subscribe":
            if confirmed := self._confirmed.get(name):
                confirmed.set()
        elif message["type"] == "message":
            for listener in tuple(self._listeners.get(name, ())):
                listener(message["data"])
