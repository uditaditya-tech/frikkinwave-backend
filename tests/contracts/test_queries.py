"""A migration may add a column while services are running. Postgres then refuses a
prepared SELECT * once, because its answer would change shape. People would see an
error on every deploy. Naming the columns avoids it.
"""

import re

from tests.conftest import ROOT

STAR = re.compile(r"\b(?:SELECT|RETURNING) \*(?! FROM (?:\(|unnest))|\b\w+\.\*[,\s]")


def test_no_query_asks_for_every_column() -> None:
    files = [*ROOT.glob("services/*/src/**/*.py"), *ROOT.glob("libs/service/src/**/*.py")]
    assert files
    found = [
        f"{path.relative_to(ROOT)}: {match[0]}"
        for path in files
        for match in STAR.finditer(path.read_text())
    ]
    assert found == []
