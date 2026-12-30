# 0022. R2, Google Vision, and deleting files

Date: 2026-12-30. Status: accepted. Adds to decision 0007.

**Storage** is Cloudflare R2, also for development. A copy running locally would behave slightly differently, and we would find out late. Tests of our own rules use storage in memory. One set of tests runs on both and keeps them alike.

**Upload links** work for ten minutes, for one file of exactly the promised type and size.

**Images are drawn again from their pixels.** Nothing hidden in the original can come along, such as where a photo was taken. The original is deleted straight after the check.

**Google Vision** decides whether an image is fit to be shown. It sees a small copy, without a name or an ID.

- Refused: "adult" from *likely*, "violence" from *very likely*. "Racy" is allowed, because it includes ordinary stage clothes. Both limits are settings.
- No clear answer, a wrong key or an empty account: the image waits. It never becomes public unchecked.
- It has no category for hate symbols, weapons or self-harm. Reporting covers those.

**Avatars** always have the widths 64, 256 and 512, because Feed, Chat and others know only their key. Post images are never enlarged.

**Deleting:** the owning service sends a job on `media.deletions` once nothing shows a file any more. It has its own consumer group, so files are still deleted while Vision is down.

**No database in `media-worker`:** a crash repeats the job. The answer keeps the same event ID, so readers use only the first one.

**Costs:**
- Storage tests need internet, and GitHub needs a key. That key reaches only the test buckets.
- If the check is down for more than a day, R2's cleanup rule deletes the waiting originals, and people are asked to upload again.
- A deleted image can stay in a browser for up to a day.

**Rejected:** OpenAI's check (free, but photos would go to another company), and a local storage server.
