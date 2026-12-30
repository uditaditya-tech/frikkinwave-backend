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
