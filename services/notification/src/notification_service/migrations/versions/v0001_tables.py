from pathlib import Path

from frikkinwave_service.migrations import EVENT_TABLES_V1, run_sql

revision = "0001"
down_revision = None


def upgrade() -> None:
    run_sql(EVENT_TABLES_V1, Path(__file__).with_suffix(".sql"))
