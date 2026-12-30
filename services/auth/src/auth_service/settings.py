import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True, slots=True)
class Settings:
    database_url: str
    kafka_bootstrap: str
    issuer: str
    audience: str
    signing_keys_file: Path
    # Encrypts the oauth_flow cookie.
    flow_key: str
    # Where browsers reach this service, and where the web app is.
    public_url: str
    web_url: str
    # The parent domain of both. Without one, as on localhost, cookies stay on
    # this host.
    cookie_domain: str | None
    google_client_id: str
    google_client_secret: str
    google_authorize_url: str
    google_token_url: str
    google_keys_url: str

    @staticmethod
    def from_environment() -> "Settings":
        env = os.environ
        return Settings(
            database_url=env["DATABASE_URL"],
            kafka_bootstrap=env["KAFKA_BOOTSTRAP"],
            issuer=env["TOKEN_ISSUER"],
            audience=env["TOKEN_AUDIENCE"],
            signing_keys_file=Path(env["SIGNING_KEYS_FILE"]),
            flow_key=env["FLOW_KEY"],
            public_url=env["PUBLIC_URL"].rstrip("/"),
            web_url=env["WEB_URL"].rstrip("/"),
            cookie_domain=env.get("COOKIE_DOMAIN") or None,
            google_client_id=env.get("GOOGLE_CLIENT_ID", ""),
            google_client_secret=env.get("GOOGLE_CLIENT_SECRET", ""),
            google_authorize_url=env.get(
                "GOOGLE_AUTHORIZE_URL", "https://accounts.google.com/o/oauth2/v2/auth"
            ),
            google_token_url=env.get("GOOGLE_TOKEN_URL", "https://oauth2.googleapis.com/token"),
            google_keys_url=env.get(
                "GOOGLE_KEYS_URL", "https://www.googleapis.com/oauth2/v3/certs"
            ),
        )
