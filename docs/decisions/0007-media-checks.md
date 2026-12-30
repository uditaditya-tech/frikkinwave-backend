# 0007. Files are checked before anyone sees them

Date: 2026-12-30. Status: accepted.

**Decision:**
1. The service that owns the file gives the browser a short-lived URL, and the browser uploads straight to a private bucket.
2. The browser says it is done, and the service sends a job on `media.uploads`.
3. `media-worker` checks the real file type and size. For images it also removes location data, runs moderation and creates smaller sizes. It copies approved images to the public bucket.
4. It reports on `media.events`, and the owning service then shows the file.

**Why:** large files never pass through our services, and nothing unchecked is ever public.

**A post with several images** is published only when all of them are approved. Results can arrive at the same moment in different consumers, so each one locks the post row first.

**No outbox here:** `media-worker` has no database, so there is no change to keep in step with the event. It writes files, publishes, then commits its Kafka offset. A crash repeats the job, which overwrites the same files and sends an event with the same ID.

**Cost:** a post appears a few seconds after it is sent, and the author sees it as "processing" meanwhile.

**Rejected:** showing images first and checking later, because a harmful image would be public for a while.
