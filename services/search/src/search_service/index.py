"""The index in Qdrant, as designed in contracts/qdrant/search.yaml.

It is Search's only store. Everything in it can be sent again by the services that own it.

    hidden   the profile behind it is hidden for now. It stays, because that can be undone.
    gone_at  it was deleted. Only this mark is left, so that an older copy arriving late
             does not bring it back.
    waiting  its text is not turned into numbers yet. Found by its words until then.
"""

from collections.abc import Awaitable, Iterable, Sequence
from datetime import UTC, datetime, timedelta
from types import TracebackType
from typing import Any, Self
from uuid import UUID

from frikkinwave_service.errors import Unavailable
from frikkinwave_service.models import DIMENSIONS
from qdrant_client import AsyncQdrantClient, models
from qdrant_client.http.exceptions import (
    ApiException,
    ResponseHandlingException,
    UnexpectedResponse,
)

from search_service.words import split

ALIAS = "search"
MEANING, WORDS = "dense", "keywords"
PROFILES = ["musician", "band", "jampad", "venue"]
INDEXED = {
    "kind": models.PayloadSchemaType.KEYWORD,
    "author_id": models.PayloadSchemaType.UUID,
    "instrument_ids": models.PayloadSchemaType.UUID,
    "genre_ids": models.PayloadSchemaType.UUID,
    "city_key": models.PayloadSchemaType.KEYWORD,
    "country": models.PayloadSchemaType.KEYWORD,
    "active_at": models.PayloadSchemaType.DATETIME,
    "expires_at": models.PayloadSchemaType.DATETIME,
    "gone_at": models.PayloadSchemaType.DATETIME,
    "hidden": models.PayloadSchemaType.BOOL,
    "waiting": models.PayloadSchemaType.BOOL,
}
# Longer than Kafka keeps any event, so nothing older can still arrive.
FORGET_AFTER = timedelta(days=14)


def words(text: str) -> models.Document:
    """Already split. Qdrant counts them, and how rare each one is."""
    return models.Document(
        text=text,
        model="qdrant/bm25",
        options={"tokenizer": "whitespace", "language": "none"},
    )


def match(key: str, value: str | bool) -> models.FieldCondition:
    return models.FieldCondition(key=key, match=models.MatchValue(value=value))


def any_of(key: str, values: Iterable[object]) -> models.FieldCondition:
    return models.FieldCondition(
        key=key, match=models.MatchAny(any=[str(value) for value in values])
    )


def before(key: str, moment: datetime) -> models.FieldCondition:
    return models.FieldCondition(key=key, range=models.DatetimeRange(lt=moment))


def older_than(version: int) -> models.FieldCondition:
    return models.FieldCondition(key="version", range=models.Range(lt=version))


def these(ids: Iterable[UUID]) -> models.HasIdCondition:
    return models.HasIdCondition(has_id=[str(one) for one in ids])


