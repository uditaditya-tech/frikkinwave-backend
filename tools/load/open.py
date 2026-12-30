"""Thousands of people with the site open. Run by scripts/load_open.py, in a container on
the services' own network, because the way in from the Mac would be measured too.

Prints one JSON line after each step. The script outside then looks at the service.
"""

import asyncio
import json
import sys
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import websockets
from confluent_kafka import Producer
from frikkinwave.events.v1.concert_pb2 import ConcertCancelled, ConcertEvent, ConcertSnapshot

AT_ONCE = 200


def say(step: str, **found: object) -> None:
    sys.stdout.write(json.dumps({"step": step, **found}) + "\n")
    sys.stdout.flush()
    sys.stdin.readline()  # until the script outside has looked


def spread(times: list[float]) -> dict[str, float]:
    ordered = sorted(times) or [0.0]
    at = {"p50": 0.5, "p95": 0.95, "p99": 0.99, "last": 1.0}
    return {
        name: round(ordered[min(int(len(ordered) * part), len(ordered) - 1)] * 1000)
        for name, part in at.items()
    }


async def open_all(people: list[dict[str, str]], connect: Any) -> tuple[list[Any], float]:
    turn = asyncio.Semaphore(AT_ONCE)

    async def one(person: dict[str, str]) -> Any:
        async with turn:
            return await connect(person)

    started = time.monotonic()
    lines = await asyncio.gather(*(one(person) for person in people))
    return lines, time.monotonic() - started


# --- Alerts ---


async def listen_for_alerts(person: dict[str, str]) -> asyncio.StreamReader:
    reader, writer = await asyncio.open_connection("live", 8000)
    KEEP.append(writer)
    writer.write(
        b"GET /v1/live HTTP/1.1\r\nHost: live\r\n"
        + f"Cookie: access_token={person['access_token']}\r\n\r\n".encode()
    )
    while (line := await reader.readline()) != b": connected\n":
        if not line:
            raise SystemExit("live refused a connection")
    return reader


KEEP: list[asyncio.StreamWriter] = []


async def alerts(people: list[dict[str, str]], concert: str, venue: str) -> None:
    readers, took = await open_all(people, listen_for_alerts)
    say("open", seconds=round(took, 1), each_second=round(len(readers) / took))
    await asyncio.sleep(10)
    say("idle")

    arrived: list[float] = []

    async def wait(reader: asyncio.StreamReader) -> None:
        while not (await reader.readline()).startswith(b"data: "):
            pass
        arrived.append(time.monotonic())

    waiting = [asyncio.create_task(wait(reader)) for reader in readers]
    fact = ConcertSnapshot(id=concert, venue_id=venue, title="Load", time_zone="UTC")
    fact.starts_at.FromDatetime(datetime.now(UTC) + timedelta(days=2))
    event = ConcertEvent(concert_cancelled=ConcertCancelled(concert=fact))
    event.metadata.event_id = str(uuid.uuid4())
    producer = Producer({"bootstrap.servers": "kafka:9092", "linger.ms": 0})
    started = time.monotonic()
    producer.produce("concert.events", event.SerializeToString(), concert)
    producer.flush(10)
    await asyncio.wait(waiting, timeout=40)
    say("told", people=len(arrived), ms=spread([at - started for at in arrived]))


# --- Chat ---


async def open_socket(person: dict[str, str]) -> websockets.ClientConnection:
    return await websockets.connect(
        "ws://chat:8000/v1/chat/socket",
        origin=websockets.Origin("http://localhost:3000"),
        additional_headers={"Cookie": f"access_token={person['access_token']}"},
        open_timeout=60,
        ping_interval=None,
        compression=None,
    )


async def chat(people: list[dict[str, str]], rates: list[int], seconds: int) -> None:
    lines, took = await open_all(people, open_socket)
    say("open", seconds=round(took, 1), each_second=round(len(lines) / took))
    await asyncio.sleep(10)
    say("idle")

    sent: dict[str, float] = {}
    acks: list[float] = []
    delivered: list[float] = []
    errors: list[str] = []

    async def listen(line: websockets.ClientConnection) -> None:
        async for text in line:
            now, frame = time.monotonic(), json.loads(text)
            if frame["type"] == "ack":
                acks.append(now - sent[frame["client_message_id"]])
            elif frame["type"] == "message":
                delivered.append(now - sent[frame["message"]["body"]])
            elif frame["type"] == "error":
                errors.append(frame["code"])

    listening = [asyncio.create_task(listen(line)) for line in lines]
    writers = [n for n, person in enumerate(people) if "conversation_id" in person]
    turn = 0
    for rate in rates:
        for found in (acks, delivered, errors):
            found.clear()
        started = time.monotonic()
        for number in range(rate * seconds):
            await asyncio.sleep(max(started + number / rate - time.monotonic(), 0))
            n = writers[turn % len(writers)]
            turn += 1
            client = str(uuid.uuid4())
            frame = {
                "type": "send",
                "acting_profile_id": people[n]["profile_id"],
                "conversation_id": people[n]["conversation_id"],
                "client_message_id": client,
                "body": client,
            }
            sent[client] = time.monotonic()
            await lines[n].send(json.dumps(frame))
        await asyncio.sleep(2)
        say(
            "sent",
            wanted=rate,
            acked=round(len(acks) / seconds),
            delivered=round(len(delivered) / seconds),
            errors=len(errors),
            kinds=sorted(set(errors)),
            ack_ms=spread(acks),
            delivery_ms=spread(delivered),
        )
    left = sum(line.close_code is not None for line in lines)
    for task in listening:
        task.cancel()
    say("end", closed_by_the_server=left)


def main() -> None:
    asked = json.loads(Path("/run.json").read_text())
    if asked["kind"] == "alerts":
        asyncio.run(alerts(asked["people"], asked["concert"], asked["venue"]))
    else:
        asyncio.run(chat(asked["people"], asked["rates"], asked["seconds"]))


main()
