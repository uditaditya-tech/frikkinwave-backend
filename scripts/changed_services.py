"""Print, as JSON, the services whose images a change affects."""

import argparse
import json
import subprocess
from collections.abc import Iterable
from pathlib import Path

ROOT = Path(__file__).parent.parent
# A change to any of these can change every image.
SHARED = (
    ".dockerignore",
    ".github/workflows/pull-request.yml",
    "Dockerfile",
    "Makefile",
    "contracts/catalog/",
    "contracts/proto/",
    "libs/",
    "pyproject.toml",
    "scripts/",
    "uv.lock",
)


def affected(changed: Iterable[str], services: Iterable[str]) -> list[str]:
    changed = list(changed)
    if any(path.startswith(SHARED) for path in changed):
        return sorted(services)
    return sorted(s for s in services if any(p.startswith(f"services/{s}/") for p in changed))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", help="the commit to compare with")
    base = parser.parse_args().base
    services = [path.parent.name for path in ROOT.glob("services/*/pyproject.toml")]
    found = subprocess.run(
        ["git", "diff", "--name-only", "--no-renames", f"{base}...HEAD"],  # noqa: S607
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    # An unknown commit, such as the first push of a branch: build everything.
    names = found.stdout.splitlines() if found.returncode == 0 else services
    print(json.dumps(affected(names, services) if found.returncode == 0 else sorted(names)))


if __name__ == "__main__":
    main()
