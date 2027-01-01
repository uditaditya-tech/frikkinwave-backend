"""Fills a system with made-up people and what they do. Run `make demo`.

    tools/quality/searches.yaml (who) + tools/demo/story.yaml (what happens)
        --> the public APIs, at the one address the website uses

It only adds what is missing, so running it again is harmless. Concerts and auditions that
are over get new dates.

    make demo                      the local system
    make demo WHERE=production     the live site, while `make cloud-up` has it on

The accounts are made by a command inside Auth, which nobody can reach from the internet.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import yaml

from scripts.cloud import HOME, RealGoogle
from scripts.demo_pictures import draw

ROOT = Path(__file__).parent.parent
API = {
    "local": "http://localhost:18000/v1",
    "staging": "https://api.staging.frikkinwave.com/v1",
    "production": "https://api.frikkinwave.com/v1",
}
# At the end of what every profile says about itself: nobody should write to them in earnest.
LABEL = "This is a made-up demo profile."
FIRST_USER = 2_000_000_000_000  # far from the numbers that tests and load tests use
SPACE = uuid.UUID("3c0a5be5-6c1c-4f0f-9f0c-6a6f0f5a2d11")
PATIENCE = 60  # seconds. Services hear of each other's changes a moment later


class Refused(Exception):
    def __init__(self, status: int, answer: dict[str, Any]) -> None:
        super().__init__(f"{status} {answer.get('code')}: {answer.get('title')}")
        self.status = status
        self.code = answer.get("code")


class Person:
    """Somebody signed in, as the browser would be."""

    def __init__(self, api: str, tokens: dict[str, str]) -> None:
        self._api = api
        self._headers = {
            "Content-Type": "application/json",
            "Cookie": f"access_token={tokens['access_token']}",
            "X-CSRF-Token": tokens["csrf_token"],
        }

    def ask(self, method: str, path: str, body: object = None, acting: str = "") -> Any:
        extra = {"X-Acting-Profile-Id": acting} if acting else {}
        request = urllib.request.Request(  # noqa: S310 - always one of the addresses above
            self._api + path,
            None if body is None else json.dumps(body).encode(),
            self._headers | extra,
            method=method,
        )
        try:
            with urllib.request.urlopen(request, timeout=15) as answer:  # noqa: S310
                return json.loads(answer.read() or b"{}")
        except urllib.error.HTTPError as error:
            text = error.read()
            is_problem = "json" in error.headers.get("Content-Type", "")
            raise Refused(error.code, json.loads(text) if is_problem else {}) from None

    def upload(self, link: dict[str, Any], picture: bytes) -> None:
        request = urllib.request.Request(  # noqa: S310 - from our own API
            link["upload_url"], picture, link["headers"], method="PUT"
        )

        def send() -> None:
            with urllib.request.urlopen(request, timeout=30):  # noqa: S310
                pass

        patiently(send)


def patiently[T](act: Callable[[], T]) -> T:
    """Tries again while a service has not heard of something yet, or is busy."""
    deadline = time.monotonic() + PATIENCE
    while True:
        try:
            return act()
        except (Refused, urllib.error.HTTPError) as error:
            status = error.status if isinstance(error, Refused) else error.code
            if status not in {404, 503} or time.monotonic() > deadline:
                raise
        time.sleep(0.5)


def wait_for[T](look: Callable[[], T | None], what: str) -> T:
    deadline = time.monotonic() + PATIENCE
    while (found := look()) is None:
        if time.monotonic() > deadline:
            sys.exit(f"{what} took more than {PATIENCE} seconds. Run it again to go on.")
        time.sleep(0.5)
    return found


def make_accounts(where: str, count: int) -> list[Person]:
    command = ["service", "fake-users", "--output", "/dev/stdout"]
    command += ["--first", str(FIRST_USER), "--count", str(count)]
    return [Person(API[where], json.loads(line)) for line in inside_auth(where, command)]


def inside_auth(where: str, command: Sequence[str]) -> list[str]:
    if where != "local":
        project = os.environ.get("TF_VAR_project")  # noqa: SIM112 - Terraform's spelling
        if not project:
            sys.exit("TF_VAR_project is missing. infra/README.md says how to begin.")
        cluster = RealGoogle(project).cluster(HOME)
        return cluster.kubectl("-n", where, "exec", "deploy/auth", "--", *command).splitlines()
    made = subprocess.run(
        ["docker", "compose", "exec", "-T", "auth", *command],  # noqa: S607
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if made.returncode:
        sys.exit("The local system is not running. Start it with `make up`.")
    return made.stdout.splitlines()


def handle(person: dict[str, str]) -> str:
    """asha_verma. A name in another script gives its short ID: kenji_music."""
    plain = re.sub(r"[^a-z0-9]+", "_", person["name"].lower()).strip("_")
    return plain if person["name"].isascii() and len(plain) > 2 else f"{person['id']}_music"


class Demo:
    def __init__(self, where: str, cast: dict[str, Any], story: dict[str, Any]) -> None:
        self.people = {one["id"]: one for one in cast["people"]}
        self.things = {one["id"]: one for one in cast["things"]}
        self.story = story
        musicians = [name for name, one in self.people.items() if one["kind"] == "musician"]
        accounts = make_accounts(where, len(musicians))
        self.runs = dict(zip(musicians, accounts, strict=True))
        for band, members in story["bands"].items():
            self.runs[band] = self.runs[members[0]]
        for place, details in story["places"].items():
            self.runs[place] = self.runs[details["by"]]
        self.ids: dict[str, str] = {}
        self.added = 0

    def ask(self, name: str, method: str, path: str, body: object = None) -> Any:
        """name acts as itself: a musician, or whoever runs the band or place."""
        return self.runs[name].ask(method, path, body, self.ids[name])

    # --- Who there is ---

    def make_profiles(self) -> None:
        visitor = next(iter(self.runs.values()))
        lists = {
            kind: {item["name"].casefold(): item["id"] for item in self._items(visitor, kind)}
            for kind in ("instruments", "genres")
        }
        # Musicians first: a band needs its first member.
        for name, one in sorted(self.people.items(), key=lambda p: p[1]["kind"] != "musician"):
            mine = {item["handle"]: item["id"] for item in self._items(self.runs[name])}
            if handle(one) not in mine:
                body = self._profile(name, one, lists)
                mine[handle(one)] = self.runs[name].ask("POST", "/profiles", body)["id"]
                self.added += 1
            self.ids[name] = mine[handle(one)]

    @staticmethod
    def _items(person: Person, path: str = "me/profiles") -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = person.ask("GET", f"/{path}")["items"]
        return items

    def _profile(
        self, name: str, one: dict[str, Any], lists: dict[str, dict[str, str]]
    ) -> dict[str, Any]:
        body = {
            "type": one["kind"],
            "handle": handle(one),
            "display_name": one["name"],
            "bio": f"{one['bio']}\n\n{LABEL}",
            "city": one["city"],
            "country": one["country"],
            "genre_ids": [lists["genres"][genre.casefold()] for genre in one.get("genres", [])],
            "share_to_feed": True,
        }
        if one["kind"] == "musician":
            level = "beginner" if name in self.story["beginners"] else "professional"
            body["musician"] = {
                "instruments": [
                    {"instrument_id": lists["instruments"][it.casefold()], "skill_level": level}
                    for it in one["plays"]
                ]
            }
        elif place := self.story["places"].get(name):
            details = {key: place[key] for key in ("address", "lat", "lng", "capacity")}
            if one["kind"] == "jampad":
                amount, currency = place["rate"]
                details |= {
                    "area": place["area"],
                    "hourly_rate": {"amount": amount, "currency": currency},
                }
            body[one["kind"]] = details
        return body

    def fill_bands(self) -> None:
        for band, members in self.story["bands"].items():
            path = f"/bands/{self.ids[band]}/members"
            there = {m["musician"]["id"] for m in self.ask(band, "GET", path)["items"]}
            for name in members:
                if self.ids[name] in there:
                    continue
                invite = {"kind": "invite", "target_profile_id": self.ids[name]}
                made = self.ask(band, "POST", "/membership-requests", invite)
                accept = f"/membership-requests/{made['id']}/accept"
                self.ask(name, "POST", accept, {"share_to_feed": True})
                self.added += 1

    # --- What they do ---

    def announce(self) -> None:
        """Concerts, auditions and jams. New ones only if none with that title is ahead."""
        now = datetime.now(UTC)
        for name, plan in self.story["concerts"].items():
            thing, venue = self.things[name], self.things[name]["by"]
            day = now.astimezone(ZoneInfo(plan["zone"])) + timedelta(days=plan["in"])
            body = {
                "title": thing["title"],
                "description": plan.get("text", thing["text"]),
                "starts_at": day.replace(
                    hour=plan["at"], minute=0, second=0, microsecond=0
                ).isoformat(),
                "time_zone": plan["zone"],
                "performer_band_ids": [self.ids[band] for band in plan["bands"]],
            }
            self._announce(name, venue, "/concerts", f"venue_id={self.ids[venue]}", body)
        for name, plan in self.story["opportunities"].items():
            thing, author = self.things[name], self.things[name]["by"]
            body = {
                "type": thing["kind"],
                "title": thing["title"],
                "description": thing["text"],
                "closes_at": (now + timedelta(days=plan["days"])).isoformat(),
                **({"jampad_id": self.ids[plan["at"]]} if "at" in plan else {}),
            }
            by = f"author_profile_id={self.ids[author]}"
            self._announce(name, author, "/opportunities", by, body)

    def _announce(self, name: str, by: str, path: str, whose: str, body: dict[str, Any]) -> None:
        ahead = {one["title"]: one["id"] for one in self.ask(by, "GET", f"{path}?{whose}")["items"]}
        if body["title"] not in ahead:
            extra = {"client_request_id": str(uuid.uuid4()), "share_to_feed": True}
            ahead[body["title"]] = self.ask(by, "POST", path, body | extra)["id"]
            self.added += 1
        self.ids[name] = ahead[body["title"]]

    def follow(self, targets: Iterable[str]) -> None:
        wanted = set(targets)
        for name, followed in self.story["follows"].items():
            for target in (one for one in followed if one in wanted):
                self._react(name, "PUT", f"/follows/{self._kind(target)}/{self.ids[target]}")

    def talk(self) -> None:
        for target, names in self.story["likes"].items():
            for name in names:
                if target in self.ids:
                    self._react(name, "PUT", f"/likes/{self._kind(target)}/{self.ids[target]}")
        for comment in self.story["comments"]:
            target = comment["about"]
            if target not in self.ids:
                continue  # pictures are off, so there are no posts
            body = {
                # The same comment on the same thing has the same ID, so it is there once.
                "client_comment_id": str(
                    uuid.uuid5(SPACE, f"{self.ids[target]}{comment['by']}{comment['text']}")
                ),
                "target_type": self._kind(target),
                "target_id": self.ids[target],
                "body": comment["text"],
            }
            self._react(comment["by"], "POST", "/comments", body)

    def _kind(self, name: str) -> str:
        return "profile" if name in self.people else str(self.things[name]["kind"])

    def _react(self, name: str, method: str, path: str, body: object = None) -> None:
        patiently(lambda: self.ask(name, method, path, body))

    # --- Pictures ---

    def show_faces(self) -> None:
        shown = self._shown(self.ids[name] for name in self.people)
        self._together(self._avatar, [n for n in self.people if self.ids[n] not in shown])

    def _shown(self, ids: Iterable[str]) -> set[str]:
        query = urllib.parse.urlencode([("id", one) for one in ids])
        found = next(iter(self.runs.values())).ask("GET", f"/profiles?{query}")["items"]
        return {one["id"] for one in found if one["avatar_url"]}

    def _avatar(self, name: str) -> None:
        picture, me = draw(name), self.ids[name]
        path = f"/profiles/{me}/avatar-uploads"
        wanted = {"content_type": "image/png", "size_bytes": len(picture)}
        link = self.ask(name, "POST", path, wanted)
        self.runs[name].upload(link, picture)
        self.ask(name, "POST", f"{path}/{link['upload_id']}/complete")
        wait_for(lambda: self._shown([me]) or None, f"The picture of {name}")

    def post(self) -> None:
        self._together(self._post, self.story["posts"])

    def _post(self, name: str) -> None:
        thing = self.things[name]
        author, caption = thing["by"], thing["text"]
        mine = f"/posts?author_profile_id={self.ids[author]}&limit=100"

        def published() -> str | None:
            found = self.ask(author, "GET", mine)["items"]
            return next((one["id"] for one in found if one["caption"] == caption), None)

        if earlier := published():
            self.ids[name] = earlier
            return
        picture = draw(name)
        image = {"content_type": "image/png", "size_bytes": len(picture)}
        made = self.ask(author, "POST", "/posts", {"caption": caption, "images": [image]})
        self.runs[author].upload(made["uploads"][0], picture)
        self.ask(author, "POST", f"/posts/{made['post']['id']}/complete")
        self.ids[name] = wait_for(published, f"The post {name}")
        self.added += 1

    @staticmethod
    def _together(act: Callable[[str], None], names: Sequence[str]) -> None:
        """Eight at a time: each picture waits for storage and for a check."""
        with ThreadPoolExecutor(8) as threads:
            list(threads.map(act, names))

    # --- You ---

    def welcome(self, me: str) -> str:
        """The band invites you. Once you have joined, it makes you an admin."""
        plan = self.story["welcome"]
        band = plan["band"]
        try:
            you = self.ask(band, "GET", f"/profiles/by-handle/{urllib.parse.quote(me)}")
        except Refused as error:
            if error.status != 404:
                raise
            sys.exit(f"Nobody here has the handle {me}. Sign in and make your profile first.")
        if you["type"] != "musician":
            sys.exit("Only a musician can join a band. Use the handle of your musician profile.")
        for name in plan["followers"]:
            self._react(name, "PUT", f"/follows/profile/{you['id']}")
        members = f"/bands/{self.ids[band]}/members"
        title = self.people[band]["name"]
        if any(m["musician"]["id"] == you["id"] for m in self.ask(band, "GET", members)["items"]):
            self.ask(band, "PATCH", f"{members}/{you['id']}", {"is_admin": True})
            return f"You are an admin of {title} now, so you can act as the band."
        invite = {"kind": "invite", "target_profile_id": you["id"]}
        try:
            self.ask(band, "POST", "/membership-requests", invite)
        except Refused as error:
            if error.status != 409:
                raise
            return f"{title} could not invite you ({error.code})."
        return f"{title} has invited you. Accept, and run this again to become an admin."


def main() -> None:
    options = argparse.ArgumentParser(description=__doc__)
    options.add_argument("--me", default="", help="the handle of your own musician profile")
    options.add_argument("--where", choices=API, default="local")
    wanted = options.parse_args()
    me = wanted.me
    cast, story = (
        yaml.safe_load((ROOT / file).read_text())
        for file in ("tools/quality/searches.yaml", "tools/demo/story.yaml")
    )
    demo = Demo(wanted.where, cast, story)
    demo.make_profiles()
    demo.fill_bands()
    print(f"{len(demo.people)} profiles are there.")
    demo.follow(demo.people)  # before anything is announced, so that it reaches their feeds
    try:
        demo.show_faces()
        demo.post()
        print("They have pictures and posts.")
    except Refused as error:
        if error.status != 503:
            raise
        print("Uploads are not set up (see the README), so there are no pictures and no posts.")
    demo.announce()
    demo.follow(demo.things)
    demo.talk()
    print(f"Added {demo.added} new things. Everything else was there already.")
    if me:
        print(demo.welcome(me.strip().removeprefix("@")))


if __name__ == "__main__":
    main()
