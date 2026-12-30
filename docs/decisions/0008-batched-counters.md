# 0008. Like and follower counts are updated in batches

Date: 2026-12-30. Status: accepted.

**Decision:** liking saves a row in `likes` and an event. `counter-worker` reads events in batches and updates each count once per batch. Follower counts work the same way.

**Why:** if 10,000 people like one post and each request updates the same count row, they queue behind one lock. Rows in `likes` do not conflict with each other.

**Hot partition:** the Kafka key is the post ID plus a random number, so one viral post is spread over all partitions. This loses ordering, which is fine because adding up changes gives the same total in any order.

**Repeats:** event IDs are saved in the same transaction as the counts, so a repeated event is not counted twice.

**Cost:** counts are a few seconds behind. The person who liked sees their own like at once, because that comes from the `likes` row.

**Comments** are counted directly, stopping at 1000 and shown as "1000+". They are far rarer than likes, so a third counter is not worth it.

**Rejected:** counting `likes` rows on every read (slow for a viral post), and counters in Redis (a full cache may drop keys).
