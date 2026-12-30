"""The real R2, and the stand-in other tests use, must behave the same.

Needs R2_TEST_* in .env or the environment. On GitHub they must be there.
"""

import asyncio
import os
import urllib.error
import urllib.request
import uuid

import pytest
from frikkinwave_service.errors import Unavailable
from frikkinwave_service.storage import R2, Missing, R2Settings, Storage

from tests.conftest import ROOT
from tests.media.memory import MemoryStorage

pytestmark = pytest.mark.anyio


def setting(name: str) -> str:
    if value := os.environ.get(name):
        return value
    env = ROOT / ".env"
    lines = env.read_text().splitlines() if env.exists() else []
    return dict(line.split("=", 1) for line in lines if "=" in line).get(name, "")


def settings() -> R2Settings:
    found = R2Settings(
        endpoint=setting("R2_ENDPOINT"),
        key_id=setting("R2_TEST_ACCESS_KEY_ID"),
        secret=setting("R2_TEST_SECRET_ACCESS_KEY"),
        private_bucket="frikkinwave-test-private",
        public_bucket="frikkinwave-test-public",
    )
    if not (found.endpoint and found.key_id and found.secret):
        message = "R2_ENDPOINT and R2_TEST_* are not set, so real storage was not tested"
        if os.environ.get("CI"):
            pytest.fail(message)
        pytest.skip(message)
    return found


@pytest.fixture
def r2() -> R2:
    return R2(settings())


def put(url: str, body: bytes, headers: dict[str, str]) -> int:
    request = urllib.request.Request(url, body, headers, method="PUT")  # noqa: S310
    try:
        with urllib.request.urlopen(request, timeout=30) as answer:  # noqa: S310
            return int(answer.status)
    except urllib.error.HTTPError as error:
        return error.code


async def upload(storage: Storage, key: str, body: bytes) -> None:
    link = storage.upload_link(key, "image/jpeg", len(body))
    if isinstance(storage, MemoryStorage):
        storage.private[key] = body
    else:
        assert await asyncio.to_thread(put, link.url, body, link.headers) == 200


@pytest.mark.parametrize("kind", ["memory", "r2"])
async def test_both_behave_the_same(kind: str) -> None:
    storage: Storage = MemoryStorage() if kind == "memory" else R2(settings())
    name = f"test/{uuid.uuid4()}"
    await upload(storage, f"{name}/raw", b"0123456789")
    assert await storage.read(f"{name}/raw", 10) == b"0123456789"
    assert await storage.read(f"{name}/raw", 5) == b"012345"  # one more: too large
    with pytest.raises(Missing):
        await storage.read(f"{name}/none", 10)
    with pytest.raises(Missing):
        await storage.keep(f"{name}/none", f"{name}/copy")
    await storage.keep(f"{name}/raw", f"{name}/copy")
    await storage.publish(f"{name}/a/320.webp", b"x", "image/webp")
    await storage.publish(f"{name}/a/640.webp", b"x", "image/webp")
    for _ in range(2):  # repeating is harmless
        await storage.delete(images=[f"{name}/a"], private=[f"{name}/raw", f"{name}/gone"])
    with pytest.raises(Missing):
        await storage.read(f"{name}/raw", 10)
    assert await storage.read(f"{name}/copy", 100) == b"0123456789"
    await storage.delete(private=[f"{name}/copy"])


async def test_a_link_takes_only_the_promised_file(r2: R2) -> None:
    key = f"test/{uuid.uuid4()}"
    link = r2.upload_link(key, "image/jpeg", 5)
    for body, headers in (
        (b"far too long", link.headers),
        (b"12345", {"Content-Type": "text/html"}),
    ):
        assert await asyncio.to_thread(put, link.url, body, headers) in {400, 403, 411, 413}
    other = link.url.replace(key, f"{key}-other")
    assert await asyncio.to_thread(put, other, b"12345", link.headers) == 403
    assert await asyncio.to_thread(put, link.url, b"12345", link.headers) == 200
    await r2.delete(private=[key])


def fetch(url: str) -> tuple[int, str, bytes]:
    # Cloudflare refuses Python's own name.
    request = urllib.request.Request(url, headers={"User-Agent": "storage-test"})  # noqa: S310
    try:
        with urllib.request.urlopen(request, timeout=30) as answer:  # noqa: S310
            return answer.status, str(answer.headers["Content-Type"]), answer.read()
    except urllib.error.HTTPError as error:
        return error.code, "", b""


async def test_public_files_open_and_private_ones_do_not(r2: R2) -> None:
    address, name = setting("R2_TEST_PUBLIC_URL").rstrip("/"), f"test/{uuid.uuid4()}"
    await r2.publish(f"{name}/320.webp", b"picture", "image/webp")
    await upload(r2, f"{name}/raw", b"private")
    shown = await asyncio.to_thread(fetch, f"{address}/{name}/320.webp")
    assert shown == (200, "image/webp", b"picture")
    unsigned = f"{settings().endpoint}/frikkinwave-test-private/{name}/raw"
    for url in (f"{address}/{name}/raw", unsigned):
        status, _, body = await asyncio.to_thread(fetch, url)
        assert status in {400, 401, 403, 404}
        assert body == b""
    await r2.delete(images=[name], private=[f"{name}/raw"])


async def test_a_download_link_saves_one_private_file(r2: R2) -> None:
    key = f"test/{uuid.uuid4()}"
    await upload(r2, key, b"%PDF-1.7")
    link = r2.download_link(key, 'My "songs" \r\n गीत.pdf')

    def fetch_headers() -> tuple[bytes, dict[str, str]]:
        with urllib.request.urlopen(link.url, timeout=30) as answer:  # noqa: S310
            return answer.read(), dict(answer.headers)

    body, headers = await asyncio.to_thread(fetch_headers)
    assert body == b"%PDF-1.7"
    assert headers["Content-Type"] == "application/pdf"
    assert headers["Content-Disposition"].startswith('attachment; filename="My _songs_')
    assert "filename*=UTF-8''My%20%22songs%22" in headers["Content-Disposition"]
    status, _, _ = await asyncio.to_thread(fetch, link.url.replace(key, f"{key}-other"))
    assert status in {403, 404}
    await r2.delete(private=[key])


@pytest.mark.parametrize("down", ["unreachable", "wrong key"])
async def test_an_outage_means_wait(down: str) -> None:
    if down == "unreachable":
        broken = R2Settings("http://127.0.0.1:1", "id", "secret", "private", "public")
    else:
        real = settings()
        broken = R2Settings(
            real.endpoint, real.key_id, "0" * 64, real.private_bucket, real.public_bucket
        )
    with pytest.raises(Unavailable):
        await R2(broken).read("x", 1)
