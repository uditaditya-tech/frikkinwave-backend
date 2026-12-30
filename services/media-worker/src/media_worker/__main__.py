"""python -m media_worker"""

import asyncio
import os
import sys

from frikkinwave.events.v1.media_pb2 import MediaEvent
from frikkinwave.jobs.v1.media_deletions_pb2 import MediaDeletionJob
from frikkinwave.jobs.v1.media_uploads_pb2 import MediaUploadJob
from frikkinwave_service import runtime
from frikkinwave_service.consumer import JobConsumer
from frikkinwave_service.kafka import Publisher, Record
from frikkinwave_service.logs import Log
from frikkinwave_service.program import admin_port, program
from frikkinwave_service.storage import R2, R2Settings

from media_worker.content import ContentCheck, GoogleVision, StandIn
from media_worker.work import Worker

log = Log("media_worker")


def content_check() -> ContentCheck:
    """No default: forgetting the setting must not switch the check off."""
    match os.environ["CONTENT_CHECK"]:
        case "google":
            return GoogleVision(
                os.environ["GOOGLE_VISION_KEY"],
                adult=os.environ.get("REFUSE_ADULT_FROM", "LIKELY"),
                violence=os.environ.get("REFUSE_VIOLENCE_FROM", "VERY_LIKELY"),
            )
        case "stand-in":
            log.warning("Every image is allowed, because no real content check is set up")
            return StandIn()
        case other:
            raise ValueError(f"CONTENT_CHECK is {other!r}, not google or stand-in")


async def main() -> bool:
    async with program("media-worker"):
        r2 = R2Settings.from_environment()
        if r2 is None:
            # Jobs stay in Kafka. Starting it again with R2 picks them up.
            log.warning("Uploads are off, because R2 is not set up")
            return await runtime.run(admin_port=admin_port(), drain_delay=0)
        bootstrap = os.environ["KAFKA_BOOTSTRAP"]
        publisher = Publisher(bootstrap)

        async def tell(key: str, event: MediaEvent) -> None:
            record = Record("media.events", key.encode(), event.SerializeToString())
            await publisher.publish([record])

        worker = Worker(R2(r2), content_check(), tell)
        return await runtime.run(
            # Two groups, so that deleting goes on while the content check is down.
            JobConsumer(
                "media-worker",
                {"media.uploads": MediaUploadJob},
                worker.upload,
                bootstrap=bootstrap,
            ),
            JobConsumer(
                "media-deleter",
                {"media.deletions": MediaDeletionJob},
                worker.deletion,
                bootstrap=bootstrap,
            ),
            admin_port=admin_port(),
            drain_delay=0,
        )


if __name__ == "__main__":
    sys.exit(0 if asyncio.run(main()) else 1)
