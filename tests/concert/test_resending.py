import pytest
from concert_service import searchable

from tests.concert.conftest import World
from tests.resending import everything

pytestmark = pytest.mark.anyio


async def test_search_gets_only_what_is_still_to_come(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    venue, band = world.venue(), world.band()
    coming = [await venue.concert(band) for _ in range(3)]
    over, cancelled = await venue.concert(), await venue.concert()
    world.begin(over)
    assert (await venue.cancel(cancelled)).status == 200
    assert (await venue.change(coming[0], title="New title")).status == 200
    found = await everything(world.database, searchable.page, monkeypatch)
    ours = {key for key, job in found.items() if job.concert.venue_id == venue.id}
    assert ours == {one["id"] for one in coming}
    last = world.events(coming[0])[-1]
    job = found[coming[0]["id"]]
    assert job.concert == last.concert_updated.concert
    assert job.metadata.aggregate_version == last.metadata.aggregate_version
