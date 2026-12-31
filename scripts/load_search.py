"""How many searches one search-api answers. Run `make load-search`.

    1. a collection of its own with 50,000 made-up posts, and search-api moved to it
    2. people search, at fixed rates. Half of the searches are new, so the model is asked

The pretended model answers after 600 ms, about as long as a real one. It costs nothing.
Works on the local stack only, and puts everything back afterwards.
"""

import argparse
import asyncio
import json
import os
import random
import subprocess
import tempfile
import uuid
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

from frikkinwave_service.models import DIMENSIONS
from qdrant_client import models
from search_service.index import MEANING, WORDS, Index, words

from scripts.load_feed import make_profile, run
from scripts.real_models import ROOT

QDRANT = "http://127.0.0.1:16333"
THINGS = 50_000
SECONDS = 12
DELAY = "600"
WORDS_USED = """loud quiet slow fast old new broken red summer winter street basement wedding
    tour drummer guitarist jazz metal singer band studio concert vinyl pedal rehearsal tabla the
    a my with and""".split()  # noqa: SIM905 - easier to read
chooser = random.Random(1)  # noqa: S311 - the same data every time


def a_post(author: str) -> models.PointStruct:
    text = " ".join(chooser.choices(WORDS_USED, k=20))
    now = datetime.now(UTC) - timedelta(days=chooser.randrange(365))
    return models.PointStruct(
        id=str(uuid.uuid4()),
        vector={
            # Near each other, so that all of them are alike enough to be found.
            MEANING: [chooser.gauss(0.5, 1) for _ in range(DIMENSIONS)],
            WORDS: words(text),
        },
        payload={
            "kind": "post",
            "author_id": author,
            "city": "Noida",
            "city_key": "noida",
            "country": "IN",
            "active_at": now.isoformat(),
            "expires_at": None,
            "hidden": False,
            "waiting": False,
            "version": 1,
            "text": text,
            "card": {"title": "", "snippet": text, "image_key": None},
        },
    )


async def fill(index: Index, authors: Sequence[str]) -> None:
    client = index._client
    for _ in range(THINGS // 1000):
        points = [a_post(chooser.choice(authors)) for _ in range(1000)]
        await client.upsert(index.collection, points, wait=True)
    while (await client.get_collection(index.collection)).status != models.CollectionStatus.GREEN:  # noqa: ASYNC110
        await asyncio.sleep(1)


def restart(**env: str) -> None:
    run("docker", "compose", "up", "-d", "--wait", "--no-deps", "search-api", **env)


def cpu(names: Sequence[str]) -> str:
    """How busy each container is right now. 100% is one core."""
    form = "{{.Name}} {{.CPUPerc}}"
    lines = run("docker", "stats", "--no-stream", "--format", form, *names).split("\n")
    return ", ".join(line.removeprefix("frikkinwave-") for line in lines if line)


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--k6", required=True)
    parser.add_argument("--rates", default="100,150,200,300")
    args = parser.parse_args()
    users = [json.loads(x) for x in (ROOT / ".secrets/load-users.jsonl").read_text().splitlines()]
    with ThreadPoolExecutor(20) as pool:
        ids = list(pool.map(lambda one: make_profile(one[1], "musician", one[0]), enumerate(users)))
    people = [
        {"access_token": user["access_token"], "profile_id": profile}
        for user, profile in zip(users, ids, strict=True)
    ]
    async with (
        Index(QDRANT, f"load_{uuid.uuid4().hex}", patience=60) as index,
        Index(QDRANT, os.environ.get("SEARCH_COLLECTION", "search_v1"), patience=60) as usual,
    ):
        await index.prepare(shards=1, copies=1)
        try:
            print(f"Adding {THINGS} things ...", flush=True)
            await fill(index, ids)
            await index.switch()
            restart(PRETEND_DELAY_MS=DELAY, MODEL_SEARCHES_A_DAY="1000000")
            await asyncio.to_thread(measure, args.k6, args.rates, people)
        finally:
            await usual.switch()
            restart()
            await index.drop()


def measure(k6: str, rates: str, people: list[dict[str, str]]) -> None:
    print(f"{'wanted/s':>9}{'done/s':>8}{'errors':>8}   known p50/p95/p99 ms   new p50/p95/p99 ms")
    with tempfile.TemporaryDirectory(dir=ROOT / ".secrets") as folder:
        Path(folder, "people.json").write_text(json.dumps(people))
        Path(folder, "out").mkdir(mode=0o777)
        for rate in rates.split(","):
            values = {
                "SEARCH": "http://search-api:8000",
                "RATES": rate,
                "SECONDS": str(SECONDS),
                "PEOPLE": "/data/people.json",
                "RUN": uuid.uuid4().hex[:6],
            }
            settings = [part for k, v in values.items() for part in ("-e", f"{k}={v}")]
            started = subprocess.Popen(
                [
                    *("docker", "run", "--rm", "--network", "frikkinwave_default"),
                    *("--user", str(os.getuid()), "-v", f"{ROOT / 'tools/load'}:/load:ro"),
                    *("-v", f"{folder}:/data", *settings, k6, "run", "--quiet"),
                    *("--summary-export", "/data/out/found.json", "/load/search.js"),
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            busy = ""
            try:
                started.wait(SECONDS * 0.6)
            except subprocess.TimeoutExpired:
                busy = cpu([f"frikkinwave-{n}-1" for n in ("search-api", "qdrant", "profile")])
            started.wait()
            show(rate, json.loads(Path(folder, "out/found.json").read_text())["metrics"], busy)


def show(rate: str, found: dict[str, dict[str, float]], busy: str) -> None:
    def times(kind: str) -> str:
        one = found[f"http_req_duration{{scenario:at_{rate},kind:{kind}}}"]
        return " / ".join(f"{one[key]:.0f}" for key in ("med", "p(95)", "p(99)"))

    done = found[f"iterations{{scenario:at_{rate}}}"]["count"] / SECONDS
    checks = found[f"checks{{scenario:at_{rate}}}"]
    errors = f"{checks['fails'] / (checks['fails'] + checks['passes']):.1%}"
    print(f"{rate:>9}{done:>8.0f}{errors:>8}   {times('known'):>21}   {times('new'):>19}   {busy}")


if __name__ == "__main__":
    asyncio.run(main())
