"""The script that fills Secret Manager, with a pretended gcloud."""

import json
from collections import defaultdict
from collections.abc import Callable

import pytest
from frikkinwave_service.models import StoredKey

from scripts import cloud_secrets
from scripts.cloud_secrets import DATABASES, FROM_OTHERS, GRAFANA, SERVICES, fill


class Google:
    def __init__(self) -> None:
        self.boxes: dict[str, list[str]] = defaultdict(list)

    def __call__(self, command: list[str], give: str | None) -> str:
        # Everybody on this machine can read the arguments of a running program.
        assert not any("typed-" in word or "PASSWORD" in word for word in command)
        match command[2]:
            case "list":
                return "1\n" if self.boxes[command[3]] else ""
            case "access":
                return self.boxes[command[5]][-1]
            case _:
                assert give is not None
                self.boxes[command[3]].append(give)
                return ""


def test_it_adds_what_is_missing_and_changes_nothing(capsys: pytest.CaptureFixture[str]) -> None:
    google, asked = Google(), list[str]()

    def ask(question: str) -> str:
        asked.append(question)
        return "" if "OPENAI" in question else f"typed-{question.split()[0]}"

    missing = fill("production", ask, google)
    assert sorted(missing) == ["production-news: OPENAI_KEY", "production-search: OPENAI_KEY"]
    others = {name for names in FROM_OTHERS.values() for name in names}
    assert len(asked) == len(others) + len(GRAFANA)
    first = {box: json.loads(versions[-1]) for box, versions in google.boxes.items()}
    assert first.keys() == {
        "databases-admin",
        "grafana",
        *(f"production-{name}" for name in SERVICES),
    }
    assert first["production-social"]["R2_ACCESS_KEY_ID"] == "typed-R2_ACCESS_KEY_ID"
    passwords = {
        first[f"production-{name}"]["DB_PASSWORD"] for names in DATABASES.values() for name in names
    }
    assert len(passwords) == 9

    asked.clear()
    fill("production", ask, google)
    assert {json.dumps(json.loads(versions[-1])) for versions in google.boxes.values()} == {
        json.dumps(value) for value in first.values()
    }
    assert {len(versions) for versions in google.boxes.values()} == {1}
    assert asked == ["OPENAI_KEY (production): "]

    shown = capsys.readouterr().out
    assert not any(value in shown for box in first.values() for value in box.values() if value)


def test_a_stored_key_is_never_shown() -> None:
    assert "sk-1" not in f"{StoredKey('sk-1')!r}"


def test_one_group_can_be_asked_for_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    asked = []

    def typed(question: str) -> str:
        asked.append(question)
        return "typed"

    answers = {}

    def pretended(environment: str, ask: Callable[[str], str], _google: object) -> list[str]:
        for name in ("GOOGLE_CLIENT_ID", "R2_ACCESS_KEY_ID"):
            answers[name] = ask(f"{name} ({environment}): ")
        return []

    monkeypatch.setattr(cloud_secrets, "fill", pretended)
    monkeypatch.setattr("getpass.getpass", typed)
    monkeypatch.setattr("sys.argv", ["cloud_secrets", "production", "R2"])
    cloud_secrets.main()
    assert asked == ["R2_ACCESS_KEY_ID (production): "]
    assert answers == {"GOOGLE_CLIENT_ID": "", "R2_ACCESS_KEY_ID": "typed"}
