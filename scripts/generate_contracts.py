"""Turn contracts/proto into the Python package in libs/contracts."""

import shutil
import sys
from importlib.resources import files
from pathlib import Path

from grpc_tools import protoc

ROOT = Path(__file__).parent.parent
PROTO = ROOT / "contracts/proto"
OUTPUT = ROOT / "libs/contracts/src"


def main() -> None:
    sources = sorted(str(path.relative_to(PROTO)) for path in PROTO.rglob("*.proto"))
    # Start empty, so a deleted proto file does not leave its code behind.
    shutil.rmtree(OUTPUT, ignore_errors=True)
    OUTPUT.mkdir(parents=True)
    failed = protoc.main(
        [
            "protoc",
            f"-I{PROTO}",
            f"-I{files('grpc_tools') / '_proto'}",
            f"--python_out={OUTPUT}",
            f"--grpc_python_out={OUTPUT}",
            f"--mypy_out=quiet:{OUTPUT}",
            f"--mypy_grpc_out=quiet:{OUTPUT}",
            *sources,
        ]
    )
    if failed:
        sys.exit("protoc failed")
    (OUTPUT / "frikkinwave/py.typed").touch()
    print(f"Generated code for {len(sources)} protobuf files")


if __name__ == "__main__":
    main()
