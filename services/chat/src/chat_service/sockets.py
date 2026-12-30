"""The open sockets of this pod.

A message can get lost between Postgres and a browser: Redis keeps nothing. Whenever that
may have happened, the socket is closed. The browser comes back and asks for everything
after the last number it has.
"""

import asyncio
import contextlib
import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from uuid import UUID, uuid4

from frikkinwave_service.http import Problem
from frikkinwave_service.live import OPEN, Subscriber
from frikkinwave_service.logs import Log
from starlette.websockets import WebSocket, WebSocketDisconnect, WebSocketState

log = Log(__name__)
EXPIRED, ACCESS_CHANGED, COME_BACK = 4401, 4403, 1001
NO_SOCKET = UUID(int=0)
# More tabs than anyone needs. Without a limit, one person could use up a pod.
MOST_PER_PERSON = 20
# A browser that is this far behind is not reading.
MOST_WAITING = 200


def channel(user: UUID | str) -> str:
    return f"chat:{user}"


def packed(socket: UUID, frame: dict[str, object]) -> bytes:
    """socket is where it came from. That one already gets an ack."""
    return socket.bytes + json.dumps(frame).encode()


def close_all_of(user: UUID | str) -> tuple[str, bytes]:
    """For Publisher: closes this person's sockets on every pod."""
    return channel(user), b""


type Handle = Callable[[Socket, str], Awaitable[None]]


class Socket:
    def __init__(self, web: WebSocket, user: UUID, expires_at: datetime) -> None:
        self.id = uuid4()
        self.user = user
        self._web = web
        self._expires_at = expires_at
        self._waiting: asyncio.Queue[str | None] = asyncio.Queue(MOST_WAITING)
        self._ended = asyncio.Event()
        self._busy = asyncio.Lock()
        self._code = COME_BACK

    def hear(self, data: bytes) -> None:
        """From Redis."""
        if not data:
            self.close(ACCESS_CHANGED)
        elif data[:16] != self.id.bytes:
            self.put(data[16:].decode())

    def put(self, frame: str) -> None:
        try:
            self._waiting.put_nowait(frame)
        except asyncio.QueueFull:
            self.close(COME_BACK)

    def close(self, code: int) -> None:
        if not self._ended.is_set():
            self._code = code
            self._ended.set()

    async def serve(self, handle: Handle) -> None:
        """Until the browser leaves, the token expires, or close is called."""
        writing = asyncio.create_task(self._write())
        reading = asyncio.create_task(self._read(handle))
        left = (self._expires_at - datetime.now(UTC)).total_seconds()
        try:
            async with asyncio.timeout(max(left, 0)):
                await self._ended.wait()
        except TimeoutError:
            self._code = EXPIRED
        self._ended.set()
        # A frame in progress is finished: once saved, a message must also be delivered.
        async with self._busy:
            reading.cancel()
        await asyncio.wait([reading])
        try:
            async with asyncio.timeout(5):
                await self._waiting.put(None)
                await writing
        except TimeoutError:
            pass  # the browser reads nothing any more
        finally:
            writing.cancel()
            await asyncio.wait([writing])
        if self._web.application_state is WebSocketState.CONNECTED:
            # It may leave at the same moment.
            with contextlib.suppress(RuntimeError, OSError, WebSocketDisconnect):
                await self._web.close(self._code)

    async def _read(self, handle: Handle) -> None:
        """One frame after another, so one browser cannot keep a pod busy."""
        try:
            while True:
                text = await self._web.receive_text()
                async with self._busy:
                    if self._ended.is_set():
                        return
                    await handle(self, text)
        except (WebSocketDisconnect, KeyError, RuntimeError):
            pass  # it left, or sent something that is not text
        finally:
            self.close(COME_BACK)

    async def _write(self) -> None:
        try:
            while (frame := await self._waiting.get()) is not None:
                await self._web.send_text(frame)
        except (WebSocketDisconnect, RuntimeError, OSError):
            self.close(COME_BACK)


class Sockets:
    def __init__(self, live_url: str) -> None:
        self.started = asyncio.Event()
        self._sockets: dict[UUID, set[Socket]] = {}
        self._subscriber = Subscriber(live_url, restored=self._everyone_back)
        self._is_stopping = False

    def _everyone_back(self) -> None:
        for sockets in tuple(self._sockets.values()):
            for socket in sockets:
                socket.close(COME_BACK)

    def admit(self, user: UUID) -> None:
        if self._is_stopping:
            raise Problem(503, "try_again", "Try again soon", headers={"Retry-After": "1"})
        if len(self._sockets.get(user, ())) >= MOST_PER_PERSON:
            raise Problem(429, "rate_limited", "Too many open tabs", headers={"Retry-After": "30"})

    async def serve(self, web: WebSocket, user: UUID, expires_at: datetime, handle: Handle) -> None:
        socket = Socket(web, user, expires_at)
        self._sockets.setdefault(user, set()).add(socket)
        OPEN.labels("chat").inc()
        try:
            # Listen first. Once it is open, the browser fetches what it missed, and
            # nothing may slip in between.
            await self._subscriber.listen(channel(user), socket.hear)
            await web.accept()
            await socket.serve(handle)
        finally:
            OPEN.labels("chat").dec()
            sockets = self._sockets[user]
            sockets.discard(socket)
            if not sockets:
                del self._sockets[user]
            await asyncio.shield(self._subscriber.stop_listening(channel(user), socket.hear))

    async def run(self, stop: asyncio.Event) -> None:
        async def say_goodbye() -> None:
            await stop.wait()
            self._is_stopping = True
            self._everyone_back()

        self.started.set()
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(self._subscriber.run(stop))
            tasks.create_task(say_goodbye())
