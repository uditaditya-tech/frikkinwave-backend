"""What the follower limit is worth (decision 0010). Run `make load-feed`.

One very popular band, 100 normal ones, and 200 readers who follow the popular one and
some others. For each limit:

    1. history: every band posts a few times
    2. the popular band posts, and right behind it 50 normal ones. How long until all
       their followers have those posts?
    3. readers open their feeds, at fixed rates

Works on the local stack only. It removes its own posts and followers afterwards.
"""

# ruff: noqa: S608 - only our own values, and only the local database

import argparse
import json
import os
import random
import subprocess
import time
import urllib.error
import urllib.request
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
from frikkinwave.events.v1.social_pb2 import PostPublished, SocialEvent

ROOT = Path(__file__).parent.parent
BANDS, READERS = 101, 200
NORMAL_FOLLOWERS = 300
chooser = random.Random(1)  # noqa: S311 - the same data every time


def run(*command: str, **env: str) -> str:
    done = subprocess.run(
        command, cwd=ROOT, env=os.environ | env, capture_output=True, text=True, check=False
    )
    if done.returncode:
        raise SystemExit(f"{command[0]} failed: {done.stderr[-2000:]}")
    return done.stdout


def connect(service: str, port: int) -> psycopg.Connection:
    lines = (ROOT / ".env").read_text().splitlines()
    secrets = dict(line.split("=", 1) for line in lines if "=" in line)
    return psycopg.connect(
        host="127.0.0.1",
        port=port,
        user=service,
        dbname=service,
        password=secrets[f"{service.upper()}_DB_PASSWORD"],
        autocommit=True,
    )


def make_profile(user: dict[str, str], kind: str, number: int) -> str:
    """Made once. A second run finds it."""
    url = "http://127.0.0.1:18002/v1/profiles"
    handle = f"feed_{kind}_{number}"
    body = {
        "type": kind,
        "handle": handle,
        "display_name": f"Feed {kind} {number}",
        "city": "Loadtown",
        "country": "AQ",
        "share_to_feed": False,
    }
    headers = {
        "Content-Type": "application/json",
        "X-CSRF-Token": user["csrf_token"],
        "Cookie": f"access_token={user['access_token']}",
    }
    request = urllib.request.Request(url, json.dumps(body).encode(), headers)
    try:
        with urllib.request.urlopen(request, timeout=10) as answer:  # noqa: S310
            return str(json.load(answer)["id"])
    except urllib.error.HTTPError as error:
        if error.code != 409:
            raise
    # The handle is taken by an earlier run, or `make load` made this user a musician.
    mine = urllib.request.Request("http://127.0.0.1:18002/v1/me/profiles", headers=headers)
    with urllib.request.urlopen(mine, timeout=10) as answer:  # noqa: S310
        profiles = json.load(answer)["items"]
    return str(
        next(
            one["id"]
            for one in profiles
            if one["type"] == kind and (kind == "musician" or one["handle"] == handle)
        )
    )


class Run:
    def __init__(
        self, social: psycopg.Connection, feed: psycopg.Connection, popular: int, following: int
    ) -> None:
        self.social = social
        self.feed = feed
        users = [
            json.loads(line)
            for line in (ROOT / ".secrets/load-users.jsonl").read_text().splitlines()
        ]
        self.bands = [make_profile(users[n], "band", n) for n in range(BANDS)]
        self.readers = [
            {"access_token": user["access_token"], "profile_id": make_profile(user, "musician", n)}
            for n, user in enumerate(users[:READERS])
        ]
        self.followers = self._follow(popular, following)

    def _follow(self, popular: int, following: int) -> dict[str, list[str]]:
        readers = [reader["profile_id"] for reader in self.readers]
        followers: dict[str, list[str]] = {band: [] for band in self.bands}
        followers[self.bands[0]] = readers + [str(uuid.uuid4()) for _ in range(popular)]
        for reader in readers:
            for band in chooser.sample(self.bands[1:], following):
                followers[band].append(reader)
        for band in self.bands[1:]:
            followers[band] += [str(uuid.uuid4()) for _ in range(NORMAL_FOLLOWERS)]
        self._unfollow()
        for band, people in followers.items():
            self.social.execute(
                """INSERT INTO follows (follower_profile_id, target_type, target_id)
                   SELECT person, 'profile', %s FROM unnest(%s::uuid[]) AS person""",
                (band, people),
            )
            self.social.execute(
                "INSERT INTO follower_counts (target_type, target_id, count)"
                " VALUES ('profile', %s, %s)",
                (band, len(people)),
            )
        return followers

    def _unfollow(self) -> None:
        for table in ("follows", "follower_counts"):
            self.social.execute(
                f"DELETE FROM {table}"
                " WHERE target_type = 'profile' AND target_id = ANY(%s::uuid[])",
                (self.bands,),
            )

    def clean(self, *, everything: bool = False) -> None:
        mine = "SELECT id FROM feed_items WHERE actor_profile_id = ANY(%s::uuid[])"
        for table in ("feed_entries", "feed_item_audiences"):
            self.feed.execute(f"DELETE FROM {table} WHERE feed_item_id IN ({mine})", (self.bands,))
        self.feed.execute(
            "DELETE FROM feed_items WHERE actor_profile_id = ANY(%s::uuid[])", (self.bands,)
        )
        self.social.execute(
            "DELETE FROM posts WHERE author_profile_id = ANY(%s::uuid[])", (self.bands,)
        )
        if everything:
            self._unfollow()

    def post(self, authors: list[str], at: datetime | None = None) -> list[str]:
        """Through Social's outbox, like a real post, in this order."""
        posts = []
        with self.social.transaction():
            for author in authors:
                post, event, now = str(uuid.uuid4()), uuid.uuid4(), at or datetime.now(UTC)
                self.social.execute(
                    """INSERT INTO posts (id, author_profile_id, caption, status, published_at)
                       VALUES (%s, %s, 'Load', 'published', %s)""",
                    (post, author, now),
                )
                fact = PostPublished(post_id=post, author_profile_id=author, caption="Load")
                fact.published_at.FromDatetime(now)
                message = SocialEvent(post_published=fact)
                message.metadata.event_id = str(event)
                message.metadata.occurred_at.FromDatetime(now)
                self.social.execute(
                    """INSERT INTO outbox_events (id, topic, key, type, payload)
                       VALUES (%s, 'social.events', %s, 'post_published', %s)""",
                    (event, post, message.SerializeToString()),
                )
                posts.append(post)
        return posts

    def _delivery(self, post: str) -> tuple[Any, str] | None:
        found = self.feed.execute(
            """SELECT i.id, a.delivery FROM feed_items i
               JOIN feed_item_audiences a ON a.feed_item_id = i.id WHERE i.subject_id = %s""",
            (post,),
        ).fetchone()
        return (found[0], found[1]) if found else None

    def _have_it(self, item: Any, people: list[str]) -> bool:
        row = self.feed.execute(
            """SELECT count(*) FROM feed_entries
               WHERE owner_profile_id = ANY(%s::uuid[]) AND feed_item_id = %s""",
            (people, item),
        ).fetchone()
        return row is not None and row[0] == len(people)

    def wait(self, posts: list[str], authors: list[str], started: float) -> list[float]:
        """Seconds until every follower could see each post."""
        took = [0.0] * len(posts)
        # 1,000 followers at a time, because one question about 100,000 needs more memory
        # than the local Postgres has.
        missing = {
            index: [
                self.followers[author][start : start + 1000]
                for start in range(0, len(self.followers[author]), 1000)
            ]
            for index, author in enumerate(authors)
        }
        while missing:
            if time.monotonic() - started > 600:
                raise SystemExit("the posts did not arrive")
            for index in sorted(missing, reverse=True):
                found = self._delivery(posts[index])
                if found is None:
                    continue
                item, delivery = found
                parts = missing[index]
                while delivery == "fanout" and parts and self._have_it(item, parts[-1]):
                    parts.pop()
                if delivery == "merge" or not parts:
                    took[index] = time.monotonic() - started
                    del missing[index]
            time.sleep(0.02)
        return took


