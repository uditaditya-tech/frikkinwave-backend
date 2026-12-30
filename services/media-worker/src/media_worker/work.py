"""The two jobs. Both can be repeated safely, because a crash repeats them."""

import asyncio
import uuid
from collections.abc import Awaitable, Callable

from frikkinwave.common.v1.types_pb2 import MediaPurpose
from frikkinwave.events.v1.media_pb2 import (
    MediaApproved,
    MediaEvent,
    MediaRejected,
    MediaRejectedReason,
)
from frikkinwave.jobs.v1.media_deletions_pb2 import MediaDeletionJob
from frikkinwave.jobs.v1.media_uploads_pb2 import MediaUploadJob
from frikkinwave_service.logs import Log
from frikkinwave_service.storage import Missing, Storage

from media_worker import files
from media_worker.content import ContentCheck

log = Log(__name__)
NAMESPACE = uuid.UUID("0c3f4f5e-6d0b-4c1c-8f43-6b8c5f4d2a90")
FOLDERS = {
    MediaPurpose.MEDIA_PURPOSE_AVATAR: "avatars",
    MediaPurpose.MEDIA_PURPOSE_POST_IMAGE: "posts",
    MediaPurpose.MEDIA_PURPOSE_APPLICATION_PDF: "pdfs",
}


class Worker:
    def __init__(
        self,
        storage: Storage,
        check: ContentCheck,
        tell: Callable[[str, MediaEvent], Awaitable[None]],
    ) -> None:
        self._storage = storage
        self._check = check
        self._tell = tell
        # Opening a large photo needs much memory, so only one at a time.
        self._one = asyncio.Semaphore(1)

    async def upload(self, job: MediaUploadJob) -> None:
        event = await self._judge(job)
        event.metadata.traceparent = job.metadata.traceparent
        await self._tell(job.file_id, event)
        # Last. After a crash before this line, the job finds the file again. After a
        # crash behind it, the job says "missing" with the same event ID as the real
        # answer, and readers ignore the second one.
        await self._storage.delete(private=[job.source_key])

    async def _judge(self, job: MediaUploadJob) -> MediaEvent:
        try:
            if job.purpose == MediaPurpose.MEDIA_PURPOSE_APPLICATION_PDF:
                data = await self._storage.read(job.source_key, files.MOST_PDF_BYTES)
                return await self._pdf(job, data)
            data = await self._storage.read(job.source_key, files.MOST_BYTES)
            return await self._image(job, data)
        except (Missing, files.Invalid) as error:
            log.info("A file was refused", file_id=job.file_id, reason=type(error).__name__)
            return _rejected(job, MediaRejectedReason.MEDIA_REJECTED_REASON_INVALID_FILE)

    async def _pdf(self, job: MediaUploadJob, data: bytes) -> MediaEvent:
        files.check_pdf(data)
        key = f"pdfs/{job.file_id}.pdf"
        await self._storage.keep(job.source_key, key)
        return _event(job, approved=MediaApproved(key=key))

    async def _image(self, job: MediaUploadJob, data: bytes) -> MediaEvent:
        avatar = job.purpose == MediaPurpose.MEDIA_PURPOSE_AVATAR
        async with self._one:
            checked = await asyncio.to_thread(
                files.check_image, data, job.declared_content_type, avatar=avatar
            )
        if not await self._check.allows(checked.preview):
            log.info("A file was refused", file_id=job.file_id, reason="content")
            return _rejected(job, MediaRejectedReason.MEDIA_REJECTED_REASON_MODERATION)
        key = f"{FOLDERS[job.purpose]}/{job.file_id}"
        for size in checked.sizes:
            await self._storage.publish(f"{key}/{size.width}.webp", size.webp, "image/webp")
        largest = checked.sizes[-1]
        approved = MediaApproved(
            key=key,
            widths=[size.width for size in checked.sizes],
            width=largest.width,
            height=largest.height,
        )
        return _event(job, approved=approved)

    async def deletion(self, job: MediaDeletionJob) -> None:
        await self._storage.delete(images=job.image_keys, private=job.pdf_keys)


def _rejected(job: MediaUploadJob, reason: "MediaRejectedReason.ValueType") -> MediaEvent:
    return _event(job, rejected=MediaRejected(reason=reason))


def _event(
    job: MediaUploadJob,
    *,
    approved: MediaApproved | None = None,
    rejected: MediaRejected | None = None,
) -> MediaEvent:
    event = MediaEvent(media_approved=approved, media_rejected=rejected)
    result = event.media_approved if approved else event.media_rejected
    result.file_id = job.file_id
    result.purpose = job.purpose
    result.owner_id = job.owner_id
    # The same for every repeat of this job.
    event.metadata.event_id = str(uuid.uuid5(NAMESPACE, job.file_id))
    event.metadata.occurred_at.GetCurrentTime()
    event.metadata.producer = "media-worker"
    event.metadata.aggregate_id = job.file_id
    return event
