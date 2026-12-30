# Measurements

Numbers from real runs. Each one says how to repeat it.

## 2026-12-30: one Profile container
`make load RATES=600,800,1000,1200,1400`, 20 seconds each. 500 people and 50 bands. 95% reads, 5% edits.

| Wanted per second | Done | Errors | p50 | p95 | p99 |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 400 | 400 | 0% | 2 ms | 3 ms | 4 ms |
| 600 | 600 | 0% | 2 ms | 5 ms | 15 ms |
| 800 | 800 | 0% | 2 ms | 10 ms | 40 ms |
| 1,000 | 1,000 | 0% | 45 ms | 194 ms | 231 ms |
| 1,200 | 966 | 36% | 1,931 ms | 2,648 ms | 2,765 ms |
| 1,400 | 984 | 63% | 2,472 ms | 3,320 ms | 3,390 ms |

- **The limit is about 1,000 requests per second,** and 800 is comfortable.
- **What runs out first:** the container's one CPU core. Python uses only one per process. Postgres used about a third of a core, so more Profile pods should help before a bigger database does.
- **When overloaded,** it answers 503 after waiting 2 seconds for a database connection. It recovers by itself.
- **Memory** rose from 88 to 216 MB of its 256 MB limit during the overload, and stayed there afterwards. The limit in Kubernetes needs more room.

**What this does not show:** k6, the service and the database shared one Mac (M4 Pro, 12 cores), with almost no network delay and little data. Use it to compare changes, not to predict the cloud.

## 2026-12-30: many people like one post
`make load-likes RATE=500 SECONDS=60`, with 500 people and one post. Each request likes the post or takes the like back. `counter-worker` was stopped first, so 30,000 changes piled up. Then we timed how fast it counted them.

| Counting | 1 worker | 3 workers |
| --- | ---: | ---: |
| One at a time | 1,391 per second | 1,369 per second |
| In batches of up to 500 | more than 25,000 per second | more than 25,000 per second |

- **Without batches, more workers do not help.** All of them wait for the same row, the count of that one post. This is the queue that decision 0008 avoids.
- **The totals were right every time.** The time in batches was one second or less, too short to measure exactly.

How many likes one Social container accepts, with one Profile container answering its questions:

| Wanted per second | Done | Errors | p50 | p95 | p99 |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 500 | 500 | 0% | 3 ms | 7 ms | 20 ms |
| 700 | 700 | 0% | 4 ms | 50 ms | 80 ms |
| 900 | 896 | 0% | 170 ms | 1,015 ms | 1,334 ms |
| 1,100 | 876 | 11% | 1,914 ms | 3,813 ms | 4,117 ms |

- **The limit is about 900 likes per second,** and 700 is comfortable. So `counter-worker` is never what holds likes back, as long as it uses batches.
- When overloaded, Social answers 503. Its memory reached 198 of 256 MB, so it needs more room in Kubernetes.

The same warning as above applies: this was one Mac, with everything on it.

## 2026-12-30: the follower limit
`make load-feed`: one band with 100,200 followers, 100 bands with 300 to 400 each, and 200 readers who follow the popular band and 30 others. The popular band posts, and right behind it 50 others do. One `feed-fanout` and one `feed-api`.

| Follower limit | Popular post reached everyone | The 50 posts behind it | Copies stored |
| --- | ---: | ---: | ---: |
| 0 (never copy) | 0.5 s | 0.5 s | 0 |
| 10,000 | 0.9 s | 2.3 s | 161,969 |
| unlimited (always copy) | 14.1 s | 2.5 s | 662,969 |

- **A popular post delays nobody else,** even while it is copied to 100,000 people. The two queues do their job.
- **Always copying gets slow with size.** At this speed, a million followers would take over two minutes. That is a calculation, not a measurement. Step 15 measures it.

Opening feeds, 200 per second: p95 was 31, 26 and 26 ms, so no real difference. Then the harder case, with readers who follow 100 bands (`FOLLOWING=100 OPENED=100,150,200`):

| Opened per second | p95, limit 0 | p95, limit 10,000 |
| ---: | ---: | ---: |
| 100 | 22 ms | 23 ms |
| 150 | 39 ms | 69 ms |
| 200 | 2,295 ms (179 done) | 2,383 ms (179 done) |

- **Copying did not make opening faster here.** Looking up 100 followed bands is cheap when the whole database fits in memory. Copying should pay off when people follow thousands, or when the data no longer fits in memory. Until step 15 shows that, 10,000 is a guess.
- **One `feed-api` opens about 150 feeds per second,** and its single CPU core runs out first. It keeps no state, so more pods should help.
- **Found on the way:** checking which copies are still followed took 2.0 ms per feed, because Postgres rebuilt the list of follows for each copy. It now takes 0.4 ms.

The same warning as above applies: this was one Mac, with everything on it.
