"""Inside GitHub Actions: trades GitHub's proof of who is running for a short-lived token of
Google. No key is stored anywhere (infra/foundation/identities.tf). Prints the token.
"""

import json
import os
import urllib.parse
import urllib.request


def ask(url: str, body: dict[str, str] | None = None, bearer: str = "") -> dict[str, str]:
    headers = {"Authorization": f"Bearer {bearer}"} if bearer else {}
    data = urllib.parse.urlencode(body).encode() if body else None
    request = urllib.request.Request(url, data, headers)  # noqa: S310
    with urllib.request.urlopen(request, timeout=20) as answer:  # noqa: S310
        found: dict[str, str] = json.load(answer)
    return found


def main() -> None:
    audience = f"//iam.googleapis.com/{os.environ['PROVIDER']}"
    address = os.environ["ACTIONS_ID_TOKEN_REQUEST_URL"]
    proof = ask(
        f"{address}&audience={urllib.parse.quote(audience, safe='')}",
        bearer=os.environ["ACTIONS_ID_TOKEN_REQUEST_TOKEN"],
    )["value"]
    token = ask(
        "https://sts.googleapis.com/v1/token",
        {
            "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
            "requested_token_type": "urn:ietf:params:oauth:token-type:access_token",
            "subject_token_type": "urn:ietf:params:oauth:token-type:jwt",
            "scope": "https://www.googleapis.com/auth/cloud-platform",
            "audience": audience,
            "subject_token": proof,
        },
    )["access_token"]
    print(token)


if __name__ == "__main__":
    main()
