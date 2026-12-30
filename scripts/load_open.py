"""How many open connections one container holds. Run `make load-open`.

    alerts: everyone has the site open, then a concert they follow is cancelled
    chat:   everyone has a socket open, and some of them write to each other

Works on the local stack only. It removes its own alerts and messages afterwards.
"""

# ruff: noqa: S608 - only our own values, and only the local database

import argparse
import json
import os
import subprocess
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from scripts.load_feed import connect, make_profile, run

ROOT = Path(__file__).parent.parent
SECRETS = ROOT / ".secrets"


def usage(service: str) -> tuple[float, int]:
    """CPU seconds so far, and MB in use now."""
    command = f"docker compose exec -T {service} cat /sys/fs/cgroup/cpu.stat"
    cpu = int(run(*command.split()).split("usage_usec ")[1].split()[0]) / 1e6
    command = f"docker compose exec -T {service} cat /sys/fs/cgroup/memory.current"
    return cpu, int(run(*command.split())) // 2**20


def hold(asked: dict[str, Any], services: list[str]) -> None:
    file = SECRETS / "load-open.json"
    file.touch(mode=0o600)
    file.write_text(json.dumps(asked))
    command = [
        *(["docker", "run", "--rm", "-i", "--network", "frikkinwave_default"]),
        *("--user", str(os.getuid()), "--entrypoint", "python"),
        *("-v", f"{ROOT}/tools/load:/load:ro", "-v", f"{file}:/run.json:ro"),
        *("frikkinwave/chat", "/load/open.py"),
    ]
    before = {service: usage(service) for service in services}
    print(f"  before: {', '.join(f'{s} {mb} MB' for s, (_, mb) in before.items())}")
    since = time.monotonic()
    with subprocess.Popen(
        command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    ) as inside:
        assert inside.stdout  # noqa: S101
        assert inside.stdin  # noqa: S101
        for line in inside.stdout:
            now = {service: usage(service) for service in services}
            took = time.monotonic() - since
            found = json.loads(line)
            step = found.pop("step")
            print(f"  {step}: {json.dumps(found)}")
            print(
                "    "
                + ", ".join(
                    f"{s} {(cpu - before[s][0]) / took:.0%} of a core, {mb} MB"
                    for s, (cpu, mb) in now.items()
                ),
                flush=True,
            )
            before, since = now, time.monotonic()
            inside.stdin.write("\n")
            inside.stdin.flush()
    file.unlink()
    if inside.returncode:
        raise SystemExit("The load did not finish")


def alerts(people: list[dict[str, str]]) -> None:
    concert, venue = str(uuid.uuid4()), str(uuid.uuid4())
    fans = [str(uuid.uuid4()) for _ in people]
    users = [person["user_id"] for person in people]
    with connect("notification", 15433) as db:
        db.execute("INSERT INTO known_profiles VALUES (%s, 'Load', 'active', 1)", (venue,))
        db.execute(
            "INSERT INTO profile_controllers (profile_id, user_id)"
            " SELECT * FROM unnest(%s::uuid[], %s::uuid[])",
            (fans, users),
        )
        db.execute(
            "INSERT INTO concert_followers (concert_id, profile_id) SELECT %s, unnest(%s::uuid[])",
            (concert, fans),
        )
        # Everyone starts with nothing new, or they would hear of older alerts first.
        db.execute("DELETE FROM recipients WHERE user_id = ANY(%s::uuid[])", (users,))
        db.execute("DELETE FROM notifications WHERE user_id = ANY(%s::uuid[])", (users,))
        try:
            hold(
                {"kind": "alerts", "people": people, "concert": concert, "venue": venue},
                ["live", "notify-worker"],
            )
        finally:
            db.execute("DELETE FROM notifications WHERE subject_id = %s", (concert,))
            db.execute("DELETE FROM recipients WHERE user_id = ANY(%s::uuid[])", (users,))
            db.execute("DELETE FROM concert_followers WHERE concert_id = %s", (concert,))
            db.execute(
                "DELETE FROM profile_controllers WHERE profile_id = ANY(%s::uuid[])", (fans,)
            )
            db.execute("DELETE FROM known_profiles WHERE profile_id = %s", (venue,))


def chat(people: list[dict[str, str]], writers: int, rates: list[int], seconds: int) -> None:
    writing = people[:writers]
    with ThreadPoolExecutor(8) as pool:
        profiles = list(pool.map(lambda n: make_profile(writing[n], "musician", n), range(writers)))
    talks = [str(uuid.uuid4()) for _ in range(writers // 2)]
    with connect("chat", 15433) as db:
        for n, talk in enumerate(talks):
            low, high = sorted(profiles[2 * n : 2 * n + 2])
            db.execute(
                """INSERT INTO conversations (id, profile_low, profile_high, status, requested_by,
                                              last_seq)
                   VALUES (%s, %s, %s, 'accepted', %s, 1)""",
                (talk, low, high, low),
            )
            for person, profile in zip(
                writing[2 * n : 2 * n + 2], profiles[2 * n : 2 * n + 2], strict=True
            ):
                person |= {"profile_id": profile, "conversation_id": talk}
        try:
            hold(
                {"kind": "chat", "people": people, "rates": rates, "seconds": seconds},
                ["chat", "profile", "postgres-activity"],
            )
        finally:
            for table in ("messages", "read_states"):
                db.execute(f"DELETE FROM {table} WHERE conversation_id = ANY(%s::uuid[])", (talks,))
            db.execute("DELETE FROM conversations WHERE id = ANY(%s::uuid[])", (talks,))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--people", type=int, default=5000)
    parser.add_argument("--writers", type=int, default=1000)
    parser.add_argument("--rates", default="50,100,200,300")
    parser.add_argument("--seconds", type=int, default=8)
    parser.add_argument("--only", choices=["alerts", "chat"])
    asked = parser.parse_args()
    lines = (SECRETS / "load-users.jsonl").read_text().splitlines()[: asked.people]
    people = [json.loads(line) for line in lines]
    if asked.only != "chat":
        print(f"{len(people)} people wait for alerts, one `live`:")
        alerts(people)
    if asked.only != "alerts":
        print(f"{len(people)} open sockets, {asked.writers} of them write, one `chat`:")
        chat(people, asked.writers, [int(rate) for rate in asked.rates.split(",")], asked.seconds)


if __name__ == "__main__":
    main()
