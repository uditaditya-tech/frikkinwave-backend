"""Asking the real model from this Mac, for quality runs only.

It costs real money, so: the price is shown first, nothing happens without --yes, every
answer is kept, so that a repeated run is free, and there is a limit for all runs together.
"""

import json
import sys
from collections.abc import Sequence
from hashlib import sha256
from pathlib import Path
from typing import Any

from frikkinwave_service.models import OpenAi, Schema, StoredKey

ROOT = Path(__file__).parent.parent
FOLDER = ROOT / ".secrets"
MOST = 0.55  # dollars, about 50 rupees, for all runs together


def from_env(name: str) -> str:
    lines = (ROOT / ".env").read_text().splitlines()
    return dict(line.split("=", 1) for line in lines if "=" in line).get(name, "").strip()


class Ledger:
    """What was ever spent from this Mac."""

    def __init__(self, path: Path = FOLDER / "model-spending.json", most: float = MOST) -> None:
        self._path = path
        self._most = most

    @property
    def spent(self) -> float:
        if not self._path.exists():
            return 0.0
        return float(json.loads(self._path.read_text())["dollars"])

    async def pay(self, dollars: float) -> None:
        """Written down before the call, so that a crash never hides a cost."""
        total = self.spent + dollars
        if total > self._most:
            sys.exit(f"Stopped: this would make ${total:.3f}, and the limit is ${self._most}")
        self._path.write_text(json.dumps({"dollars": total}))


class Saved:
    """Asks each thing only once, ever."""

    def __init__(self, model: OpenAi, path: Path = FOLDER / "model-answers.jsonl") -> None:
        self._model = model
        self._path = path
        self._known: dict[str, Any] = {}
        if path.exists():
            for line in path.read_text().splitlines():
                row = json.loads(line)
                self._known[row["key"]] = row["answer"]

    def price(
        self, texts: Sequence[str], questions: Sequence[tuple[str, str, str, Schema]]
    ) -> float:
        """Of what is not known yet. The real price is lower."""
        new = [text for text in texts if self._key("embed", text) not in self._known]
        return (self._model.price_to_embed(new) if new else 0) + sum(
            self._model.price_to_answer(instructions, text, schema)
            for task, instructions, text, schema in questions
            if self._key(task, instructions, text, schema) not in self._known
        )

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        new = sorted({text for text in texts if self._key("embed", text) not in self._known})
        for start in range(0, len(new), 100):
            some = new[start : start + 100]
            for text, vector in zip(some, await self._model.embed(some), strict=True):
                self._keep(self._key("embed", text), vector)
        return [self._known[self._key("embed", text)] for text in texts]

    async def answer(self, task: str, instructions: str, text: str, schema: Schema) -> Any:
        key = self._key(task, instructions, text, schema)
        if key not in self._known:
            self._keep(key, await self._model.answer(task, instructions, text, schema))
        return self._known[key]

    def _key(self, *parts: object) -> str:
        return sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()

    def _keep(self, key: str, answer: object) -> None:
        self._known[key] = answer
        with self._path.open("a") as file:
            file.write(json.dumps({"key": key, "answer": answer}) + "\n")


def open_real() -> tuple[OpenAi, Ledger]:
    key = from_env("OPENAI_API_KEY")
    if not key:
        sys.exit("OPENAI_API_KEY in .env is empty")
    ledger = Ledger()
    return OpenAi(StoredKey(key), ledger, patience=60, rest=0), ledger


def agree(price: float, ledger: Ledger, *, yes: bool) -> None:
    print(f"At most ${price:.4f} for this run. Spent so far: ${ledger.spent:.4f} of ${MOST}.")
    if price and not yes:
        sys.exit("Nothing was asked. Run it again with YES=1 to pay for it.")
