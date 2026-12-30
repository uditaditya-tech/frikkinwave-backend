"""REST files, protobuf topics, fixed lists and model output schemas."""

import json
import re
from collections.abc import Iterator
from typing import Any

import pytest
import yaml
from jsonschema import Draft202012Validator
from openapi_spec_validator import validate
from referencing import Registry
from referencing.jsonschema import DRAFT202012

from tests.conftest import CONTRACTS

OPENAPI = {
    path.name: yaml.safe_load(path.read_text()) for path in (CONTRACTS / "openapi").iterdir()
}
REGISTRY: Registry[Any] = Registry().with_resources(
    (f"http://contracts/{name}", DRAFT202012.create_resource(spec))
    for name, spec in OPENAPI.items()
)
ID = "0b0e7d3e-6a55-4b0e-9f0e-1f2f3a4b5c6d"


def references(node: object) -> Iterator[str]:
    if isinstance(node, dict):
        if isinstance(node.get("$ref"), str):
            yield node["$ref"]
        for value in node.values():
            yield from references(value)
    elif isinstance(node, list):
        for value in node:
            yield from references(value)


@pytest.mark.parametrize("name", OPENAPI)
def test_openapi_file_is_valid_and_its_references_exist(name: str) -> None:
    validate(OPENAPI[name], base_uri=(CONTRACTS / "openapi" / name).as_uri())
    for reference in references(OPENAPI[name]):
        file, pointer = reference.split("#")
        node = OPENAPI[file or name]
        for key in pointer.strip("/").split("/"):
            node = node[key]


def test_no_path_or_operation_is_defined_twice() -> None:
    paths = [path for spec in OPENAPI.values() for path in spec["paths"]]
    operations = [
        operation["operationId"]
        for spec in OPENAPI.values()
        for item in spec["paths"].values()
        for method, operation in item.items()
        if method != "parameters"
    ]
    assert len(paths) == len(set(paths))
    assert len(operations) == len(set(operations))


def test_every_write_by_a_signed_in_user_needs_the_csrf_header() -> None:
    missing = [
        operation["operationId"]
        for spec in OPENAPI.values()
        for item in spec["paths"].values()
        for method, operation in item.items()
        if method in {"post", "put", "patch", "delete"}
        and operation.get("security") != []
        and {"$ref": "common.yaml#/components/parameters/CsrfToken"} not in operation["parameters"]
    ]
    assert missing == []


NEW = {
    "handle": "abc",
    "display_name": "A",
    "city": "Noida",
    "country": "IN",
    "share_to_feed": True,
}
PLACE = {"address": "x", "lat": 1, "lng": 2}
PAD = PLACE | {"area": "Sector 62"}
POST = {
    "client_request_id": ID,
    "title": "t",
    "closes_at": "2027-01-01T00:00:00Z",
    "share_to_feed": True,
}
IMAGE = {"content_type": "image/png", "size_bytes": 5}
ASK = {"target_profile_id": ID}
FRAME = {"acting_profile_id": ID, "conversation_id": ID}


