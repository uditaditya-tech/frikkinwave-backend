"""Files in Cloudflare R2, which speaks Amazon's S3 language (decision 0007).

Browsers upload straight into the private bucket, under uploads/. A rule in R2
deletes anything there after a day. Only media-worker writes to the public bucket.
"""

import asyncio
import os
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol
from urllib.parse import quote

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from frikkinwave_service.errors import Unavailable
from frikkinwave_service.logs import Log

log = Log(__name__)
LINK_LIFE = timedelta(minutes=10)
DOWNLOAD_LIFE = timedelta(minutes=5)


class Missing(Exception):
    """There is no such file."""


@dataclass(frozen=True, slots=True)
class Upload:
    url: str
    # What the browser must send, exactly. It adds the length by itself.
    headers: dict[str, str]
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class Download:
    """Whoever has the address can open the file, so it is never logged."""

    url: str
    expires_at: datetime


class Storage(Protocol):
    def upload_link(self, key: str, content_type: str, size: int) -> Upload: ...
    def download_link(self, key: str, file_name: str) -> Download: ...
    async def read(self, key: str, at_most: int) -> bytes: ...
    async def publish(self, key: str, body: bytes, content_type: str) -> None: ...
    async def keep(self, source: str, key: str) -> None: ...
    async def delete(self, *, images: Iterable[str] = (), private: Iterable[str] = ()) -> None: ...


@dataclass(frozen=True, slots=True)
class R2Settings:
    endpoint: str
    key_id: str
    secret: str
    private_bucket: str
    public_bucket: str

    @staticmethod
    def from_environment() -> "R2Settings | None":
        """None when storage is not set up. Everything but uploads still works."""
        env = os.environ
        if not (env.get("R2_ENDPOINT") and env.get("R2_SECRET_ACCESS_KEY")):
            return None
        return R2Settings(
            endpoint=env["R2_ENDPOINT"],
            key_id=env["R2_ACCESS_KEY_ID"],
            secret=env["R2_SECRET_ACCESS_KEY"],
            private_bucket=env["R2_PRIVATE_BUCKET"],
            public_bucket=env["R2_PUBLIC_BUCKET"],
        )


def public_url(key: str, width: int) -> str:
    return f"{os.environ.get('MEDIA_URL', '')}/{key}/{width}.webp"


class R2:
    def __init__(self, settings: R2Settings) -> None:
        self._settings = settings
        self._client: Any = boto3.client(
            "s3",
            endpoint_url=settings.endpoint,
            aws_access_key_id=settings.key_id,
            aws_secret_access_key=settings.secret,
            region_name="auto",
            config=Config(
                signature_version="s3v4",
                connect_timeout=5,
                read_timeout=20,
                retries={"total_max_attempts": 2, "mode": "standard"},
                # Otherwise the browser would have to send a checksum as well.
                request_checksum_calculation="when_required",
                response_checksum_validation="when_required",
            ),
        )

    def upload_link(self, key: str, content_type: str, size: int) -> Upload:
        """Good for one file of exactly this type and size. Asks nothing of R2."""
        url = self._client.generate_presigned_url(
            "put_object",
            Params={
                "Bucket": self._settings.private_bucket,
                "Key": key,
                "ContentType": content_type,
                "ContentLength": size,
            },
            ExpiresIn=int(LINK_LIFE.total_seconds()),
        )
        return Upload(url, {"Content-Type": content_type}, datetime.now(UTC) + LINK_LIFE)

    def download_link(self, key: str, file_name: str) -> Download:
        """For a private PDF. The browser saves it and never opens it on our site."""
        plain = "".join(
            c if c.isascii() and (c.isalnum() or c in " .-_") else "_" for c in file_name
        )
        saved_as = f"attachment; filename=\"{plain}\"; filename*=UTF-8''{quote(file_name, safe='')}"
        url = self._client.generate_presigned_url(
            "get_object",
            Params={
                "Bucket": self._settings.private_bucket,
                "Key": key,
                "ResponseContentDisposition": saved_as,
                "ResponseContentType": "application/pdf",
            },
            ExpiresIn=int(DOWNLOAD_LIFE.total_seconds()),
        )
        return Download(url, datetime.now(UTC) + DOWNLOAD_LIFE)

    async def read(self, key: str, at_most: int) -> bytes:
        """At most one byte more than asked for, which shows that it is too large."""

        def work() -> bytes:
            found = self._client.get_object(Bucket=self._settings.private_bucket, Key=key)
            with found["Body"] as body:
                return bytes(body.read(at_most + 1))

        return await self._ask(work)

    async def publish(self, key: str, body: bytes, content_type: str) -> None:
        await self._ask(
            lambda: self._client.put_object(
                Bucket=self._settings.public_bucket,
                Key=key,
                Body=body,
                ContentType=content_type,
                # A deleted image may stay in a browser for this long.
                CacheControl="public, max-age=86400",
            )
        )

    async def keep(self, source: str, key: str) -> None:
        """Copies an upload to a place in the private bucket that no rule empties."""
        bucket = self._settings.private_bucket
        await self._ask(
            lambda: self._client.copy_object(
                Bucket=bucket, Key=key, CopySource={"Bucket": bucket, "Key": source}
            )
        )

    async def delete(self, *, images: Iterable[str] = (), private: Iterable[str] = ()) -> None:
        """images are the keys of public images, and every size is deleted. private are
        whole keys. Files that are already gone are fine.
        """
        public = [key for image in images for key in await self._sizes(image)]
        for bucket, keys in (
            (self._settings.public_bucket, public),
            (self._settings.private_bucket, list(private)),
        ):
            for start in range(0, len(keys), 1000):
                await self._ask(self._deletion(bucket, keys[start : start + 1000]))

    async def _sizes(self, image: str) -> list[str]:
        bucket, prefix = self._settings.public_bucket, f"{image}/"
        found = await self._ask(
            lambda: self._client.list_objects_v2(Bucket=bucket, Prefix=prefix, MaxKeys=100)
        )
        return [item["Key"] for item in found.get("Contents", [])]

    def _deletion(self, bucket: str, keys: list[str]) -> Callable[[], None]:
        def work() -> None:
            wanted = {"Objects": [{"Key": key} for key in keys], "Quiet": True}
            answer = self._client.delete_objects(Bucket=bucket, Delete=wanted)
            if errors := answer.get("Errors"):
                log.warning("Some files were not deleted", reason=str(errors[0].get("Code")))
                raise Unavailable

        return work

    async def _ask[T](self, work: Callable[[], T]) -> T:
        try:
            return await asyncio.to_thread(work)
        except ClientError as error:
            status = error.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0)
            code = str(error.response.get("Error", {}).get("Code"))
            if code in {"NoSuchKey", "NotFound", "404"}:
                raise Missing from None
            if status in {401, 403}:
                # A wrong key. Waiting for it to be corrected is better than telling
                # everyone that their photo is broken.
                log.error("R2 refused our key", reason=code)
                raise Unavailable from None
            if status == 429 or status >= 500:
                raise Unavailable from None
            raise
        except BotoCoreError as error:  # no connection, or no answer in time
            raise Unavailable from error
