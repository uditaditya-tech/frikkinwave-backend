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

## 2026-12-30: 5,000 open connections
`make load-open`: 5,000 people, one `live` and one `chat` container.

| | `live` | `chat` |
| --- | ---: | ---: |
| Opening all 5,000 at once | 2.7 s | 3.0 s |
| Memory, before and after | 80, 322 MB | 83, 363 MB |
| CPU while nothing happens | 1% of a core | 2% of a core |

- **5,000 connections fit in one container,** the number the scaling rule assumes. Each needs about 50 KB. That is more than the usual 256 MB, so both containers now have 512 MB.
- **After a restart, everybody could be back within seconds.** The random delay of up to 30 seconds makes it gentler still.
- **A concert is cancelled, and all 5,000 followers are online:** the last browser heard of it after 0.7 seconds, with one `notify-worker`. Half of them heard after 0.6.

Messages, with 5,000 sockets open and 1,000 people writing. The times run from sending until the ack. The other side has the message at practically the same moment.

| Wanted per second | Done | Errors | p50 | p95 | p99 |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 100 | 100 | 0 | 4 ms | 8 ms | 11 ms |
| 200 | 200 | 0 | 4 ms | 9 ms | 17 ms |
| 300 | 300 | 0 | 5 ms | 11 ms | 22 ms |
| 400 | 400 | 2 | 7 ms | 201 ms | 313 ms |
| 500 | 500 | 0 | 10 ms | 38 ms | 46 ms |
| 600 | 600 | 1 | 1,348 ms | 1,870 ms | 1,924 ms |
| 700 | 620 | 1 | 1,905 ms | 2,753 ms | 2,841 ms |

- **One `chat` container handles about 500 messages per second.** Then its single CPU core is full. Profile and Postgres still had room.
- **The slow moment at 400** happened once, and 500 was fast again. Each run lasts only 8 seconds, so one hiccup shows. Its cause is unknown.
- The few errors were `try_again`. The browser sends such a message again, and it is never saved twice.

The same warning as above applies: this was one Mac, with everything on it.

## 2026-12-30: Searching
`make load-search`: one `search-api`, 50,000 things in the index, 500 people. Half of the searches are new, so a model is asked. The pretended model answers after 600 ms, about as long as a real one may take. The others were searched before.

| Wanted per second | Done | Errors | Known searches: p50, p95, p99 | New searches: p50, p95, p99 |
| ---: | ---: | ---: | ---: | ---: |
| 100 | 100 | 0 | 11, 27, 53 ms | 613, 626, 644 ms |
| 150 | 150 | 0 | 12, 30, 63 ms | 615, 633, 678 ms |
| 200 | 192 | 0 | 195, 1,248, 1,447 ms | 930, 1,866, 2,063 ms |
| 300 | 203 | 4.9% | 6,145, 9,023, 9,408 ms | 6,980, 9,723, 10,028 ms |

- **One `search-api` answers about 150 searches per second.** Then its CPU core is full. Qdrant used 63% of a core, Profile 32%.
- **The model is almost all of the waiting.** Everything else takes about 12 ms.
- **Qdrant needs more than 512 MB** to build an index over 50,000 things. Locally it now has 1 GB. Afterwards it uses about 300 MB.

The same warning as above applies: this was one Mac, with everything on it.

## 2026-12-31: how good Search is
`make quality-search MODEL=openai`: 50 searches over 71 made-up profiles, posts, concerts and news. Udit checked which results are good. It cost $0.0152.

Each cell: how many of the good results are among the first 10, and how early the first one comes (1 = always first).

| Searches | | Words | Meaning | Both | Both, with strict filters |
| --- | ---: | ---: | ---: | ---: | ---: |
| All | 50 | 66%, 0.59 | 99%, 0.96 | 95%, 0.76 | **82%, 0.78** |
| An instrument, genre or city | 12 | 100%, 0.78 | 100%, 1.00 | 100%, 0.96 | 96%, 1.00 |
| Exact names | 8 | 100%, 1.00 | 100%, 1.00 | 100%, 1.00 | 100%, 1.00 |
| Said in other words | 18 | 31%, 0.28 | 98%, 0.92 | 85%, 0.52 | 63%, 0.50 |
| In another language | 8 | 62%, 0.62 | 100%, 0.94 | 100%, 0.70 | 75%, 0.75 |
| One kind of thing | 4 | 62%, 0.46 | 100%, 1.00 | 100%, 0.88 | 100%, 1.00 |

