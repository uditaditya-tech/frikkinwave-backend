"""What `release.py` writes to the branch that Argo CD follows."""

import os
import subprocess
from pathlib import Path

import pytest
import yaml

from scripts import release

ROOT = Path(__file__).parents[2]


def test_a_release_moves_only_what_was_built(tmp_path: Path) -> None:
    release.write(tmp_path, "staging", "one", ["auth", "feed"])
    release.write(tmp_path, "staging", "two", ["feed"])
    staging = yaml.safe_load((tmp_path / "staging.yaml").read_text())
    assert staging == {"revision": "two", "images": {"auth": "one", "feed": "two"}}
    release.write(tmp_path, "production", "", [])
    assert yaml.safe_load((tmp_path / "production.yaml").read_text()) == staging


def test_the_branch_and_the_way_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def git(*command: str, inside: str) -> str:
        who = ["-c", "user.name=x", "-c", "user.email=x@example.com", "-c", "commit.gpgsign=false"]
        done = subprocess.run(  # noqa: S603
            ["git", *who, *command],  # noqa: S607
            cwd=tmp_path / inside,
            capture_output=True,
            text=True,
            check=True,
        )
        return done.stdout

    for name in ("hub", "first", "second"):
        (tmp_path / name).mkdir()
    git("init", "--bare", "-b", "main", inside="hub")
    git("clone", str(tmp_path / "hub"), ".", inside="first")
    (tmp_path / "first/README.md").write_text("code")
    git("add", ".", inside="first")
    git("commit", "-m", "code", inside="first")
    git("push", "origin", "HEAD:main", inside="first")

    def start(folder: str, *arguments: str) -> None:
        monkeypatch.chdir(tmp_path / folder)
        monkeypatch.setattr("sys.argv", ["release.py", *arguments])
        release.main()

    start("first", "staging", "one", '["auth"]')
    # Every run on GitHub begins with a fresh copy.
    git("clone", "-b", "main", str(tmp_path / "hub"), ".", inside="second")
    start("second", "production")
    assert git("ls-tree", "--name-only", "releases", inside="hub").split() == [
        "production.yaml",
        "staging.yaml",
    ]
    assert git("log", "--format=%s", "releases", inside="hub").splitlines() == [
        "Release to production",
        "Release to staging",
    ]


def test_public_logs_do_not_name_our_project() -> None:
    text = (ROOT / ".github/workflows/publish.yml").read_text()
    assert "vars.GOOGLE" not in text
    steps = yaml.safe_load(text)["jobs"]["image"]["steps"]
    hides = steps[0]
    with_secrets = [step for step in steps if "secrets.GOOGLE" in str(step)]
    assert "::add-mask::" in hides["run"]
    assert with_secrets[0] is hides
    # What the step cuts out: the ID from one address and the number from the other.
    script = hides["run"].replace("::add-mask::", "")
    env = {
        "PATH": os.environ["PATH"],
        "IMAGES": "us-docker.pkg.dev/a-project/images",
        "PROVIDER": "projects/1234/locations/global",
    }
    done = subprocess.run(["bash", "-ec", script], env=env, capture_output=True, text=True)  # noqa: S603, S607
    assert done.stdout.split() == ["a-project", "1234"]
