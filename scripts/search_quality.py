"""How good is searching by words, by meaning, and by both? Run it with make quality-search.

tools/quality/searches.yaml --> a collection of its own in the local Qdrant
                            --> each search in four ways --> how much of it was found
"""

import argparse
import asyncio
import sys
import uuid
from collections import defaultdict
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from statistics import mean
from typing import Any
from uuid import UUID

import yaml
from frikkinwave_service.models import Models, Pretend
from qdrant_client import models
from search_service.documents import Found, Place, profile_text
from search_service.index import MEANING, WORDS, Index, these, words
from search_service.searching import Asked, filters, find, question, rank
from search_service.understanding import (
    GENRES,
    INSTRUCTIONS,
    INSTRUMENTS,
    SCHEMA,
    Understood,
    guess,
)
from search_service.words import split

from scripts.real_models import ROOT, Saved, agree, open_real

FIRST = 10  # what somebody sees without scrolling much
WAYS = ["words", "meaning", "both", "both, with filters"]
SPACE = UUID("6b1c3a52-3d0e-4c57-8f0e-2f1f0c6f7a10")


def number(name: str) -> UUID:
    return uuid.uuid5(SPACE, name)


def documents(data: dict[str, Any], now: datetime) -> list[Found]:
    places = {who["id"]: Place(who["city"], who["country"]) for who in data["people"]}
    found = []
    for who in data["people"]:
        plays, genres = who.get("plays", []), who.get("genres", [])
        found.append(
            Found(
                id=number(who["id"]),
                kind=who["kind"],
                version=1,
                made_at=now,
                text=profile_text(who["name"], who["bio"], plays, genres, places[who["id"]]),
                card={},
                place=places[who["id"]],
                instruments=[INSTRUMENTS[name.casefold()].id for name in plays],
                genres=[GENRES[name.casefold()].id for name in genres],
            )
        )
    for thing in data["things"]:
        found.append(
            Found(
                id=number(thing["id"]),
                kind=thing["kind"],
                version=1,
                made_at=now,
                text="\n".join(part for part in (thing.get("title"), thing["text"]) if part),
                card={},
                place=places.get(thing.get("by", ""), Place(country=thing.get("country"))),
                genres=[GENRES[name.casefold()].id for name in thing.get("genres", [])],
                expires_at=now + timedelta(days=30),
            )
        )
    return found


async def fill(index: Index, found: Sequence[Found], vectors: Sequence[list[float]]) -> None:
    for one in found:
        payload = {
            "kind": one.kind,
            "instrument_ids": one.instruments,
            "genre_ids": one.genres,
            "active_at": one.made_at.isoformat(),
            "expires_at": one.expires_at.isoformat() if one.expires_at else None,
            "hidden": False,
            **(one.place or Place()).fields(),
        }
        await index.put(one.id, payload, one.text, None)
    everything = dict(zip((one.id for one in found), vectors, strict=True))
    await index.add_meaning(everything, models.Filter(must=[these(everything)]))


async def in_every_way(
    index: Index, query: str, vector: list[float], understood: Understood, least: float
) -> dict[str, list[UUID]]:
    now, nowhere = datetime.now(UTC), Place()
    free, filtered = (filters(Asked(), one, now) for one in (Understood(), understood))
    by_words = question(words(split(query, searching=True)), WORDS, free[0])
    (only_words,) = await index.query(by_words)
    (only_meaning,) = await index.query(question(vector, MEANING, free[0], least))
    return {
        "words": rank([only_words], nowhere, now),
        "meaning": rank([only_meaning], nowhere, now),
        "both": await find(index, query, free, vector, nowhere, now, least),
        "both, with filters": await find(index, query, filtered, vector, nowhere, now, least),
    }


def share_found(wanted: set[UUID], order: list[UUID]) -> float:
    return len(wanted & set(order[:FIRST])) / len(wanted)


def first_good(wanted: set[UUID], order: list[UUID]) -> float:
    """1 if the first result is good, 1/2 if only the second is, and so on."""
    return next((1 / place for place, one in enumerate(order[:FIRST], 1) if one in wanted), 0.0)


async def measure(ai: Models, data: dict[str, Any], leasts: list[float], *, verbose: bool) -> None:
    found = documents(data, datetime.now(UTC))
    names = {number(one["id"]): one["id"] for one in data["people"] + data["things"]}
    searches = data["searches"]
    vectors = await ai.embed([one.text for one in found])
    asked = await ai.embed([one["q"] for one in searches])
    answers = [
        Understood.of(await ai.answer("query_understanding", INSTRUCTIONS, one["q"], SCHEMA))
        for one in searches
    ]
    async with Index("http://127.0.0.1:16333", f"quality_{uuid.uuid4().hex}", patience=30) as index:
        await index.prepare(shards=1, copies=1)
        try:
            await fill(index, found, vectors)
            for least in leasts:
                scores: dict[tuple[str, str], list[tuple[float, float]]] = defaultdict(list)
                shown = 0
                for one, vector, understood in zip(searches, asked, answers, strict=True):
                    wanted = {number(name) for name in one["find"]}
                    orders = await in_every_way(index, one["q"], vector, understood, least)
                    shown += len(orders[WAYS[-1]])
                    for way, order in orders.items():
                        score = share_found(wanted, order), first_good(wanted, order)
                        scores[one["group"], way].append(score)
                        scores["all", way].append(score)
                    order = orders[WAYS[-1]]
                    if verbose and share_found(wanted, order) < 1:
                        missed = [names[each] for each in wanted - set(order[:FIRST])]
                        got = [names[each] for each in order[:4]]
                        print(f"  {one['q']!r}: missed {missed}, got {got}, {understood.shown()}")
                table(scores, least, shown / len(searches))
        finally:
            await index.drop()


def table(
    scores: dict[tuple[str, str], list[tuple[float, float]]], least: float, shown: float
) -> None:
    print(f"\nLeast alike {least}. {shown:.0f} results on average with everything on.")
    print("Found in the first 10 / how early the first good one is (1 = always first)")
    print(f"{'':12}{'searches':>9}" + "".join(f"{way:>21}" for way in WAYS))
    for group in dict.fromkeys(group for group, _ in scores):
        cells = []
        for way in WAYS:
            rows = scores[group, way]
            cells.append(f"{mean(r[0] for r in rows):.0%} / {mean(r[1] for r in rows):.2f}")
        count = len(scores[group, WAYS[0]])
        print(f"{group:12}{count:>9}" + "".join(f"{cell:>21}" for cell in cells))


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", choices=["pretend", "openai"], default="pretend")
    parser.add_argument("--yes", action="store_true", help="really pay for it")
    parser.add_argument("--least", default="0.25", help="several, with commas between")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()
    data = yaml.safe_load((ROOT / "tools/quality/searches.yaml").read_text())
    leasts = [float(one) for one in args.least.split(",")]
    if args.model == "pretend":
        print("With the pretended model, which understands nothing. Only checks this script.")
        await measure(Pretend(guess), data, leasts, verbose=args.verbose)
        return
    real, ledger = open_real()
    async with real:
        saved = Saved(real)
        queries = [one["q"] for one in data["searches"]]
        texts = [one.text for one in documents(data, datetime.now(UTC))]
        reading = [("query_understanding", INSTRUCTIONS, query, SCHEMA) for query in queries]
        agree(saved.price(texts + queries, reading), ledger, yes=args.yes)
        await measure(saved, data, leasts, verbose=args.verbose)
        print(f"\nSpent so far: ${ledger.spent:.4f}", file=sys.stderr)


if __name__ == "__main__":
    asyncio.run(main())
