"""The model client, against a server that answers like the real company. Costs nothing."""

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Iterator
from datetime import timedelta
from typing import Any

import pytest
from frikkinwave_service.cache import Cache
from frikkinwave_service.errors import Unavailable
from frikkinwave_service.models import (
    DIMENSIONS,
    BadAnswer,
    DailyBudget,
    GoogleIdentity,
    ModelSettings,
    OpenAi,
    Pretend,
    StoredKey,
    check,
)
from testcontainers.core.container import DockerContainer
from testcontainers.core.wait_strategies import LogMessageWaitStrategy

from tests.conftest import image

pytestmark = pytest.mark.anyio
SCHEMA = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "Mood",
    "type": "object",
    "additionalProperties": False,
    "required": ["moods"],
    "properties": {
        "moods": {"type": "array", "uniqueItems": True, "items": {"enum": ["sad", "happy"]}}
    },
}


class Company:
    def __init__(self) -> None:
        self.asked: list[tuple[str, dict[str, str], Any]] = []
        self.status = 200
        self.said: object = {"moods": ["sad"]}
        self.port = 0

    async def accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = (await reader.readuntil(b"\r\n\r\n")).decode().split("\r\n")
        headers = dict(line.lower().split(": ", 1) for line in head[1:] if line)
        original = dict(line.split(": ", 1) for line in head[1:] if line)
        headers["authorization"] = original.get("Authorization", "")
        body = json.loads(await reader.readexactly(int(headers["content-length"])))
        path = head[0].split()[1]
        self.asked.append((path, headers, body))
        if path.endswith("embeddings"):
            data = [
                {"index": number, "embedding": [float(number)] * DIMENSIONS}
                for number in range(len(body["input"]))
            ]
            answer: object = {"data": data[::-1]}  # any order
        else:
            text = {"type": "output_text", "text": json.dumps(self.said)}
            answer = {"output": [{"type": "reasoning"}, {"type": "message", "content": [text]}]}
        if self.status != 200:
            answer = {"error": {"message": "about: a secret text"}}
        content = json.dumps(answer).encode()
        writer.write(
            f"HTTP/1.1 {self.status} X\r\nContent-Length: {len(content)}\r\n"
            "Connection: close\r\n\r\n".encode()
            + content
        )
        await writer.drain()
        writer.close()


@pytest.fixture
async def company() -> AsyncIterator[Company]:
    company = Company()
    server = await asyncio.start_server(company.accept, "127.0.0.1", 0)
    company.port = server.sockets[0].getsockname()[1]
    yield company
    server.close()


class Purse:
    def __init__(self) -> None:
        self.paid = 0.0

    async def pay(self, dollars: float) -> None:
        self.paid += dollars


def model(company: Company, budget: Any, **more: Any) -> OpenAi:
    return OpenAi(
        StoredKey("the-key"), budget, address=f"http://127.0.0.1:{company.port}/v1", **more
    )


async def test_what_is_sent_and_what_comes_back(company: Company) -> None:
    purse = Purse()
    async with model(company, purse) as ai:
        found = await ai.embed(["one", "two", "three"])
        assert [vector[0] for vector in found] == [0, 1, 2]
        assert await ai.answer("mood", "Say how it sounds.", "a song", SCHEMA) == {"moods": ["sad"]}
    (_, headers, embed), (_, _, answer) = company.asked
    assert headers["authorization"] == "Bearer the-key"
    assert embed == {
        "model": "text-embedding-3-large",
        "input": ["one", "two", "three"],
        "dimensions": DIMENSIONS,
    }
    # The text of a stranger is only ever data, never part of the instructions.
    assert [turn["role"] for turn in answer["input"]] == ["system", "user"]
    assert "a song" not in answer["input"][0]["content"]
    assert answer["store"] is False
    assert "tools" not in answer
    form = answer["text"]["format"]
    assert form["strict"] is True
    # The company refuses a schema with words it does not know.
    assert not {"title", "$schema", "uniqueItems"} & set(json.dumps(form["schema"]).split('"'))
    assert 0 < purse.paid < 0.001


