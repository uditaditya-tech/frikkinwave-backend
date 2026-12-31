"""Where articles come from. NewsData.io watches thousands of publishers for us."""

import asyncio
import html
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from types import TracebackType
from typing import Any, Protocol, Self
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx
from frikkinwave_service.logs import Log
from frikkinwave_service.waiting import Backoff

log = Log(__name__)
ADDRESS = "https://newsdata.io/api/2/news"
MEDIUM = "medium"  # the best 30% of its publishers
# Four each half hour is 192 a day. The free plan allows 200.
SEARCHES: list[dict[str, str]] = [
    {
        "q": "music OR singer OR concert OR album OR band",
        "country": "india",
        "language": "english,hindi",
    },
    {
        "q": "音楽 OR ライブ OR アルバム OR バンド OR 歌手",
        "country": "japan",
        "language": "japanese",
    },
    {"q": '"new album" OR "world tour" OR musician OR songwriter', "language": "english"},
    {"q": '"music festival" OR Grammy OR "debut single" OR "record label"', "language": "english"},
]
TRACKING = ("utm_", "fbclid", "gclid", "mc_", "igshid", "cmpid", "ref_src")
LONGEST_SUMMARY = 1000
MOST_AGAIN = 3  # in one run
LONGEST_WAIT = 60  # seconds. The next run comes within 30 minutes anyway
LEFT = ("x-ratelimit-remaining", "x_api_limit_remaining")  # in 15 minutes, today
DOMAIN = re.compile(r"[a-z0-9.-]+")


@dataclass(frozen=True, slots=True)
class Article:
    url: str
    title: str
    summary: str  # only passed on to the model, never stored
    domain: str
    publisher: str
    published_at: datetime


class Articles(Protocol):
    async def newest(self) -> list[Article]:
        """Many of them were seen before. What cannot be fetched is left out."""


class NewsData:
    """The free plan allows 30 requests in 15 minutes and 200 a day.

    One at a time, because of 20 at once it refused half.

        refused --> it says when to come back: soon  --> wait that long, ask again
                                               later --> stop, the next run continues
        broken  --> wait, each time twice as long, ask again
    """

    def __init__(
        self,
        key: str,
        *,
        address: str = ADDRESS,
        searches: Sequence[dict[str, str]] = SEARCHES,
        patience: float = 20,
        pace: float = 1,
    ) -> None:
        self._searches = searches
        self._address = address
        self._pace = pace  # seconds between two searches
        self.is_complete = False  # whether every search was answered the last time
        # In a header, because addresses end up in logs.
        self._http = httpx.AsyncClient(timeout=patience, headers={"X-ACCESS-KEY": key})

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self, _: type[BaseException] | None, __: BaseException | None, ___: TracebackType | None
    ) -> None:
        await self._http.aclose()

    async def newest(self) -> list[Article]:
        """What was found until then, if it has to stop early."""
        found: dict[str, Article] = {}  # the same article can fit two searches
        waiting = list(self._searches)
        answered = again = 0
        backoff = Backoff(first=4 * self._pace, longest=LONGEST_WAIT)
        while waiting:
            reply = await self._ask(waiting[0])
            if reply is not None and reply.status_code == httpx.codes.OK:
                found |= {one.url: one for one in articles_in(reply)}
                answered += 1
                waiting.pop(0)
                if waiting and is_used_up(reply):
                    log.warning("NewsData.io allows no more for now", count=len(waiting))
                    break
                await asyncio.sleep(self._pace if waiting else 0)
                continue
            wait = backoff.next()
            if reply is not None:
                log.error("NewsData.io refused a search", http_status=reply.status_code)
                if reply.status_code == httpx.codes.TOO_MANY_REQUESTS:
                    wait = max(wait, seconds_to_wait(reply))
                elif reply.status_code in {httpx.codes.UNAUTHORIZED, httpx.codes.FORBIDDEN}:
                    break  # the key is wrong, so the others would fail as well
                elif reply.status_code < httpx.codes.INTERNAL_SERVER_ERROR:
                    waiting.pop(0)  # this search is wrong, the others may be fine
                    continue
            # For all searches together, because each attempt may count towards the limits.
            if again == MOST_AGAIN or wait > LONGEST_WAIT:
                break
            again += 1
            log.warning("Asking NewsData.io again", attempt=again, retry_in_s=wait)
            await asyncio.sleep(wait)
        self.is_complete = answered == len(self._searches)
        return list(found.values())

    async def _ask(self, search: dict[str, str]) -> httpx.Response | None:
        """None if there was no answer."""
        query = search | {"size": "10", "remove_duplicate": "1", "source_priority": MEDIUM}
        try:
            return await self._http.get(self._address, params=query)
        except httpx.HTTPError as error:
            log.error("NewsData.io cannot be asked", error)
            return None


