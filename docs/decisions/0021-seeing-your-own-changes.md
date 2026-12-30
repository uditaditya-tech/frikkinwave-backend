# 0021. Seeing your own changes, and bans that arrive late

Date: 2026-12-30. Status: accepted.

**Problem 1:** database copies lag a little. After saving a profile, a read from a copy could show the old one.

**Decision:** every successful write also sets a `recent_write` cookie for 5 seconds. While a browser has it, reads go to the primary database. The shared library does this for every service.

- It covers all of a person's services and tabs, and no server has to remember anything.
- A copy more than 5 seconds behind would still show old data. Step 14 measures the lag.
- Requests to join, and block lists, are always read from the primary. A copy might not know yet that an admin was removed.

**Rejected:** remembering recent writers in Redis (one more thing that can fail), and waiting until the copy has caught up (every read would need the position of the last write).

**Problem 2:** Profile hears about a ban through Kafka, a moment later. Meanwhile, and for up to 15 minutes, the person's access token still works.

**Decision:** Profile keeps a small `unavailable_users` table of banned users and users being deleted. They cannot create a profile. Creating a profile and handling a ban take the same lock on that user, so neither can miss the other.

**Order of locks:** the user, then bands, then profiles, then everything else. A ban must know the bands before it can lock them. If the person joined one more band in between, the ban starts again.
