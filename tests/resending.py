"""What a service sends when Search wants everything again."""

from collections.abc import Sequence

import pytest
from frikkinwave.jobs.v1.search_reindex_pb2 import SearchReindexJob
from frikkinwave_service import resend
from frikkinwave_service.database import Database
from frikkinwave_service.kafka import Publisher, Record


class Recorder(Publisher):
    def __init__(self) -> None:
        super().__init__("nowhere")
        self.records: list[Record] = []

    async def publish(self, records: Sequence[Record]) -> None:
        self.records += records


async def everything(
    database: Database, page: resend.Page, monkeypatch: pytest.MonkeyPatch
) -> dict[str, SearchReindexJob]:
    """By ID. In small pages, so that a mistake between two pages shows."""
    monkeypatch.setattr(resend, "PAGE", 2)
    recorder = Recorder()
    count = await resend.resend(database, recorder, "test", page)
    assert count == len(recorder.records)
    found = {}
    for record in recorder.records:
        assert record.topic == "search.reindex"
        assert record.value
        job = SearchReindexJob.FromString(record.value)
        key = job.metadata.aggregate_id
        assert record.key == key.encode()
        assert key not in found, "sent twice"
        assert job.metadata.event_id
        assert job.metadata.HasField("occurred_at")
        found[key] = job
    return found
