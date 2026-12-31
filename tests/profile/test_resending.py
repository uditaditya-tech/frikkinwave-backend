import pytest
from profile_service import searchable

from tests.profile.conftest import World
from tests.resending import everything

pytestmark = pytest.mark.anyio


async def test_search_gets_what_the_last_event_said(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    people = [await world.musician() for _ in range(5)]
    band = await world.band(*people[:2])
    ids = [row[0] for row in world.db.rows("SELECT id FROM profiles ORDER BY id")]
    hidden, gone = ids[0], ids[1]
    world.db.run(
        "UPDATE profiles SET status = 'hidden', hidden_reasons = '{moderator}' WHERE id = %s",
        hidden,
    )
    world.db.run("UPDATE profiles SET status = 'deleted' WHERE id = %s", gone)
    found = await everything(world.database, searchable.page, monkeypatch)
    # A hidden one can be shown again, and Search must know then what it is.
    assert set(found) == {str(one) for one in ids if one != gone}
    last = world.events(band)[-1]
    if str(gone) != str(band):
        assert found[str(band)].metadata.aggregate_version == last.metadata.aggregate_version
        assert found[str(band)].profile.display_name
