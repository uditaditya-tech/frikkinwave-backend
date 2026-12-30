"""Brings a service's database up to date, before the new version starts.

Alembic decides which files to run. The changes themselves are plain SQL.
"""

from pathlib import Path

import psycopg
from alembic import op
from alembic.config import Config
from alembic.runtime.environment import EnvironmentContext
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool

LOCK = "SELECT pg_advisory_lock(hashtext('migrations'))"


def upgrade(address: str, folder: Path) -> None:
    """address must lead straight to Postgres. The lock belongs to a session, which
    PgBouncer would hand to somebody else.
    """

    def connect() -> psycopg.Connection:
        connection = psycopg.connect(address, connect_timeout=10)
        # Two pods may start at once: the second waits, then finds nothing to do.
        connection.execute(LOCK)
        # A change that waits for a busy table makes every later query wait behind
        # it. Better to fail and be tried again.
        connection.execute("SET lock_timeout = '5s'")
        connection.commit()
        return connection

    scripts = ScriptDirectory(str(folder))
    engine = create_engine("postgresql+psycopg://", creator=connect, poolclass=NullPool)
    with (
        engine.connect() as bind,
        EnvironmentContext(
            Config(), scripts, fn=lambda now, _: scripts._upgrade_revs("head", now)
        ) as environment,
    ):
        environment.configure(connection=bind, transaction_per_migration=True)
        with environment.begin_transaction():
            environment.run_migrations()


def connection() -> psycopg.Connection:
    """For use in a migration. Goes straight to the driver, because SQLAlchemy would
    read a colon in a comment as a parameter.
    """
    driver = op.get_bind().connection.driver_connection
    assert isinstance(driver, psycopg.Connection)  # noqa: S101
    return driver


def run_sql(*files: Path) -> None:
    for file in files:
        connection().execute(file.read_bytes())


EVENT_TABLES_V1 = Path(__file__).with_name("event_tables_v1.sql")
