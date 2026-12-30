"""Links that people paste, and addresses of our own images."""

import os
import re
from urllib.parse import parse_qs, urlsplit


def youtube_video_id(url: str) -> str | None:
    """Only the ID is kept, so no other address can ever be shown or opened."""
    try:
        parts = urlsplit(url.strip())
        host = (parts.hostname or "").removeprefix("www.").removeprefix("m.")
    except ValueError:
        return None
    if parts.scheme not in {"http", "https"}:
        return None
    path = parts.path.strip("/").split("/")
    found = ""
    if host == "youtu.be":
        found = path[0]
    elif host in {"youtube.com", "music.youtube.com", "youtube-nocookie.com"}:
        if path == ["watch"]:
            found = parse_qs(parts.query).get("v", [""])[0]
        elif len(path) == 2 and path[0] in {"shorts", "live", "embed"}:
            found = path[1]
    return found if re.fullmatch(r"[A-Za-z0-9_-]{11}", found) else None


def is_https(url: str) -> bool:
    """A whole address, without spaces or control characters that could disguise it."""
    try:
        parts = urlsplit(url)
        return (
            parts.scheme == "https"
            and bool(parts.hostname)
            and url.isprintable()
            and " " not in url
        )
    except ValueError:
        return False


def public_url(key: str, width: int) -> str:
    return f"{os.environ.get('MEDIA_URL', '')}/{key}/{width}.webp"
