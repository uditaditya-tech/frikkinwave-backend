"""Checks the running Compose setup. Start it first with `make up`."""

import uuid
from pathlib import Path

import psycopg
import pytest
import redis
import yaml
from confluent_kafka.admin import AdminClient
from qdrant_client import QdrantClient

ROOT = Path(__file__).parent.parent.parent
CORE = ["auth", "profile", "social", "concert", "opportunity", "news"]
ACTIVITY = ["feed", "chat", "notification"]
# (service, direct port, PgBouncer port)
SERVICES = [(s, 15432, 16432) for s in CORE] + [(s, 15433, 16433) for s in ACTIVITY]


def password(name: str) -> str:
    lines = (ROOT / ".env").read_text().splitlines()
    return dict(line.split("=", 1) for line in lines if "=" in line)[name]


def connect(service: str, port: int, database: str) -> psycopg.Connection:
    return psycopg.connect(
        host="127.0.0.1",
        port=port,
        user=service,
        password=password(f"{service.upper()}_DB_PASSWORD"),
        dbname=database,
        connect_timeout=5,
    )


@pytest.mark.parametrize(("service", "direct", "pooled"), SERVICES)
def test_service_can_use_its_own_database(service: str, direct: int, pooled: int) -> None:
    for port in (direct, pooled):
        with connect(service, port, service) as conn:
            conn.execute("CREATE TABLE stack_check (id int)")
            conn.execute("DROP TABLE stack_check")
            row = conn.execute("SELECT current_user, current_database()").fetchone()
            assert row == (service, service)


@pytest.mark.parametrize(("service", "direct", "pooled"), SERVICES)
def test_service_cannot_open_another_database(service: str, direct: int, pooled: int) -> None:
    neighbours = CORE if service in CORE else ACTIVITY
    for database in [*(n for n in neighbours if n != service), "postgres"]:
        for port in (direct, pooled):
            with pytest.raises(psycopg.OperationalError, match="permission denied"):
                connect(service, port, database)


def test_wrong_password_is_refused() -> None:
    with pytest.raises(psycopg.OperationalError):
        psycopg.connect(
            host="127.0.0.1", port=16432, user="auth", password=uuid.uuid4().hex, dbname="auth"
        )


@pytest.mark.parametrize(("port", "policy"), [(16379, "allkeys-lru"), (16380, "noeviction")])
def test_redis_answers_with_the_right_eviction_policy(port: int, policy: str) -> None:
    client = redis.Redis(host="127.0.0.1", port=port, decode_responses=True)
    assert client.ping()
    assert client.config_get("maxmemory-policy") == {"maxmemory-policy": policy}


def test_kafka_has_every_topic() -> None:
    wanted = yaml.safe_load((ROOT / "contracts/kafka/topics.yaml").read_text())["topics"]
    admin = AdminClient({"bootstrap.servers": "127.0.0.1:19092"})
    found = admin.list_topics(timeout=10).topics
    assert {name: len(found[name].partitions) for name in wanted if name in found} == {
        name: topic["partitions"] for name, topic in wanted.items()
    }


def test_qdrant_answers() -> None:
    client = QdrantClient(url="http://127.0.0.1:16333", timeout=10)
    assert isinstance(client.get_collections().collections, list)
