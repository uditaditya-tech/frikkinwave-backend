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
