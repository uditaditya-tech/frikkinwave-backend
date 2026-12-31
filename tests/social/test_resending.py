from datetime import UTC, datetime, timedelta

import pytest
from social_service import searchable

from tests.resending import everything
from tests.social.conftest import World

pytestmark = pytest.mark.anyio


async def test_search_gets_only_what_everybody_can_see(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    author = world.person()
    visible = [await author.post(caption=f"post {number}") for number in range(3)]
    deleted = await author.post()
    waiting, _ = await author.start_post()
    assert (await author.ask("DELETE", f"/v1/posts/{deleted}")).status == 204
    before = datetime.now(UTC)
    found = await everything(world.database, searchable.page, monkeypatch)
    assert waiting not in found
    ours = {key for key, job in found.items() if job.post.author_profile_id == author.id}
    assert ours == set(visible)
    job = found[visible[0]]
    assert job.post == world.events(visible[0])[-1].post_published
    # Older than it is, so that a deletion at this moment wins.
    read_at = job.metadata.occurred_at.ToDatetime(UTC)
    assert before - timedelta(seconds=7) < read_at < before
    assert job.metadata.aggregate_version == 0
