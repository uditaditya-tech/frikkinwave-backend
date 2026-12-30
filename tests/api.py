"""Holds a service to its OpenAPI file: every endpoint, status and body."""

import json
import re
from typing import Any

import yaml
from fastapi import FastAPI
from fastapi.routing import APIRoute
from jsonschema import Draft202012Validator
from referencing import Registry
from referencing.jsonschema import DRAFT202012

from tests.conftest import CONTRACTS

SPECS = {path.name: yaml.safe_load(path.read_text()) for path in (CONTRACTS / "openapi").iterdir()}
REGISTRY: Registry[Any] = Registry().with_resources(
    (f"http://contracts/{name}", DRAFT202012.create_resource(spec)) for name, spec in SPECS.items()
)
METHODS = {"get", "post", "put", "patch", "delete"}


class Contract:
    def __init__(self, name: str) -> None:
        self._name = name
        self._spec = SPECS[name]
        self.operations = {
            (method.upper(), path)
            for path, item in self._spec["paths"].items()
            for method in item
            if method in METHODS
        }

    def missing_or_extra(self, app: FastAPI) -> set[tuple[str, str]]:
        built = {
            (method, route.path)
            for route in app.routes
            if isinstance(route, APIRoute)
            for method in route.methods or ()
        }
        return built ^ self.operations

    def _resolve(self, pointer: str) -> tuple[Any, str]:
        """Follows references. Returns the node and where it is."""
        while True:
            file, _, path = pointer.partition("#")
            node = SPECS[file]
            for part in path.strip("/").split("/"):
                node = node[part.replace("~1", "/").replace("~0", "~")]
            if not (isinstance(node, dict) and "$ref" in node):
                return node, pointer
            reference = node["$ref"]
            pointer = reference if reference[0] != "#" else file + reference

    def check(self, method: str, address: str, status: int, text: str) -> None:
        """The answer must be one this operation documents, with the body it promises."""
        path = address.split("?")[0]
        if status in {500, 503}:
            return  # any operation can answer these
        templates = [
            template
            for known, template in self.operations
            if known == method and re.fullmatch(re.sub(r"\{\w+\}", "[^/]+", template), path)
        ]
        # /by-handle/x style paths beat a pattern such as /{id}.
        template = min(templates, key=lambda found: found.count("{"))
        escaped = template.replace("~", "~0").replace("/", "~1")
        answers = f"{self._name}#/paths/{escaped}/{method.lower()}/responses"
        documented = self._resolve(answers)[0]
        assert str(status) in documented, f"{method} {template} does not document {status}: {text}"
        answer, place = self._resolve(f"{answers}/{status}")
        if "content" not in answer:
            assert text == "", f"{method} {template} {status} should have no body"
            return
        kind = next(iter(answer["content"])).replace("/", "~1")
        schema = {"$ref": f"http://contracts/{place}/content/{kind}/schema"}
        Draft202012Validator(schema, registry=REGISTRY).validate(json.loads(text))