def open_feeds(k6: str, rates: str, seconds: int) -> list[dict[str, float]]:
    out = run(
        *("docker", "run", "--rm", "--network", "frikkinwave_default"),
        *("-v", f"{ROOT}/tools/load:/load:ro"),
        *("-v", f"{ROOT}/.secrets/feed-readers.json:/readers.json:ro"),
        *("--user", run("id", "-u").strip()),
        *("-e", "FEED=http://feed-api:8000", "-e", "READERS=/readers.json"),
        *("-e", f"RATES={rates}", "-e", f"SECONDS={seconds}"),
        *(k6, "run", "--quiet", "/load/feed.js"),
    )
    found: list[dict[str, float]] = json.loads(out[out.index("[{") :])
    return found


def set_limit(limit: str) -> None:
    command = "docker compose up -d --no-build --no-deps --wait feed-fanout"
    run(*command.split(), FOLLOWER_LIMIT=limit)


def measure(this: Run, limit: str, k6: str, rates: str, seconds: int) -> None:
    this.clean()
    set_limit(limit)
    popular, normal = this.bands[0], this.bands[1:]
    now = datetime.now(UTC)
    # A feed keeps the newest 500, and readers may follow 100 bands.
    for number in range(4):
        authors = [*normal, popular]
        posts = this.post(authors, now - timedelta(hours=number + 1))
        this.wait(posts, authors, time.monotonic())
    authors = [popular, *normal[:50]]
    started = time.monotonic()
    first, *others = this.wait(this.post(authors), authors, started)
    others.sort()
    count = this.feed.execute(
        """SELECT count(*) FROM feed_entries e JOIN feed_items i ON i.id = e.feed_item_id
           WHERE i.actor_profile_id = ANY(%s::uuid[])""",
        (this.bands,),
    ).fetchone()
    print(f"\nFollower limit {limit}", flush=True)
    print(f"  popular post complete after {first:.2f} s")
    print(
        f"  50 normal posts behind it: half after {others[25]:.2f} s, all after {others[-1]:.2f} s"
    )
    print(f"  copies stored: {count[0] if count else 0:,}")
    for row in open_feeds(k6, rates, seconds):
        print(
            f"  {row['wanted']:>5} opened/s: {row['done']:.0f} done, {row['errors']:.1%} errors,"
            f" p50 {row['p50']:.0f} ms, p95 {row['p95']:.0f} ms, p99 {row['p99']:.0f} ms"
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--k6", required=True)
    parser.add_argument("--limits", default="0,10000,unlimited")
    parser.add_argument("--followers", type=int, default=100_000)
    parser.add_argument("--following", type=int, default=30, help="at most 100")
    parser.add_argument("--rates", default="50,100,200")
    parser.add_argument("--seconds", type=int, default=10)
    wanted = parser.parse_args()
    with connect("social", 15432) as social, connect("feed", 15433) as feed:
        this = Run(social, feed, wanted.followers, wanted.following)
        readers = ROOT / ".secrets/feed-readers.json"
        readers.touch(mode=0o600)
        readers.write_text(json.dumps(this.readers))
        try:
            for limit in wanted.limits.split(","):
                measure(this, limit, wanted.k6, wanted.rates, wanted.seconds)
        finally:
            this.clean(everything=True)
            command = "docker compose up -d --no-build --no-deps --wait feed-fanout"
            run(*command.split())


if __name__ == "__main__":
    main()
