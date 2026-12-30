"""Waiting that ends early when the program is told to stop."""

import asyncio
import random


async def pause(seconds: float, stop: asyncio.Event) -> bool:
    """True if it was cut short by stop."""
    try:
        await asyncio.wait_for(stop.wait(), seconds)
    except TimeoutError:
        return False
    return True


class Backoff:
    """Doubles the wait after each failure. Random, so pods do not retry together."""

    def __init__(self, first: float = 0.1, longest: float = 15.0) -> None:
        self._first = first
        self._longest = longest
        self._failures = 0

    def next(self) -> float:
        limit = min(self._longest, self._first * 2 ** min(self._failures, 20))
        self._failures += 1
        return round(random.uniform(limit / 2, limit), 3)  # noqa: S311 - not a secret

    def reset(self) -> None:
        self._failures = 0