- **Strict filters were what we had built, and they were not the best.** The model often guesses a filter that is too narrow, and what does not fit it disappears. "Brass band for a wedding" asks for a trumpet, but bands list no instruments. Three of the 50 searches found nothing at all.
- **Words count too much.** One common word in the wrong text is worth as much as the best match by meaning.
- **A trial with the same answers:** only the place is required, the other filters lift a result by a quarter, and words count a quarter. That gives 98%, 0.85, and no search is empty. The next section shows what was built.
- **`LEAST_ALIKE` stays 0.25.** With strict filters no other value from 0.15 to 0.45 was better.

**Do not trust the 99% for meaning alone.** With 71 things, 10 results are a seventh of everything. Among a million, many more would be nearly alike. The trial was also chosen on the same 50 searches it was measured with.

### With filters that only lift
What was built (decision 0033), measured with the same saved answers, so for free:

| Searches | | Strict filters | Filters that lift |
| --- | ---: | ---: | ---: |
| All | 50 | 82%, 0.78 | **97%, 0.79** |
| An instrument, genre or city | 12 | 96%, 1.00 | 100%, 1.00 |
| Exact names | 8 | 100%, 1.00 | 100%, 1.00 |
| Said in other words | 18 | 63%, 0.50 | 93%, 0.52 |
| In another language | 8 | 75%, 0.75 | 100%, 0.79 |
| One kind of thing | 4 | 100%, 1.00 | 100%, 1.00 |

- **No search is empty any more.** Before, three were.
- **The best `LEAST_ALIKE` is still 0.25.** At 0.3 it finds 96%, a little earlier (0.83).
- **It costs hardly any speed,** although Qdrant answers up to four questions instead of two. `make load-search`, now with a filter in half of the searches:

| Wanted per second | Done | Errors | Known searches: p50, p95, p99 | New searches: p50, p95, p99 |
| ---: | ---: | ---: | ---: | ---: |
| 100 | 100 | 0 | 13, 622, 657 ms | 614, 627, 662 ms |
| 125 | 125 | 0 | 12, 18, 28 ms | 615, 620, 636 ms |
| 150 | 150 | 0 | 13, 25, 73 ms | 616, 628, 669 ms |
| 200 | 177 | 0 | 1,466, 2,502, 2,630 ms | 2,108, 3,111, 3,257 ms |

One `search-api` still answers about 150 a second. In the first row, some "known" searches were made for the first time, so they waited for the model.

## 2026-12-31: how good News is
`make quality-news MODEL=openai`: 193 real articles from five days, labelled by Claude and checked by Udit. 71 are about music. It cost $0.0582.

| | Right when the model said so | Found |
| --- | ---: | ---: |
| Is it music news? | 82% (70 of 85) | 99% (70 of 71) |
| Artists | 85% (75 of 88) | 97% (75 of 77) |
| Category | 69% (48 of 70) | |
| Country | 74% (52 of 70) | |

- **Almost no music news is lost.** The 15 wrong ones are mostly about musicians, but not about music: a family story, politics, health.
- **Country:** 13 of the 18 differences are American topics whose text names no country. The model says US, the label says none.

Are two articles about the same story? Among the 71 are 20 such pairs.

| `ALIKE` | Wrongly together | Missed |
| ---: | ---: | ---: |
| 0.70 | 10 | 1 |
| 0.75 | 5 | 1 |
| **0.76** | **1** | **1** |
| 0.78 | 0 | 5 |
| 0.80 | 0 | 8 |

- **`ALIKE` is now 0.76.** It was 0.7, a guess.
- Half of the 20 pairs are one festival, so this rests on few stories. Measure again when there are more.
