"""Turns waiting texts into numbers that hold their meaning, many at once.

Apart from the events, so that a slow or expensive model never delays them. While it is
down, new things are found by their words.

Several pods can do this. Each marks what it takes, so that nothing is paid for twice.
"""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from uuid import UUID

from frikkinwave_service.errors import Unavailable
from frikkinwave_service.logs import Log
from frikkinwave_service.models import BadAnswer, Models
from frikkinwave_service.waiting import Backoff, pause
from qdrant_client import models

from search_service.index import Index, before, match, these

log = Log(__name__)
AT_ONCE = 100
TAKEN_FOR = timedelta(minutes=1)  # then its pod has probably crashed


class Meaning:
    def __init__(self, index: Index, model: Models, *, every: float = 0.5) -> None:
        self.started = asyncio.Event()
        self._index = index
        self._model = model
        self._every = every

    async def run(self, stop: asyncio.Event) -> None:
        self.started.set()
        backoff, delay = Backoff(), 0.0
        while not await pause(delay, stop):
            try:
                done = await self.work()
            except Unavailable as error:
                delay = backoff.next()
                log.warning("Waiting to learn what texts mean", error, retry_in_s=delay)
            else:
                backoff = Backoff()
                delay = 0 if done else self._every

    async def work(self) -> int:
        """Returns how many texts it worked on."""
        now = datetime.now(UTC)
        free = models.Filter(
            must=[match("waiting", True)],
            should=[
                models.IsEmptyCondition(is_empty=models.PayloadField(key="taken_at")),
                before("taken_at", now - TAKEN_FOR),
            ],
        )
        found = await self._index.matching(free, AT_ONCE)
        if not found:
            return 0
        mine = str(uuid.uuid4())
        taken = {"taken_by": mine, "taken_at": now.isoformat()}
        await self._index.change(
            taken, models.Filter(must=[these(found), *_list(free.must)], should=free.should)
        )
        loaded = await self._index.load(list(found))
        texts = {
            one: (payload["text"], payload["text_hash"])
            for one, payload in loaded.items()
            if payload.get("taken_by") == mine
        }
        try:
            await self._learn(texts)
        except Unavailable:
            await self._index.change({"taken_at": None}, _still(texts))
            raise
        return len(found)

    async def _learn(self, texts: dict[UUID, tuple[str, str]]) -> None:
        if not texts:
            return
        try:
            vectors = await self._model.embed([text for text, _ in texts.values()])
        except BadAnswer:
            if len(texts) > 1:
                # One of them is bad. Alone, the others still succeed.
                for one, text in texts.items():
                    await self._learn({one: text})
                return
            log.error("The model cannot take a text", point_id=str(next(iter(texts))))
        else:
            await self._index.add_meaning(dict(zip(texts, vectors, strict=True)), _still(texts))
        await self._index.change({"waiting": False, "taken_at": None}, _still(texts))


def _still(texts: dict[UUID, tuple[str, str]]) -> models.Filter:
    """Only where the text has not changed meanwhile."""
    return models.Filter(
        should=[
            models.Filter(must=[these([one]), match("text_hash", text_hash)])
            for one, (_, text_hash) in texts.items()
        ]
    )


def _list(conditions: object) -> list[models.Condition]:
    return conditions if isinstance(conditions, list) else []