class Index:
    def __init__(self, address: str, collection: str = ALIAS, *, patience: int = 5) -> None:
        self.collection = collection
        self._client = AsyncQdrantClient(
            url=address,
            timeout=patience,
            check_compatibility=False,
            cloud_inference=True,  # Qdrant splits texts into words, not this program
        )

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self, _: type[BaseException] | None, __: BaseException | None, ___: TracebackType | None
    ) -> None:
        await self._client.close()

    # --- Setting up ---

    async def prepare(self, *, shards: int, copies: int) -> None:
        """Can run again at any time."""
        if not await _ask(self._client.collection_exists(self.collection)):
            try:
                await _ask(
                    self._client.create_collection(
                        self.collection,
                        vectors_config={
                            MEANING: models.VectorParams(
                                size=DIMENSIONS, distance=models.Distance.COSINE, on_disk=True
                            )
                        },
                        # A rough copy, a quarter of the size, stays in memory and finds
                        # the candidates. The exact ones on disk then put them in order.
                        quantization_config=models.ScalarQuantization(
                            scalar=models.ScalarQuantizationConfig(
                                type=models.ScalarType.INT8, quantile=0.99, always_ram=True
                            )
                        ),
                        sparse_vectors_config={
                            WORDS: models.SparseVectorParams(modifier=models.Modifier.IDF)
                        },
                        shard_number=shards,
                        replication_factor=copies,
                    )
                )
            except UnexpectedResponse as error:
                if error.status_code != 409:  # another one was faster
                    raise
        for field, kind in INDEXED.items():
            await _ask(self._client.create_payload_index(self.collection, field, kind))
        if not await self._alias():
            await self.switch()

    async def switch(self) -> None:
        """From now on, people search this collection."""
        steps: list[models.AliasOperations] = []
        if await self._alias():
            steps.append(
                models.DeleteAliasOperation(delete_alias=models.DeleteAlias(alias_name=ALIAS))
            )
        steps.append(
            models.CreateAliasOperation(
                create_alias=models.CreateAlias(collection_name=self.collection, alias_name=ALIAS)
            )
        )
        await _ask(self._client.update_collection_aliases(steps))

    async def drop(self) -> None:
        """Only for collections of tests and measurements."""
        await _ask(self._client.delete_collection(self.collection))

    async def _alias(self) -> str | None:
        found = await _ask(self._client.get_aliases())
        return next((a.collection_name for a in found.aliases if a.alias_name == ALIAS), None)

    # --- Reading ---

    async def load(self, ids: Sequence[UUID]) -> dict[UUID, dict[str, Any]]:
        """An empty field may be missing: when only fields change, Qdrant drops those."""
        if not ids:
            return {}
        found = await _ask(
            self._client.retrieve(self.collection, [str(one) for one in ids], with_payload=True)
        )
        return {UUID(str(one.id)): one.payload or {} for one in found}

    async def query(self, *requests: models.QueryRequest) -> list[list[models.ScoredPoint]]:
        found = await _ask(self._client.query_batch_points(self.collection, requests))
        return [one.points for one in found]

    async def matching(self, wanted: models.Filter, limit: int) -> dict[UUID, dict[str, Any]]:
        found, _ = await _ask(
            self._client.scroll(self.collection, wanted, limit=limit, with_payload=True)
        )
        return {UUID(str(one.id)): one.payload or {} for one in found}

    # --- Writing ---

    async def put(
        self, point: UUID, payload: dict[str, Any], text: str, only_if: models.Filter | None
    ) -> None:
        """Replaces what is there, if it fits only_if."""
        vector: dict[str, Any] = {WORDS: words(split(text))} if text else {}
        await _ask(
            self._client.upsert(
                self.collection,
                [models.PointStruct(id=str(point), vector=vector, payload=payload)],
                wait=True,
                update_filter=only_if,
            )
        )

    async def change(self, payload: dict[str, Any], where: models.Filter) -> None:
        """Changes these fields and leaves the others."""
        await _ask(self._client.set_payload(self.collection, payload, where, wait=True))

    async def add_meaning(self, vectors: dict[UUID, list[float]], only_if: models.Filter) -> None:
        points = [
            models.PointVectors(id=str(one), vector={MEANING: vector})
            for one, vector in vectors.items()
        ]
        await _ask(
            self._client.update_vectors(self.collection, points, wait=True, update_filter=only_if)
        )

    async def remove(self, where: models.Filter) -> None:
        await _ask(
            self._client.delete(self.collection, models.FilterSelector(filter=where), wait=True)
        )

    async def clean(self) -> None:
        """What nobody can find any more, and marks of deleted things."""
        old = datetime.now(UTC) - FORGET_AFTER
        await self.remove(models.Filter(should=[before("expires_at", old), before("gone_at", old)]))


async def _ask[T](question: Awaitable[T]) -> T:
    try:
        return await question
    except ResponseHandlingException as error:
        raise Unavailable from error  # no connection, or too slow
    except UnexpectedResponse as error:
        if error.status_code == 429 or (error.status_code or 500) >= 500:
            raise Unavailable from error
        raise
    except ApiException as error:
        raise Unavailable from error
