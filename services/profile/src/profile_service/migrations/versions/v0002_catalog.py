"""Fills the fixed lists. When contracts/catalog gains an entry, add a migration that
calls fill_catalog again.
"""

import json
from importlib.resources import files

from frikkinwave_service.migrations import connection

revision = "0002"
down_revision = "0001"


def fill_catalog() -> None:
    lists = files("frikkinwave") / "catalog"
    conn = connection()
    for statement, name in (
        (
            """INSERT INTO instruments (id, name) VALUES (%(id)s, %(name)s)
               ON CONFLICT (id) DO UPDATE SET name = excluded.name""",
            "instruments",
        ),
        (
            """INSERT INTO genres (id, name) VALUES (%(id)s, %(name)s)
               ON CONFLICT (id) DO UPDATE SET name = excluded.name""",
            "genres",
        ),
    ):
        items = json.loads((lists / f"{name}.json").read_text())
        with conn.cursor() as cursor:
            cursor.executemany(statement, items)


def upgrade() -> None:
    fill_catalog()
