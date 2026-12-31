"""How well are articles labelled, and grouped into stories? Run it with make quality-news.

    fetch:    about 200 real articles --> .secrets/articles.yaml --> somebody labels them
    measure:  labelled articles --> the same steps as in news-job --> how much was right

The real articles are never committed: their texts belong to the publishers.
"""

import argparse
import asyncio
import sys
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from itertools import combinations
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import yaml
from frikkinwave_service.models import BadAnswer, Models, Pretend
from news_service.articles import SEARCHES, Article, NewsData
from news_service.labels import INSTRUCTIONS, SCHEMA, Label, guess, label
from news_service.stories import COMPARED_DAYS, closest

from scripts.real_models import FOLDER, Saved, agree, from_env, open_real

DAYS = 5
FETCHED = FOLDER / "articles.yaml"


async def fetch() -> None:
    """20 of the 200 free requests of a day. The labels are filled in afterwards."""
    if FETCHED.exists():
        sys.exit(f"{FETCHED} exists already. It may hold labels, so it is not replaced")
    if not (key := from_env("NEWSDATA_API_KEY")):
        sys.exit("NEWSDATA_API_KEY in .env is empty")
    # The free plan has nothing from the last 12 hours.
    today = datetime.now(UTC).date()
    by_url: dict[str, Article] = {}
    # A day at a time, as many requests at once as news-job sends. Of 20 at once,
    # NewsData.io refused half.
    for back in range(1, DAYS + 1):
        day = str(today - timedelta(days=back))
        searches = [one | {"from_date": day, "to_date": day} for one in SEARCHES]
        async with NewsData(key, searches=searches) as source:
            by_url |= {one.url: one for one in await source.newest()}
    found = sorted(by_url.values(), key=lambda one: one.published_at)
    rows: list[dict[str, Any]] = [
        {
            "publisher": one.domain,
            "published_at": one.published_at,
            "url": one.url,
            "title": one.title,
            "summary": one.summary,
            "music": None,
            "category": None,
            "artists": [],
            "country": None,
            "story": None,
        }
        for one in found
    ]
    FETCHED.write_text(yaml.safe_dump({"articles": rows}, allow_unicode=True, sort_keys=False))
    print(f"{len(rows)} articles are in {FETCHED}, without labels")


def ratio(part: int, whole: int) -> str:
    return f"{part / whole:.0%} ({part} of {whole})" if whole else "none"


def print_right(name: str, right: int, said: int, true: int) -> None:
    print(f"{name:14}right when said: {ratio(right, said):22} found: {ratio(right, true)}")


def names(some: Iterable[str]) -> set[str]:
    return {name.casefold() for name in some}


def labelling(articles: list[dict[str, Any]], labels: list[Label | None], *, verbose: bool) -> None:
    pairs = list(zip(articles, labels, strict=True))
    both = [(one, said) for one, said in pairs if one["music"] and said and said.is_music]
    said_music = sum(1 for said in labels if said and said.is_music)
    print_right("Is music", len(both), said_music, sum(1 for one in articles if one["music"]))
    artists = [(names(one["artists"]), names(said.artists)) for one, said in both]
    print_right(
        "Artists",
        sum(len(true & said) for true, said in artists),
        sum(len(said) for _, said in artists),
        sum(len(true) for true, _ in artists),
    )
    for field in ("category", "country"):
        right = sum(one[field] == getattr(said, field) for one, said in both)
        print(f"{field.capitalize():14}right: {ratio(right, len(both))}")
    if unread := labels.count(None):
        print(f"{unread} answers did not fit the schema")
    if not verbose:
        return
    for one, said in pairs:
        if bool(said and said.is_music) != one["music"]:
            print(f"  music should be {one['music']}: {one['title']}")
        elif one["music"] and said and said.category != one["category"]:
            print(f"  {said.category} should be {one['category']}: {one['title']}")


def group(articles: list[dict[str, Any]], vectors: list[list[float]], alike: float) -> list[UUID]:
    """As news-job does it, oldest first."""
    stories: list[UUID] = []
    for number, one in enumerate(articles):
        since = one["published_at"] - timedelta(days=COMPARED_DAYS)
        others = [
            (stories[before], vectors[before])
            for before in range(number)
            if articles[before]["published_at"] > since
        ]
        stories.append(closest(vectors[number], others, alike) or uuid4())
    return stories


def grouping(
    articles: list[dict[str, Any]], vectors: list[list[float]], thresholds: list[float]
) -> None:
    """Every two articles count: are they together, and should they be?"""
    both = list(combinations(range(len(articles)), 2))
    true = {(a, b) for a, b in both if articles[a]["story"] == articles[b]["story"]}
    for alike in thresholds:
        stories = group(articles, vectors, alike)
        said = {(a, b) for a, b in both if stories[a] == stories[b]}
        print_right(f"Alike {alike}", len(true & said), len(said), len(true))


async def measure(
    ai: Models, articles: list[dict[str, Any]], thresholds: list[float], *, verbose: bool
) -> None:
    labels: list[Label | None] = []
    for one in articles:
        try:
            labels.append(await label(ai, text(one)))
        except BadAnswer:
            labels.append(None)
    print(f"\nLabels of {len(articles)} articles")
    labelling(articles, labels, verbose=verbose)
    music = [one for one in articles if one["music"]]
    print(f"\nTwo articles in the same story, among {len(music)} about music")
    grouping(music, await ai.embed([text(one) for one in music]), thresholds)


def text(article: dict[str, Any]) -> str:
    return f"{article['title']}\n{article['summary']}".strip()


def load(path: Path) -> list[dict[str, Any]]:
    articles: list[dict[str, Any]] = yaml.safe_load(path.read_text())["articles"]
    if missing := sum(one["music"] is None for one in articles):
        sys.exit(f"{missing} articles have no label yet")
    now = datetime.now(UTC)
    for one in articles:
        one.setdefault("published_at", now - timedelta(hours=one.get("hours", 0)))
    return sorted(articles, key=lambda one: one["published_at"])


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("fetch")
    measuring = commands.add_parser("measure")
    measuring.add_argument("articles", type=Path)
    measuring.add_argument("--model", choices=["pretend", "openai"], default="pretend")
    measuring.add_argument("--yes", action="store_true", help="really pay for it")
    measuring.add_argument("--alike", default="0.76", help="several, with commas between")
    measuring.add_argument("--verbose", action="store_true")
    args = parser.parse_args()
    if args.command == "fetch":
        await fetch()
        return
    articles, thresholds = load(args.articles), [float(one) for one in args.alike.split(",")]
    if args.model == "pretend":
        print("With the pretended model, which understands nothing. Only checks this script.")
        await measure(Pretend(guess), articles, thresholds, verbose=args.verbose)
        return
    real, ledger = open_real()
    async with real:
        saved = Saved(real)
        texts = [text(one) for one in articles]
        asked = [("news_extraction", INSTRUCTIONS, one, SCHEMA) for one in texts]
        music = [text(one) for one in articles if one["music"]]
        agree(saved.price(music, asked), ledger, yes=args.yes)
        await measure(saved, articles, thresholds, verbose=args.verbose)
        print(f"\nSpent so far: ${ledger.spent:.4f}", file=sys.stderr)


if __name__ == "__main__":
    asyncio.run(main())
