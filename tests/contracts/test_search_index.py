"""Builds the index described in contracts/qdrant/search.yaml in a real Qdrant."""

import datetime as dt
import uuid
from collections.abc import Iterator

import pytest
import yaml
from qdrant_client import QdrantClient, models
from testcontainers.core.container import DockerContainer
from testcontainers.core.wait_strategies import HttpWaitStrategy

from tests.contracts.conftest import CONTRACTS, image

INDEX = yaml.safe_load((CONTRACTS / "qdrant/search.yaml").read_text())
INDEX_TYPES = {
    "keyword": models.PayloadSchemaType.KEYWORD,
    "uuid": models.PayloadSchemaType.UUID,
    "uuid[]": models.PayloadSchemaType.UUID,
    "datetime": models.PayloadSchemaType.DATETIME,
}


def catalog(name: str, item: str) -> str:
    items = yaml.safe_load((CONTRACTS / f"catalog/{name}.yaml").read_text())["items"]
    return str(next(entry["id"] for entry in items if entry["name"] == item))


@pytest.fixture(scope="module")
def client() -> Iterator[QdrantClient]:
    container = DockerContainer(image("qdrant")).with_exposed_ports(6333)
    with container.waiting_for(HttpWaitStrategy(6333, "/readyz")) as running:
        url = f"http://{running.get_container_host_ip()}:{running.get_exposed_port(6333)}"
        yield QdrantClient(url=url, timeout=30)


def test_hybrid_search_filters_and_merges(client: QdrantClient) -> None:
    name = INDEX["collection"]
    client.create_collection(
        name,
        vectors_config={
            "dense": models.VectorParams(
                size=3,  # made-up vectors; the real size comes with the model at step 9
                distance=models.Distance(INDEX["vectors"]["dense"]["distance"]),
            )
        },
        sparse_vectors_config={
            "keywords": models.SparseVectorParams(
                modifier=models.Modifier(INDEX["sparse_vectors"]["keywords"]["modifier"])
            )
        },
        shard_number=INDEX["shard_number"],
    )
    for field, rule in INDEX["payload"].items():
        if rule["index"]:
            client.create_payload_index(name, field, INDEX_TYPES[rule["type"]], wait=True)

    drums, guitar = catalog("instruments", "Drums"), catalog("instruments", "Electric guitar")
    match = {"kind": "musician", "instrument_ids": [drums], "city_key": "noida"}
    near, far = [1.0, 0.0, 0.0], [0.0, 0.0, 1.0]
    said, unsaid = [1, 2], [9]
    documents = {
        "both": (near, said, match),
        "meaning only": ([0.9, 0.1, 0.0], unsaid, match),
        "words only": (far, said, match),
        "wrong city": (near, said, match | {"city_key": "tokyo"}),
        "wrong instrument": (near, said, match | {"instrument_ids": [guitar]}),
        "expired": (near, said, match | {"expires_at": "2020-01-01T00:00:00Z"}),
    }
    points = [
        models.PointStruct(
            id=str(uuid.uuid4()),
            vector={
                "dense": dense,
                "keywords": models.SparseVector(indices=words, values=[1.0] * len(words)),
            },
            payload=payload | {"name": label},
        )
        for label, (dense, words, payload) in documents.items()
    ]
    for _ in range(2):  # writing twice must add nothing
        client.upsert(name, points, wait=True)
    assert client.count(name).count == len(documents)

    only = models.Filter(
        must=[
            models.FieldCondition(key="instrument_ids", match=models.MatchAny(any=[drums])),
            models.FieldCondition(key="city_key", match=models.MatchValue(value="noida")),
        ],
        must_not=[
            models.FieldCondition(
                key="expires_at",
                range=models.DatetimeRange(lt=dt.datetime(2026, 1, 1, tzinfo=dt.UTC)),
            )
        ],
    )
    words_query = models.SparseVector(indices=said, values=[1.0, 1.0])
    found = client.query_points(
        name,
        prefetch=[
            models.Prefetch(query=near, using="dense", filter=only, limit=100),
            models.Prefetch(query=words_query, using="keywords", filter=only, limit=100),
        ],
        query=models.FusionQuery(fusion=models.Fusion.RRF),
        with_payload=True,
    ).points
    names = [point.payload["name"] for point in found if point.payload]
    assert names[0] == "both"
    assert set(names) == {"both", "meaning only", "words only"}
