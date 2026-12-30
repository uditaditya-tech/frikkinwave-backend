"""Storage in memory, for tests about our own rules. tests/media/test_storage.py holds
it to the same behaviour as the real R2.
"""

from collections.abc import Iterable
from datetime import UTC, datetime
from urllib.parse import quote

from frikkinwave_service.errors import Unavailable
from frikkinwave_service.storage import DOWNLOAD_LIFE, LINK_LIFE, Download, Missing, Upload


class MemoryStorage:
    def __init__(self) -> None:
        self.private: dict[str, bytes] = {}
        self.public: dict[str, bytes] = {}
        self.is_down = False

    def _knock(self) -> None:
        if self.is_down:
            raise Unavailable

    def upload_link(self, key: str, content_type: str, size: int) -> Upload:
        url = f"https://storage.invalid/{key}?size={size}"
        return Upload(url, {"Content-Type": content_type}, datetime.now(UTC) + LINK_LIFE)

    def download_link(self, key: str, file_name: str) -> Download:
        url = f"https://storage.invalid/{key}?name={quote(file_name)}"
        return Download(url, datetime.now(UTC) + DOWNLOAD_LIFE)

    async def read(self, key: str, at_most: int) -> bytes:
        self._knock()
        if key not in self.private:
            raise Missing
        return self.private[key][: at_most + 1]

    async def publish(self, key: str, body: bytes, content_type: str) -> None:
        self._knock()
        assert content_type == "image/webp"
        self.public[key] = body

    async def keep(self, source: str, key: str) -> None:
        self._knock()
        if source not in self.private:
            raise Missing
        self.private[key] = self.private[source]

    async def delete(self, *, images: Iterable[str] = (), private: Iterable[str] = ()) -> None:
        self._knock()
        for image in images:
            for key in [key for key in self.public if key.startswith(f"{image}/")]:
                del self.public[key]
        for key in private:
            self.private.pop(key, None)