def seconds_to_wait(reply: httpx.Response) -> float:
    """Its documents say 15 minutes, so that counts if the answer says nothing."""
    said = reply.headers.get("Retry-After", "")
    return float(said) if said.isascii() and said.isdigit() else 15 * 60


def is_used_up(reply: httpx.Response) -> bool:
    """These headers are not documented. Without them, the next search is just refused."""
    return "0" in {reply.headers.get(name) for name in LEFT}


def articles_in(reply: httpx.Response) -> list[Article]:
    try:
        return [one for row in reply.json()["results"] if (one := read(row))]
    except (ValueError, KeyError, TypeError) as error:
        log.error("NewsData.io answered something strange", error)
        return []


def read(row: dict[str, Any]) -> Article | None:
    """None if something we need is missing or strange."""
    try:
        url, title = clean_url(str(row["url"])), one_line(str(row["title"] or ""))[:300].strip()
        published_at = datetime.fromisoformat(str(row["published_at"]))
        source = row.get("source") or {}
        domain = (urlsplit(url).hostname or "").removeprefix("www.").lower()
        name = one_line(str(source.get("name") or ""))[:100].strip() or domain
        summary = one_line(str(row.get("meta_description") or ""))[:LONGEST_SUMMARY]
    except (KeyError, TypeError, ValueError):
        return None
    if not title or not DOMAIN.fullmatch(domain) or published_at.tzinfo is None:
        return None
    return Article(url, title, summary, domain, name, published_at.astimezone(UTC))


def clean_url(url: str) -> str:
    """Without what only counts visitors, so that the same article is recognised."""
    parts = urlsplit(url.strip())
    if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username:
        raise ValueError("not a link")
    query = [pair for pair in parse_qsl(parts.query) if not pair[0].lower().startswith(TRACKING)]
    clean = urlunsplit(("https", parts.netloc.lower(), parts.path or "/", urlencode(query), ""))
    if len(clean) > 2000 or not clean.isprintable() or any(c in clean for c in " <>\"'\\"):
        raise ValueError("not a link")
    return clean


def one_line(text: str) -> str:
    """Without control characters, invisible ones that turn the direction of a text
    around, and halves of characters, which Postgres refuses.
    """
    return " ".join(
        "".join(
            " " if unicodedata.category(one) in {"Cc", "Cf", "Cs", "Zl", "Zp"} else one
            for one in html.unescape(text)
        ).split()
    )


class MadeUp:
    """Costs nothing. Two publishers with one story each day, and one with another."""

    async def newest(self) -> list[Article]:
        today = datetime.now(UTC).date()
        return [
            _made_up("drum-daily", f"The Nowhere Band announces a world tour for {today}", today),
            _made_up("loud-paper", f"World tour for {today} announced by The Nowhere Band", today),
            _made_up("tax-weekly", f"Council of {today} talks about parking fees", today),
        ]


def _made_up(publisher: str, title: str, day: date) -> Article:
    domain = f"{publisher}.example.com"
    moment = datetime.now(UTC) - timedelta(minutes=5)
    return Article(f"https://{domain}/{day}", title, "", domain, publisher, moment)
