"""Is this picture fit to be shown? Google Vision decides."""

import asyncio
import base64
import json
import urllib.error
import urllib.request
from typing import Protocol

from frikkinwave_service.errors import Unavailable
from frikkinwave_service.logs import Log

log = Log(__name__)
ADDRESS = "https://vision.googleapis.com/v1/images:annotate"
# From Google, in order. UNKNOWN counts as the worst: nobody has checked it.
LIKELIHOODS = ["VERY_UNLIKELY", "UNLIKELY", "POSSIBLE", "LIKELY", "VERY_LIKELY", "UNKNOWN"]


class ContentCheck(Protocol):
    async def allows(self, jpeg: bytes) -> bool:
        """Raises Unavailable when nobody can say right now. The image then waits."""


class StandIn:
    """Allows everything. For development, tests and load runs."""

    async def allows(self, jpeg: bytes) -> bool:  # noqa: ARG002
        return True


class GoogleVision:
    """Racy pictures are allowed on purpose: that would include ordinary stage clothes."""

    def __init__(
        self,
        key: str,
        *,
        adult: str = "LIKELY",
        violence: str = "VERY_LIKELY",
        address: str = ADDRESS,
    ) -> None:
        self._key = key
        self._refuse_from = {"adult": adult, "violence": violence}
        if unknown := {adult, violence} - set(LIKELIHOODS):
            raise ValueError(f"not a likelihood: {unknown}")
        self._address = address

    async def allows(self, jpeg: bytes) -> bool:
        found = await asyncio.to_thread(self._ask, jpeg)
        return all(
            LIKELIHOODS.index(found.get(kind, "UNKNOWN")) < LIKELIHOODS.index(limit)
            for kind, limit in self._refuse_from.items()
        )

    def _ask(self, jpeg: bytes) -> dict[str, str]:
        question = {
            "image": {"content": base64.b64encode(jpeg).decode()},
            "features": [{"type": "SAFE_SEARCH_DETECTION"}],
        }
        request = urllib.request.Request(  # noqa: S310 - our own setting
            self._address,
            json.dumps({"requests": [question]}).encode(),
            {"Content-Type": "application/json", "X-Goog-Api-Key": self._key},
        )
        try:
            with urllib.request.urlopen(request, timeout=15) as reply:  # noqa: S310
                (answer,) = json.loads(reply.read(1_000_000))["responses"]
            found = answer["safeSearchAnnotation"]
            return {kind: str(found[kind]) for kind in self._refuse_from if kind in found}
        except (OSError, KeyError, TypeError, ValueError) as error:
            # Also a wrong key or an empty account. An unchecked image is never
            # shown, so it waits until somebody has corrected that.
            status = error.code if isinstance(error, urllib.error.HTTPError) else None
            log.warning("The content check did not answer", http_status=status)
            raise Unavailable from error
