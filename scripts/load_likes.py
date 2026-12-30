"""What batching the like counter is worth (decision 0008). Run `make load-likes`.

    1. counter-worker is stopped, and many people like one post
    2. counter-worker starts, and we time how fast it works through the pile

Done once per batch size, with the same number of likes.
"""

# ruff: noqa: S608 - only our own values, and only the local database

import argparse
import json
import os
import subprocess
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).parent.parent


def run(*command: str, **env: str) -> str:
    done = subprocess.run(
        command, cwd=ROOT, env=os.environ | env, capture_output=True, text=True, check=False
    )
    if done.returncode:
        raise SystemExit(f"{command[0]} failed: {done.stderr[-2000:]}")
    return done.stdout


def sql(query: str) -> str:
    psql = "docker compose exec -T postgres-core psql -U postgres -d social -tAc"
    return run(*psql.split(), query).strip()


def start_counters(batch: int, workers: int) -> None:
    command = "docker compose up -d --no-build --no-deps --scale"
    run(*command.split(), f"counter-worker={workers}", "counter-worker", COUNT_BATCH=str(batch))


def like(post: str, rate: int, seconds: int, k6: str) -> dict[str, float]:
    out = run(
        *(["docker", "run", "--rm", "--network", "frikkinwave_default"]),
        *("-v", f"{ROOT}/tools/load:/load:ro"),
        *("-v", f"{ROOT}/.secrets/load-users.jsonl:/users.jsonl:ro"),
        *("--user", run("id", "-u").strip()),
        *("-e", "PROFILE=http://profile:8000", "-e", "SOCIAL=http://social:8000"),
        *("-e", f"POST={post}", "-e", "TOKENS=/users.jsonl"),
        *("-e", f"RATE={rate}", "-e", f"SECONDS={seconds}"),
        *(k6, "run", "--quiet", "/load/likes.js"),
    )
    found: dict[str, float] = json.loads(out[out.index("{") :])
    return found


def measure(batch: int, workers: int, rate: int, seconds: int, k6: str) -> None:
    run(*["docker", "compose", "stop", "counter-worker"])
    post = str(uuid.uuid4())
    sql(
        "INSERT INTO posts (id, author_profile_id, status, published_at)"
        f" VALUES ('{post}', gen_random_uuid(), 'published', now())"
    )
    sent = like(post, rate, seconds, k6)
    while sql("SELECT count(*) FROM outbox_events WHERE published_at IS NULL") != "0":
        time.sleep(0.5)
    before = "consumer = 'counter-worker' AND processed_at > "
    began = sql("SELECT clock_timestamp()")
    start_counters(batch, workers)
    wanted = sql(f"SELECT count(*) FROM likes WHERE target_id = '{post}'")
    events = int(sql(f"SELECT count(*) FROM outbox_events WHERE key LIKE '{post}#%'"))
    deadline = time.monotonic() + 300
    handled = f"SELECT count(*) FROM processed_events WHERE {before} '{began}'"
    while int(sql(handled)) < events:
        if time.monotonic() > deadline:
            raise SystemExit("counter-worker did not finish")
        time.sleep(1)
    counted = sql(f"SELECT count FROM like_counts WHERE target_id = '{post}'")
    took = float(
        sql(
            "SELECT extract(epoch FROM max(processed_at) - min(processed_at))"
            f" FROM processed_events WHERE {before} '{began}'"
        )
    )
    right = "right" if counted == wanted else f"WRONG: {counted} instead of {wanted}"
    print(
        f"batch {batch:>3}, {workers} worker(s): {events} events in {took:.1f} s,"
        f" {events / max(took, 0.001):.0f}/s, total is {right}"
    )
    print(
        f"    likes: {sent['done'] / seconds:.0f}/s, {sent['errors']:.1%} errors,"
        f" p50 {sent['p50']:.0f} ms, p95 {sent['p95']:.0f} ms, p99 {sent['p99']:.0f} ms",
        flush=True,
    )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--k6", required=True)
    parser.add_argument("--rate", type=int, default=200)
    parser.add_argument("--seconds", type=int, default=30)
    parser.add_argument("--batches", default="1,500")
    parser.add_argument("--workers", type=int, default=1)
    asked = parser.parse_args()
    try:
        for batch in asked.batches.split(","):
            measure(int(batch), asked.workers, asked.rate, asked.seconds, asked.k6)
    finally:
        start_counters(500, 1)


if __name__ == "__main__":
    main()