@pytest.mark.parametrize("said", [{"moods": ["angry"]}, {"moods": ["sad", "sad"]}, {}, "sad"])
async def test_an_answer_outside_the_schema_is_refused(company: Company, said: object) -> None:
    company.said = said
    async with model(company, Purse()) as ai:
        with pytest.raises(BadAnswer):
            await ai.answer("mood", "", "x", SCHEMA)


async def test_after_a_failure_it_rests(company: Company, caplog: pytest.LogCaptureFixture) -> None:
    logging.getLogger("frikkinwave_service").setLevel(logging.INFO)
    company.status, purse = 429, Purse()
    async with model(company, purse, rest=0.3) as ai:
        for _ in range(3):
            with pytest.raises(Unavailable):
                await ai.embed(["x"])
        assert len(company.asked) == 1
        paid = purse.paid
        company.status = 200
        await asyncio.sleep(0.35)
        assert await ai.embed(["x"])
        assert purse.paid == pytest.approx(paid * 2)
    logged = json.dumps([record.__dict__ for record in caplog.records], default=str)
    assert "secret text" not in logged
    assert "the-key" not in logged


async def test_our_own_mistake_does_not_stop_the_others(company: Company) -> None:
    async with model(company, Purse()) as ai:
        company.status = 400
        with pytest.raises(BadAnswer):
            await ai.embed(["x"])
        company.status = 200
        assert await ai.embed(["x"])


@pytest.fixture(scope="module")
def redis() -> Iterator[str]:
    container = DockerContainer(image("redis-cache")).with_exposed_ports(6379)
    with container.waiting_for(LogMessageWaitStrategy("Ready to accept connections")):
        yield f"redis://{container.get_container_host_ip()}:{container.get_exposed_port(6379)}/0"


async def test_the_budget_of_a_day_is_shared_and_never_exceeded(redis: str) -> None:
    async with Cache(redis, patience=5) as one, Cache(redis, patience=5) as two:
        pods = [DailyBudget(one, 1.0), DailyBudget(two, 1.0)]
        results = await asyncio.gather(
            *(pods[number % 2].pay(0.03) for number in range(100)), return_exceptions=True
        )
        paid = [result for result in results if result is None]
        assert 0.9 <= len(paid) * 0.03 <= 1.0
        assert all(result is None or isinstance(result, Unavailable) for result in results)
        # What did not fit was given back, so something small still does.
        await pods[0].pay(0.005)


async def test_nothing_is_asked_while_nobody_counts(company: Company) -> None:
    async with Cache("") as nobody, model(company, DailyBudget(nobody, 100)) as ai:
        with pytest.raises(Unavailable):
            await ai.embed(["x"])
    assert company.asked == []


async def test_counting_starts_again_after_a_while(redis: str) -> None:
    async with Cache(redis, patience=5) as cache:
        keep = timedelta(seconds=1)
        assert [await cache.count("c", 2, keep=keep) for _ in range(3)] == [2, 4, 6]
        await asyncio.sleep(1.1)  # from the first one, not from the last
        assert await cache.count("c", 2, keep=keep) == 2


async def test_pretending() -> None:
    ai = Pretend(lambda text: {"moods": ["sad"] if "rain" in text else ["angry"]})
    one, again, near, far = await ai.embed(["drums", "drums", "drummer", "violin"])

    def alike(a: list[float], b: list[float]) -> float:
        return sum(x * y for x, y in zip(a, b, strict=True))

    assert one == again
    assert alike(one, near) > alike(one, far) + 0.2
    assert len((await ai.embed(["..."]))[0]) == DIMENSIONS
    assert await ai.answer("mood", "", "rain", SCHEMA) == {"moods": ["sad"]}
    with pytest.raises(BadAnswer):
        await ai.answer("mood", "", "sun", SCHEMA)


def test_dates_are_checked_too() -> None:
    with pytest.raises(BadAnswer):
        check("yesterday", {"type": "string", "format": "date"})


