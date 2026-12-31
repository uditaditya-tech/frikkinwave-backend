"""NewsData.io, against a server that answers like the real one."""

import asyncio
import json
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from news_service.articles import MOST_AGAIN, SEARCHES, NewsData, clean_url, one_line, read

pytestmark = pytest.mark.anyio


def row(**more: Any) -> dict[str, Any]:
    return {
        "id": "x",
        "title": "A tour",
        "url": "https://www.loud.example.com/a?utm_source=feed&id=7#top",
        "meta_description": "They go &amp; play.",
        "content": "ONLY AVAILABLE IN PAID PLANS",
        "published_at": "2026-12-30T06:15:00Z",
        "source": {"name": "Loud Paper", "url": "https://loud.example.com"},
    } | more


class Company:
    def __init__(self) -> None:
        self.asked: list[tuple[str, dict[str, str]]] = []
        self.failing = 0  # so many of the next questions
        self.status = 429
        self.headers: dict[str, str] = {}  # of a refusal
        self.left = "50"
        self.at_once = self.most_at_once = 0
        self.rows: list[Any] = [row()]
        self.port = 0

    async def accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = (await reader.readuntil(b"\r\n\r\n")).decode().split("\r\n")
        headers = dict(line.lower().split(": ", 1) for line in head[1:] if line)
        self.asked.append((head[0].split()[1], headers))
        self.at_once += 1
        self.most_at_once = max(self.most_at_once, self.at_once)
        await asyncio.sleep(0.01)
        more = {"x-ratelimit-remaining": self.left}
        status, answer = 200, json.dumps({"status": "success", "results": self.rows})
        if self.failing:
            self.failing -= 1
            status, more = self.status, self.headers
            answer = '{"status":"error","results":{"code":"RateLimitExceeded"}}'
        body = answer.encode()
        writer.write(
            f"HTTP/1.1 {status} X\r\nContent-Length: {len(body)}\r\n".encode()
            + "".join(f"{name}: {value}\r\n" for name, value in more.items()).encode()
            + b"Connection: close\r\n\r\n"
            + body
        )
        self.at_once -= 1
        await writer.drain()
        writer.close()


@pytest.fixture
async def company() -> AsyncIterator[Company]:
    company = Company()
    server = await asyncio.start_server(company.accept, "127.0.0.1", 0)
    company.port = server.sockets[0].getsockname()[1]
    yield company
    server.close()


def client(company: Company) -> NewsData:
    address = f"http://127.0.0.1:{company.port}/api/2/news"
    return NewsData("the-key", address=address, pace=0.001)


async def test_what_is_asked_and_understood(company: Company) -> None:
    async with client(company) as source:
        (one,) = await source.newest()  # found by every search, but it is one article
    assert one.url == "https://www.loud.example.com/a?id=7"
    assert (one.title, one.summary) == ("A tour", "They go & play.")
    assert (one.domain, one.publisher) == ("loud.example.com", "Loud Paper")
    assert source.is_complete
    assert len(company.asked) == len(SEARCHES)
    assert company.most_at_once == 1
    for address, headers in company.asked:
        assert headers["x-access-key"] == "the-key"
        assert "the-key" not in address
        query = parse_qs(urlsplit(address).query)
        # The free plan refuses more of either.
        assert query["size"] == ["10"]
        assert len(query["q"][0]) <= 100
    assert len(SEARCHES) * 48 <= 200


@pytest.fixture
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """How long it waited before asking again, without really waiting."""
    waits: list[float] = []
    really = asyncio.sleep

    async def sleep(seconds: float) -> None:
        if seconds > 0.01:
            waits.append(seconds)
        await really(0.001)

    monkeypatch.setattr("news_service.articles.asyncio", SimpleNamespace(sleep=sleep))
    return waits


async def test_after_the_limit_it_stops_until_the_next_run(
    company: Company, waits: list[float]
) -> None:
    for headers in ({}, {"Retry-After": "889"}, {"Retry-After": "soon"}):
        company.asked, company.failing, company.headers = [], 1, headers
        async with client(company) as source:
            assert await source.newest() == []
            assert not source.is_complete
        assert (len(company.asked), waits) == (1, [])


async def test_a_short_wait_is_kept(company: Company, waits: list[float]) -> None:
    company.failing, company.headers = 1, {"Retry-After": "7"}
    async with client(company) as source:
        assert len(await source.newest()) == 1
        assert source.is_complete
    assert waits == [7]
    assert len(company.asked) == len(SEARCHES) + 1


async def test_it_stops_when_nothing_is_left(company: Company) -> None:
    company.left = "0"
    async with client(company) as source:
        assert len(await source.newest()) == 1  # what it got is kept
        assert not source.is_complete
    assert len(company.asked) == 1


async def test_if_it_is_broken_each_wait_is_longer(company: Company, waits: list[float]) -> None:
    company.status, company.failing = 503, 3
    address = f"http://127.0.0.1:{company.port}/api/2/news"
    async with NewsData("the-key", address=address) as source:
        assert len(await source.newest()) == 1
        assert source.is_complete
        first, second, third = (one for one in waits if one != 1)  # 1 is the usual pause
        assert 2 <= first <= 4 <= second <= 8 <= third <= 16
        company.asked, company.failing = [], 100
        assert await source.newest() == []
        assert not source.is_complete
    assert len(company.asked) == 1 + MOST_AGAIN


async def test_without_a_connection_it_gives_up(company: Company, waits: list[float]) -> None:
    company.port = 1
    async with NewsData("the-key", address="http://127.0.0.1:1/") as source:
        assert await source.newest() == []
        assert not source.is_complete
    assert len(waits) == MOST_AGAIN


async def test_what_asking_again_cannot_help(company: Company, waits: list[float]) -> None:
    company.status, company.failing = 422, 1
    async with client(company) as source:
        assert len(await source.newest()) == 1  # one wrong search does not cost the others
        assert not source.is_complete
    assert len(company.asked) == len(SEARCHES)
    company.asked, company.status, company.failing = [], 401, 1
    async with client(company) as source:
        assert await source.newest() == []
    assert (len(company.asked), waits) == (1, [])


async def test_strange_articles_are_left_out(company: Company) -> None:
    good = row(url="https://fine.example.com/")
    company.rows = [
        None,
        "text",
        row(title=None),
        row(title=" \u200b "),
        row(url="javascript:alert(1)"),
        row(url="https://user:pass@example.com/"),
        row(url='https://example.com/"><script>'),
        row(url="https://under_score.example.com/"),
        row(url=f"https://example.com/{'a' * 2000}"),
        row(published_at="yesterday"),
        row(published_at="2026-12-30 06:15:00"),
        good,
    ]
    async with client(company) as source:
        assert [one.url for one in await source.newest()] == ["https://fine.example.com/"]


def test_the_same_article_has_one_address() -> None:
    same = "https://example.com/story?id=1"
    assert clean_url("HTTP://EXAMPLE.com/story?id=1&utm_medium=x&fbclid=y#part") == same
    assert clean_url(" https://example.com/story?gclid=z&id=1") == same
    assert clean_url("https://example.com") == "https://example.com/"
    assert clean_url("https://example.com/story?id=2") != same


def test_a_title_cannot_carry_tricks() -> None:
    assert one_line("a\x00b\ud800c\u202ed\n\n  e &lt;b&gt;") == "a b c d e <b>"
    found = read(row(title="x" * 900, source=None))
    assert found is not None
    assert (len(found.title), found.publisher) == (300, "loud.example.com")
