"""Fill Google's Secret Manager. Adds what is missing, changes and shows nothing else.

    uv run python -m scripts.cloud_secrets production
    uv run python -m scripts.cloud_secrets production R2     only what starts with R2

Passwords and keys that only our own services share are made here. Those of others
(Google sign-in, R2, NewsData.io, ...) are asked for: they are typed or pasted, and not
shown. Enter alone skips one, and the next run asks again.

infra/foundation makes the empty boxes first. None of this goes through Terraform, because
its state would keep a copy.
"""

import argparse
import base64
import getpass
import json
import secrets
import subprocess
from collections.abc import Callable

from cryptography.hazmat.primitives.asymmetric import ec
from jwt.algorithms import ECAlgorithm

DATABASES = {
    "core": ["auth", "profile", "social", "concert", "opportunity", "news"],
    "activity": ["feed", "chat", "notification"],
}
R2 = ["R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY"]
# service --> what only somebody else can give.
FROM_OTHERS = {
    "auth": ["GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET"],
    "media-worker": [*R2, "GOOGLE_VISION_KEY"],
    "news": ["NEWSDATA_KEY", "OPENAI_KEY"],
    "opportunity": R2,
    "profile": R2,
    "search": ["OPENAI_KEY"],
    "social": R2,
}
SERVICES = sorted({*FROM_OTHERS, *(name for names in DATABASES.values() for name in names)})
# Grafana Cloud shows all of these on one page. Without them the clusters keep their own
# metrics, and nothing else is collected.
GRAFANA = [
    *("METRICS_URL", "METRICS_USER", "LOGS_URL", "LOGS_USER", "TRACES_URL", "TRACES_USER"),
    "GRAFANA_TOKEN",
]
CONFIGURATION = "frikkinwave"  # the login that may touch this project

Gcloud = Callable[[list[str], str | None], str]


def signing_keys() -> str:
    key = ECAlgorithm.to_jwk(ec.generate_private_key(ec.SECP256R1()), as_dict=True)
    name = f"key-{secrets.token_hex(4)}"
    return json.dumps({"signing": name, "keys": [key | {"kid": name}]})


def ours(service: str) -> dict[str, Callable[[], str]]:
    """What nobody outside has to know, and how it is made."""
    made: dict[str, Callable[[], str]] = {}
    if any(service in names for names in DATABASES.values()):
        made["DB_PASSWORD"] = lambda: secrets.token_hex(24)
    if service == "auth":
        made["FLOW_KEY"] = lambda: base64.urlsafe_b64encode(secrets.token_bytes(32)).decode()
        made["SIGNING_KEYS"] = signing_keys
    return made


def gcloud(command: list[str], give: str | None = None) -> str:
    done = subprocess.run(
        ["gcloud", "--configuration", CONFIGURATION, *command],  # noqa: S607
        input=give,
        capture_output=True,
        text=True,
        check=False,
    )
    if done.returncode:
        raise SystemExit(f"gcloud {' '.join(command[:3])} failed:\n{done.stderr[-1500:]}")
    return done.stdout


def fill(environment: str, ask: Callable[[str], str], google: Gcloud) -> list[str]:
    """Returns what is still missing."""
    missing = []
    wanted = {f"{environment}-{name}": (ours(name), FROM_OTHERS.get(name, [])) for name in SERVICES}
    wanted["databases-admin"] = ({"PASSWORD": lambda: secrets.token_hex(24)}, [])
    wanted["grafana"] = ({}, GRAFANA)
    known: dict[str, str] = {}  # R2's key is the same for four services: asked for once
    for box, (made, others) in wanted.items():
        some = google(
            ["secrets", "versions", "list", box, "--filter=state=enabled", "--format=value(name)"],
            None,
        )
        have = (
            json.loads(google(["secrets", "versions", "access", "latest", "--secret", box], None))
            if some.strip()
            else {}
        )
        new = {name: make() for name, make in made.items() if name not in have}
        for name in others:
            if have.get(name):
                known.setdefault(name, have[name])
                continue
            if name not in known:
                known[name] = ask(f"{name} ({environment}): ").strip()
            if known[name] or name not in have:
                new[name] = known[name]  # empty, too: a service refuses to start without it
            if not known[name]:
                missing.append(f"{box}: {name}")
        if any(have.get(name) != value for name, value in new.items()):
            google(["secrets", "versions", "add", box, "--data-file=-"], json.dumps(have | new))
            print(f"{box}: added {', '.join(new)}")
    return missing


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("environment", choices=["production", "staging"])
    parser.add_argument("only", nargs="?", default="", help="ask only for names that start so")
    args = parser.parse_args()

    def ask(question: str) -> str:
        return getpass.getpass(question) if question.startswith(args.only) else ""

    for name in fill(args.environment, ask, gcloud):
        print(f"Still empty: {name}")


if __name__ == "__main__":
    main()
