"""What a request and a socket frame have in common: ask Profile, save, tell both sides."""

from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID

from frikkinwave_service.database import Database
from frikkinwave_service.live import Publisher

from chat_service import messages
from chat_service.access import Access, People
from chat_service.sockets import NO_SOCKET, channel, packed

type Later = Callable[[], Awaitable[None]]


async def _nothing() -> None:
    pass


class Talking:
    def __init__(self, database: Database, access: Access, live: Publisher) -> None:
        self._database = database
        self._access = access
        self._live = live

    async def send(
        self,
        user: UUID,
        acting: UUID,
        to: UUID,
        client_message_id: UUID,
        body: str,
        *,
        socket: UUID = NO_SOCKET,
    ) -> tuple[dict[str, Any], Later]:
        """The saved message, and what to do after telling its sender. While Redis is
        down that takes a moment, and the sender should not wait for it.
        """
        people = await self._access.write(user, acting, to)
        async with self._database.transaction() as conn:
            sent = await messages.send(conn, user, acting, to, client_message_id, body, people)
        shown = messages.show(sent.row, user, acting)
        if not sent.is_new:
            return shown, _nothing

        async def deliver() -> None:
            await self._live.publish(
                (
                    channel(one),
                    packed(
                        socket,
                        {
                            "type": "message",
                            "profile_id": str(side),
                            "message": messages.show(sent.row, one, side),
                        },
                    ),
                )
                for side, users in people.items()
                for one in users
            )

        return shown, deliver

    async def reply(
        self,
        user: UUID,
        acting: UUID,
        talk: UUID,
        client_message_id: UUID,
        body: str,
        *,
        socket: UUID,
    ) -> tuple[dict[str, Any], Later]:
        async with self._database.transaction() as conn:
            other = (await messages.find(conn, talk, acting))["other"]
        return await self.send(user, acting, other, client_message_id, body, socket=socket)

    async def read(self, user: UUID, acting: UUID, talk: UUID, seq: int) -> None:
        await self._access.act(user, acting)
        async with self._database.transaction() as conn:
            await messages.read(conn, user, acting, talk, seq)

    async def delete(self, user: UUID, acting: UUID, talk: UUID, seq: int) -> Later:
        await self._access.act(user, acting)
        async with self._database.transaction() as conn:
            other = await messages.delete(conn, acting, talk, seq)
        if other is None:
            return _nothing

        async def deliver() -> None:
            people: People = await self._access.people([acting, other])
            frame = {"type": "deleted", "conversation_id": str(talk), "seq": seq}
            everyone = {one for users in people.values() for one in users}
            await self._live.publish((channel(one), packed(NO_SOCKET, frame)) for one in everyone)

        return deliver
