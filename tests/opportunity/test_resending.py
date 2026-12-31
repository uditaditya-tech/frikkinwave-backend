import pytest
from opportunity_service import searchable

from tests.opportunity.conftest import World
from tests.resending import everything

pytestmark = pytest.mark.anyio


async def test_search_gets_only_what_is_open(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    band = world.band()
    still_open = [await band.post() for _ in range(3)]
    closed, over = await band.post(), await band.post()
    world.db.run("UPDATE opportunities SET status = 'closed' WHERE id = %s", closed)
    world.db.run(
        "UPDATE opportunities SET closes_at = now() - interval '1 minute' WHERE id = %s", over
    )
    found = await everything(world.database, searchable.page, monkeypatch)
    ours = {key for key, job in found.items() if job.opportunity.author_profile_id == band.id}
    assert ours == set(still_open)
    event = world.events(still_open[0])[-1]
    job = found[still_open[0]]
    assert job.opportunity == event.opportunity_posted.opportunity
    assert job.metadata.aggregate_version == event.metadata.aggregate_version