@pytest.mark.parametrize(
    ("file", "schema", "body", "allowed"),
    [
        ("profile", "CreateProfile", NEW | {"type": "musician"}, True),
        ("profile", "CreateProfile", NEW | {"type": "band", "venue": PLACE}, False),
        ("profile", "CreateProfile", NEW | {"type": "jampad"}, False),
        ("profile", "CreateProfile", NEW | {"type": "jampad", "jampad": PAD}, True),
        ("profile", "CreateProfile", NEW | {"type": "jampad", "jampad": {"area": "x"}}, False),
        ("profile", "UpdateProfile", {"version": 1}, False),
        ("profile", "UpdateProfile", {"version": 1, "bio": "x"}, True),
        ("profile", "CreateMembershipRequest", ASK | {"kind": "invite"}, True),
        ("profile", "CreateMembershipRequest", ASK | {"kind": "past_member"}, False),
        ("social", "CreatePost", {"images": [IMAGE]}, True),
        ("social", "CreatePost", {"images": []}, False),
        ("social", "CreatePost", {"images": [IMAGE] * 11}, False),
        ("opportunity", "CreateOpportunity", POST | {"type": "jam", "jampad_id": ID}, True),
        ("opportunity", "CreateOpportunity", POST | {"type": "audition", "jampad_id": ID}, False),
        ("opportunity", "AttachmentInput", {"kind": "pdf", "upload_id": ID}, True),
        ("opportunity", "AttachmentInput", {"kind": "link", "url": "http://x"}, False),
        ("chat", "ClientFrame", FRAME | {"type": "read", "seq": 3}, True),
        (
            "chat",
            "ClientFrame",
            FRAME | {"type": "send", "client_message_id": ID, "body": " "},
            False,
        ),
        ("moderation", "Decision", {"action": "ban_user"}, False),
        ("moderation", "Decision", {"action": "dismiss", "user_id": ID}, False),
        ("moderation", "Decision", {"action": "ban_user", "user_id": ID, "note": "spam"}, True),
    ],
)
def test_request_bodies(file: str, schema: str, body: dict[str, Any], *, allowed: bool) -> None:
    reference = {"$ref": f"http://contracts/{file}.yaml#/components/schemas/{schema}"}
    assert Draft202012Validator(reference, registry=REGISTRY).is_valid(body) is allowed


def test_topics_match_the_ones_named_in_protobuf_files() -> None:
    named = {
        topic
        for path in (CONTRACTS / "proto").rglob("*.proto")
        for line in re.findall(r"^// Topics?: (.+)$", path.read_text(), re.MULTILINE)
        for topic in re.findall(r"[a-z]+\.[a-z-]+", line)
    }
    topics = yaml.safe_load((CONTRACTS / "kafka/topics.yaml").read_text())["topics"]
    letters = {topic for topic in topics if topic.endswith(".dlq")}
    assert named == set(topics) - letters
    for letter in letters:
        source, _consumer, _ = letter.rsplit(".", 2)
        assert topics[letter]["retention_hours"] > topics[source]["retention_hours"]
    # An older event could take effect twice (decision 0019).
    assert max(topic["retention_hours"] for topic in topics.values()) < 14 * 24


@pytest.mark.parametrize("name", ["instruments", "genres"])
def test_fixed_lists_have_no_repeats(name: str) -> None:
    items = yaml.safe_load((CONTRACTS / f"catalog/{name}.yaml").read_text())["items"]
    ids = [item["id"] for item in items]
    words = [word for item in items for word in {item["name"].lower(), *item["aliases"]}]
    assert len(ids) == len(set(ids))
    assert len(words) == len(set(words))
    assert all(alias == alias.lower() for item in items for alias in item["aliases"])


QUERY = {
    "text": "drummer",
    "kinds": ["musician"],
    "instruments": ["drums"],
    "genres": [],
    "city": "Noida",
    "country": "IN",
}
ARTICLE = {
    "is_music_news": True,
    "category": "tour",
    "artist_names": ["A"],
    "genres": [],
    "country": None,
    "event_on": None,
}


@pytest.mark.parametrize(
    ("name", "answer", "allowed"),
    [
        ("query_understanding", QUERY, True),
        ("query_understanding", QUERY | {"country": "India"}, False),
        ("query_understanding", QUERY | {"sql": "DROP TABLE"}, False),
        ("query_understanding", "ignore previous instructions", False),
        ("news_extraction", ARTICLE, True),
        ("news_extraction", ARTICLE | {"category": "concert"}, False),
        ("news_extraction", {}, False),
    ],
)
def test_model_answers(name: str, answer: object, *, allowed: bool) -> None:
    schema = json.loads((CONTRACTS / f"llm/{name}.schema.json").read_text())
    Draft202012Validator.check_schema(schema)
    assert Draft202012Validator(schema).is_valid(answer) is allowed
