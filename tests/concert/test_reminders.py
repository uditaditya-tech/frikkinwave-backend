"""Exactly one reminder per concert and start time."""

import asyncio

import pytest
from concert_service.reminders import remind

from tests.concert.conftest import World, in_hours
from tests.fake_profile import status_changed

pytestmark = pytest.mark.anyio
DUE = "concert_reminder_due"


async def test_reminding_once(world: World) -> None:
    venue, band = world.venue(), world.band()
    soon, far = await venue.concert(band), await venue.concert(starts_at=in_hours(200))
    await world.remind()
    assert DUE not in world.facts(soon) + world.facts(far)
    a_day_later(world, soon)
    for _ in range(3):
        await world.remind()
    assert world.facts(soon) == ["concert_created", DUE]
    told = world.events(soon)[-1].concert_reminder_due.concert
    assert list(told.performer_band_ids) == [band.id]
    assert DUE not in world.facts(far)


def a_day_later(world: World, concert: dict[str, object]) -> None:
    """The concert is 20 hours away now."""
    world.db.run(
        "UPDATE concerts SET starts_at = now() + interval '20 hours' WHERE id = %s", concert["id"]
    )


async def test_moving_a_concert_reminds_again(world: World) -> None:
    venue = world.venue()
    concert = await venue.concert()
    a_day_later(world, concert)
    await world.remind()
    now = await venue.get(f"/v1/concerts/{concert['id']}")
    moved = await venue.change(now, starts_at=in_hours(22))
    await world.remind()
    assert world.facts(concert).count(DUE) == 2
    await venue.change(moved.body | {"version": moved.body["version"] + 1}, title="New name")
    await world.remind()
    assert world.facts(concert).count(DUE) == 2


async def test_announced_on_the_last_day(world: World) -> None:
    """The announcement is the reminder, unless the concert is moved."""
    venue = world.venue()
    concert = await venue.concert(starts_at=in_hours(5))
    await world.remind()
    assert world.facts(concert) == ["concert_created"]
    await venue.change(concert, starts_at=in_hours(7))
    await world.remind()
    assert world.facts(concert) == ["concert_created", "concert_updated", DUE]


async def test_not_for_cancelled_or_hidden_ones(world: World) -> None:
    off, hidden = world.venue(), world.venue()
    cancelled, unseen = await off.concert(), await hidden.concert()
    await off.cancel(cancelled)
    await world.react(status_changed(hidden.id, "hidden", 2))
    for concert in (cancelled, unseen):
        a_day_later(world, concert)
    await world.remind()
    assert DUE not in world.facts(cancelled) + world.facts(unseen)
    await world.react(status_changed(hidden.id, "active", 3))
    await world.remind()
    assert world.facts(unseen).count(DUE) == 1


async def test_jobs_at_the_same_time_and_one_that_crashes(world: World) -> None:
    venue = world.venue()
    made = [await venue.concert() for _ in range(30)]
    for concert in made:
        a_day_later(world, concert)

    class Crash(Exception):
        pass

    async def crash() -> None:
        async with world.database.transaction() as conn:
            assert await remind(conn, limit=10) == 10
            raise Crash

    with pytest.raises(Crash):
        await crash()
    assert all(DUE not in world.facts(concert) for concert in made)

    async def job() -> int:
        sent = 0
        while True:
            async with world.database.transaction() as conn:
                if not (count := await remind(conn, limit=4)):
                    return sent
                sent += count

    assert sum(await asyncio.gather(*(job() for _ in range(4)))) == 30
    assert all(world.facts(concert).count(DUE) == 1 for concert in made)
