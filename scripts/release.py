"""Inside GitHub Actions: writes down which version an environment runs.

    python3 scripts/release.py staging <commit> '["auth", ...]'   what was just built
    python3 scripts/release.py production                          what staging runs

The branch `releases` holds one folder for each environment: a copy of deploy/ as it was at
that commit, and release.yaml, which says what runs. Argo CD follows it. Its history is the
list of all releases, and a changed setting is a release, too.
"""

import argparse
import json
import shutil
import subprocess
import tempfile
from pathlib import Path

BRANCH = "releases"
DEPLOY = Path(__file__).parent.parent / "deploy"


def git(*command: str, inside: Path | None = None, check: bool = True) -> str:
    done = subprocess.run(
        ["git", *command],  # noqa: S607
        cwd=inside,
        capture_output=True,
        text=True,
        check=False,
    )
    if check and done.returncode:
        raise SystemExit(f"git {command[0]} failed: {done.stderr}")
    return done.stdout


def write(folder: Path, environment: str, commit: str, built: list[str]) -> None:
    whole = folder / environment
    file = whole / "release.yaml"
    # JSON is YAML, too, and needs no package here.
    old = json.loads(file.read_text()) if file.exists() else {"images": {}}
    shutil.rmtree(whole, ignore_errors=True)
    if environment == "production":
        shutil.copytree(folder / "staging", whole)
        return
    shutil.copytree(DEPLOY, whole)
    images = old["images"] | dict.fromkeys(built, commit)
    release = {"revision": commit, "images": dict(sorted(images.items()))}
    file.write_text(json.dumps(release, indent=2) + "\n")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("environment", choices=["staging", "production"])
    parser.add_argument("commit", nargs="?", default="")
    parser.add_argument("built", nargs="?", default="[]")
    wanted = parser.parse_args()
    with tempfile.TemporaryDirectory() as name:
        folder = Path(name) / "tree"
        if git("ls-remote", "origin", f"refs/heads/{BRANCH}"):
            git("fetch", "origin", BRANCH)
            git("worktree", "add", "-B", BRANCH, str(folder), "FETCH_HEAD")
        else:
            git("worktree", "add", "--orphan", "-b", BRANCH, str(folder))
        write(folder, wanted.environment, wanted.commit, json.loads(wanted.built))
        git("add", "--all", inside=folder)
        if not git("status", "--porcelain", inside=folder):
            print("Nothing changed")
            return
        robot = "github-actions[bot]"
        email = "41898282+github-actions[bot]@users.noreply.github.com"
        who = ["-c", f"user.name={robot}", "-c", f"user.email={email}"]
        git(*who, "commit", "-m", f"Release to {wanted.environment}", inside=folder)
        git("push", "origin", BRANCH, inside=folder)


if __name__ == "__main__":
    main()