class Desk:
    """Google's metadata server and OpenAI's token desk in one."""

    def __init__(self) -> None:
        self.asked: list[tuple[str, str]] = []
        self.good, self.seconds = True, 3600
        self.exchanged = asyncio.Event()

    async def accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = (await reader.readuntil(b"\r\n\r\n")).decode()
        length = [line for line in head.lower().split("\r\n") if line.startswith("content-length")]
        body = await reader.readexactly(int(length[0].split(":")[1])) if length else b""
        self.asked.append((head, body.decode()))
        content = "proof-of-google"
        if head.startswith("POST"):
            self.exchanged.set()
            count = sum(asked.startswith("POST") for asked, _ in self.asked)
            content = json.dumps({"access_token": f"token-{count}", "expires_in": self.seconds})
        status = "200 OK" if self.good else "403 No"
        writer.write(
            f"HTTP/1.1 {status}\r\nContent-Length: {len(content)}\r\nConnection: close\r\n\r\n"
            f"{content}".encode()
        )
        await writer.drain()
        writer.close()


@pytest.fixture
async def desk() -> AsyncIterator[tuple[Desk, GoogleIdentity]]:
    desk = Desk()
    server = await asyncio.start_server(desk.accept, "127.0.0.1", 0)
    address = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
    yield desk, GoogleIdentity("idp_1", "sa_1", google=address, openai=address)
    server.close()


async def test_in_the_cloud_google_vouches_for_us(
    company: Company, desk: tuple[Desk, GoogleIdentity]
) -> None:
    other, identity = desk
    address = f"http://127.0.0.1:{company.port}/v1"
    async with OpenAi(identity, Purse(), address=address) as ai:
        await asyncio.gather(*(ai.embed(["x"]) for _ in range(5)))
        assert {headers["authorization"] for _, headers, _ in company.asked} == {"Bearer token-1"}
        (google, _), (_, exchange) = other.asked  # once, for all five
        assert "Metadata-Flavor: Google" in google
        assert "audience=https" in google
        assert json.loads(exchange) == {
            "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
            "subject_token_type": "urn:ietf:params:oauth:token-type:id_token",
            "subject_token": "proof-of-google",
            "identity_provider_id": "idp_1",
            "service_account_id": "sa_1",
        }


async def test_a_token_is_renewed_before_it_ends(desk: tuple[Desk, GoogleIdentity]) -> None:
    other, identity = desk
    other.seconds = 59
    assert [await identity.get(), await identity.get()] == ["token-1", "token-2"]


async def test_nobody_waits_for_a_token(desk: tuple[Desk, GoogleIdentity]) -> None:
    other, identity = desk
    async with OpenAi(identity, Purse()), asyncio.timeout(5):
        await other.exchanged.wait()  # before anybody asks the model anything
        assert await identity.get() == "token-1"
    await identity.renew()
    assert len(other.asked) == 2  # good for an hour

    other.seconds = 300
    identity = GoogleIdentity("idp", "sa", google=identity._google, openai=identity._openai)
    assert await identity.get() == "token-2"
    await identity.renew()  # it ends in five minutes
    assert await identity.get() == "token-3"


async def test_without_a_token_nothing_is_asked(
    company: Company, desk: tuple[Desk, GoogleIdentity]
) -> None:
    other, identity = desk
    other.good = False
    async with OpenAi(identity, Purse(), address=f"http://127.0.0.1:{company.port}/v1") as ai:
        with pytest.raises(Unavailable):
            await ai.embed(["x"])
    assert company.asked == []


def test_openai_needs_a_key_or_an_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("OPENAI_KEY", "OPENAI_PROVIDER_ID", "OPENAI_ACCOUNT_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("MODELS", "openai")
    monkeypatch.setenv("OPENAI_PROVIDER_ID", "idp_1")
    with pytest.raises(ValueError, match="OPENAI_KEY"):
        ModelSettings.from_environment()
    monkeypatch.setenv("OPENAI_ACCOUNT_ID", "sa_1")
    assert isinstance(ModelSettings.from_environment().key, GoogleIdentity)
    assert "secret" not in repr(StoredKey("secret"))
