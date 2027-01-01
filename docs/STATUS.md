# Status

**Current step:** 10, the frontend, is done. The website is live at https://www.frikkinwave.com, without its API until step 14. Step 11, data and traffic tools, is skipped for now. Step 12, infrastructure code, is merged. Step 13, the parts at Google that always stay, is done.

**Next action:** Opening sign-in to everybody: Udit publishes the app at Google, which needs the website's privacy page (#5 there) and a working `privacy@frikkinwave.com`. Then step 14, part 4: both regions, about $5 of credit, with its own yes.

**To measure in step 14:** a new pod counts as ready before its first database connection, so on a busy machine its first requests can fail. Seen once on GitHub's small machine.

## Done
- 2026-12-30: **step 1, Contracts.** All ten services plus reporting, and decisions 0001 to 0018. Model and message providers are chosen at steps 5, 8 and 9.
- 2026-12-30: **step 2, Repository and CI.** The repository is public, and failing checks block a merge.
- 2026-12-30: **step 3, Shared libraries.** Tested against crashes and outages on real Postgres and Kafka.
- 2026-12-30: **step 5, Social and media.** Pull requests #6, #7 and #8. Uploads run on real R2, and images are checked by Google Vision.
- 2026-12-30: **step 6, Concert and Opportunity.** Pull requests #9 and #10.
- 2026-12-30: **step 7, Feed.** Pull requests #11 and #12.
- 2026-12-30: **step 8, Notification and Chat.** Pull requests #13 and #14. Alerts are shown only in the app.
- 2026-12-31: **step 9, Search and News.** Pull requests #16, #17 and #18, and one for looser filters. Both measured once with the real model.
- 2026-12-31: **step 10, Frontend.** Pull requests #21 here, and #1, #2 and #3 in `frikkinwave-frontend`. Live on Vercel.
- 2027-01-01: **step 12, Infrastructure code.** Pull requests #26 to #29. Tried in two throwaway clusters. Nothing exists at Google yet.
- 2027-01-01: **step 13, the parts at Google that always stay.** Pull request #31. About $13 a month. Both databases are stopped and there is no cluster.

## Step 4 checklist
- [x] Migrations, images, and building only changed services
- [x] Auth: sign-in, sessions, deletion, erasure job, bans, fake users
- [x] One real Google sign-in, on 2026-12-31 through the website
- [x] Profile: all four types, bands, requests, blocks, gRPC answers, and reactions to Auth, Social and Opportunity
- [x] First k6 numbers: about 1,000 requests per second from one container. See `MEASUREMENTS.md`.

## Step 5 checklist
- [x] Files: upload links, `media-worker`, deletion, avatars
- [x] R2 account, buckets and keys, and the real storage tests
- [x] The R2 test key as GitHub secrets
- [x] Google Vision switched on, and one real check
- [x] Social and `counter-worker`
- [x] Reporting: cases, decisions, undo, permanent record

## Step 6 checklist
- [x] Concert: line-ups, withdrawing, cancelling, `reminder-job`
- [x] Opportunity: auditions, jam posts, applications, PDFs, jam invites
- [x] Audition to band membership, through the whole running system

## Step 7 checklist
- [x] Filling feeds: items from every event, copying in batches, follows, removals
- [x] Opening feeds: ranking, nearby, scrolling, outages
- [x] The follower limits 0, 10,000 and unlimited, measured. See `MEASUREMENTS.md`.

## Step 8 checklist
- [x] Alerts in the app: who is told, the list, the live stream
- [x] Chat: messages, requests, sockets
- [x] 5,000 open connections on one container, measured. See `MEASUREMENTS.md`.

## Step 9 checklist
- [x] Search: the index, `search-api`, posts like this one, rebuilding with `make resend`
- [x] News: `news-job`, one story with several links, taking a story down
- [x] The speed of one `search-api`. See `MEASUREMENTS.md`.
- [x] Udit checks the labels of the 50 searches in `tools/quality/searches.yaml`
- [x] 193 real articles, fetched and labelled
- [x] One real quality run each, for $0.073 together. `ALIKE` (News) is now 0.76, `LEAST_ALIKE` (Search) stays 0.25. See `MEASUREMENTS.md`.
- [x] Filters found in a text only lift results. That finds 97% instead of 82%. See decision 0033.

## Step 10 checklist
- [x] Part 1, here: one address for all APIs, names for up to 100 IDs, `make demo`
- [x] Part 2, `frikkinwave-frontend`: the look, sign-in, profile switcher, own profiles, automatic checks
- [x] Part 3: feed, profile and band pages, posts, concerts, auditions, search, news
- [x] Part 4: live alerts, chat, invites, applications, jam invites, blocking, moderation, deleting the account
- [x] Vercel connected, by Udit

## Step 12 checklist
- [x] Part 1, packaging: one chart for all services, tested in a throwaway Kubernetes. Pull request #27, decision 0037.
- [x] Part 2, Google Cloud as code, in three parts and two sizes. Pull request #28, decision 0038.
- [x] Part 3, delivery: Argo CD, gradual releases, scaling, dashboard, `make cloud-up` and `make cloud-down`. Pull request #29, decision 0039. Both Kubernetes checks green on 2027-01-01; they run at night and by hand.
- [ ] Only step 13 can show: limits and permissions at Google, scaling by CPU, Grafana Cloud, publishing images, two regions together.

## Step 14 checklist
- [x] Part 1, fixes before anything starts (#33, and #4 in the frontend): storage of its own for staging, staging alone or first, at most 24 CPUs, a first machine that Mumbai accepts, demo people for the live site, and a page for when the API is off
- [x] Part 2, staging alone in the US, on 2027-01-01 for two hours. Seven flows passed through its real address: uploads, follows, auditions, feed, search, chat, live connections. One release reached all 22 programs in 3 minutes without a failed request. Everything is off again.
- [x] Four faults found by it and fixed: releases from two branches (#34), the login helper (#34), a second `make cloud-up` that wanted to change the cluster, and Kafka topics that blocked switching off. The nightly check now removes an environment, too.
- [x] Part 3, production in the US, on 2027-01-01 for under three hours. Everything started in 3.5 minutes from its release. Udit signed in, made a profile and posted a picture. OpenAI works without a key, and 40 news stories arrived. Everything is off again.
- [x] A release arrived by itself: 3 minutes until Argo CD saw it, 8 until all 22 programs ran it, and 600 of 600 requests answered as expected.
- [x] Found in production: the first search of each pod waited for OpenAI's pass and fell back to words. Fixed in #36, from 2 seconds to 0.5.
- [ ] Still to see: more than one pod by scaling, and the moderator page with a real account.
- [ ] Part 4, both regions

Decided by Udit on 2027-01-01: the site is on only for sessions and demos, everybody with a Google account may sign in (at first only a test list), and the live site shows the 36 made-up musicians. Ask before the launch costs more than $25.

## Step 13 checklist
- [x] Part 1, safety: storage for Terraform's record, budget alerts at about $50, $100 and $200, nightly timers that delete clusters, copies and the load balancer. Started by hand on 2027-01-01. Cloud SQL answers "not allowed" for a database that does not exist, so that answer at night is harmless.
- [x] Part 2, kept parts: network, databases (stopped), images, secret boxes, address, certificates. The timers stopped both databases and deleted a throwaway one named `core-us`.
- [x] Part 2, DNS: at Cloudflare since 2027-01-01, GoDaddy stays the registrar. Both certificates are active.
- [x] Part 3, keys: R2, Google sign-in, Vision, Grafana Cloud and NewsData.io are stored and tested. OpenAI knows our Google account instead of a key; only a pod in the cluster can prove that, in step 14. Staging has no keys yet.
- [x] Part 4, images: all 12 are published, 0.7 GB in all. The branch `releases` names them for staging and production. The public logs do not name our project.
- [x] The free credit ends around 2027-03-30: 88 days were left on 2027-01-01.

## Decisions made since the plan
All 2026-12-30:
- **Layout:** `contracts/`, `services/`, `libs/`, `tools/`, `deploy/`, `infra/`, `docs/decisions/`. The web app and its tests of whole journeys are in `frikkinwave-frontend`. Each folder is created at its own step. Generated code is not committed. A service's table design becomes its first migration, so there is only one copy.
- **Social, Concert and Opportunity call Profile over gRPC** for permission and block checks, and refuse the write if it fails. The plan listed no way to check. See decision 0005.
- **`auth.events` topic added,** because no service could learn that an account was created or deleted.
- **`media.events` topic added,** because nothing told the owning service that an upload had passed its checks.
- **`follower_counts` table added to Social,** because counting 1M follows on each call is too slow.
- **Google Cloud account opened early,** at step 1 instead of step 13. Until then it held only the sign-in client and, since step 5, one key limited to Google Vision.
- **Social, Concert and Opportunity read `profile.events`,** so blocks cancel pending jam requests, and hidden or erased profiles disappear there too.
- **`account-erasure-job` added to Auth,** the 19th workload. It runs daily, because nothing in the plan erased accounts after 30 days.
- **`counter-worker` also reads `social.events`,** to keep `follower_counts` in batches.
- **`unavailable_profiles` table added to Social,** so hiding a profile changes one row.
- **`jam_invites` and `pdf_uploads` tables added to Opportunity,** for direct jam invites, and so PDFs are checked before they are attached.
- **`viewer_blocks` table added to Feed,** a copy of blocks used only for display, so nearby items leave out blocked people without a call to the US.
- **Opening a feed may use a slightly old permission check** (`allow_stale`), the only exception to decision 0005.
- **Four tables added to Notification.** They are copies built from events, so alerts do not depend on other services and a reminder can find a concert's followers.
- **`search.reindex` topic added,** so the search index can be rebuilt without reading other services' tables or replaying real events.
- **`contracts/catalog/`, `contracts/qdrant/` and `contracts/llm/` added** for the fixed lists, the search index and the model output schemas.
- **Reporting content added,** with a `moderation.events` topic, three tables in Social, and a moderator list in Social's settings. See decision 0018.
- **uv is the Python package manager.**
- **`make cloud-up` and `make cloud-down`** are the later cloud commands, because `make up` and `make down` run the local setup.
- **`news-job` connects to Postgres directly,** not through PgBouncer, because its lock lasts longer than one transaction.
- **Shared code** waits during outages and buries only bad events. See decision 0019.
- **Migrations use Alembic** with plain SQL files. See decision 0020.
- **The Google sign-in client is created at step 4,** the one exception to creating nothing in Google Cloud before step 13. It is free.
- **Avatar uploads move to step 5,** where file storage and `media-worker` arrive.
- **A request past its 30 days shows as expired at once.** Its row is updated the next time someone acts on it, so no extra job is needed.
- **Sign-in can also end with `try_again`,** when Auth's database is down.
- **People see their own changes** through a 5-second cookie that sends their reads to the primary. See decision 0021.
- **`unavailable_users` table added to Profile,** so a banned person cannot create a profile while their token still works. See decision 0021.
- **Some error answers added to `profile.yaml`** (400 and 403) that its rules already implied.
- **Step 5, image checks:** Google Vision, behind a common interface. Tests and load runs use a stand-in. Turning Vision on, with one key limited to it, is an exception to creating nothing in Google Cloud before step 13. Udit approved it on 2026-12-30. The first 1,000 checks a month are free, then $1.50 per 1,000.
- **Step 5, storage:** real Cloudflare R2 from now on, with no local storage server. Four buckets: private and public, for the app and for tests. The two keys reach only their own buckets, and GitHub gets only the test key.
- **Step 5, packages:** Pillow in `media-worker`, and boto3 there and in services that hand out upload links.
- **Step 5, deleting files:** a new `media.deletions` topic, handled by `media-worker`. A deleted post's images go at once, unless a report is open; then they go once a moderator decides. Erasing an account always deletes them. Raw uploads are deleted after a day.
- **Step 5, likes, comments and follows on concerts and news:** Social keeps a list of valid IDs from `concert.events` and `news.events`. Unknown IDs get "not found".
- **`avatar_upload` added to a profile's own view,** so people learn why an avatar was refused. Avatars always have the widths 64, 256 and 512. See decision 0022.
- **Social keeps its own copy of blocks,** besides asking Profile, so a follow cannot slip past a block. See decision 0023.
- **Hiding a profile cancels nothing,** because hiding can be undone. Only deletion, or a band without members, changes concerts and line-ups. See decision 0024.
- **No reminder for a concert announced less than 24 hours before,** unless it is moved.
- **Concerts start within five years,** so that a mistyped year is refused.
- **PDFs for applications:** at most 20 uploads a day per musician. Unused ones go after a day, and a withdrawn application's go at once. See decision 0025.
- **Opportunity keeps its own copy of blocks and unavailable profiles,** as Social does (decisions 0023 and 0024).
- **What the feed shows:** a reminder replaces its concert's item, and nothing appears that was not shared. See decision 0026.
- **`feed-fanout` also turns events into feed items,** so `feed-api` only reads.
- **How a feed is opened:** newest first with a head start for the reader's country, and limits on news and nearby items. See decision 0027.
- **Three fields added to Social's gRPC answers** (an image's ID, a post's creation time, a follower count), because `feed.yaml` promises them.
- **`redis` is the Python client for Redis,** used through `Cache` in `libs/service`.
- **Nothing is sent outside the app.** `notify-sender` and everything it needed are gone. See decision 0028.
- **Chat limits:** 30 messages a minute and 20 new conversations a day per person. Two tables added to Chat, for these limits and for deleted profiles. See decision 0029.
- **`websockets` is the package for sockets,** used by uvicorn.
- **OpenAI for searches and news,** behind a common interface. A pretended model is the default everywhere, and all quality runs together stop at about 50 rupees. See decision 0030.
- **Search gets the acting profile,** so people who blocked it are left out. See decision 0031.
- **Search in the language of the text:** we split words ourselves, because Qdrant's splitting misses some Japanese.
- **News comes from NewsData.io,** not from RSS feeds. The free plan is 12 hours late. See decision 0032.
- **The limits of NewsData.io are respected:** one request at a time, waiting when told to, and longer waits after each failure. Before, 20 requests at once were half refused. See decision 0032.
- **No news in Hindi.** English, and Japanese for Japan. See decision 0032.
- **No stored OpenAI key in the cloud,** if it works with clusters that are created again each time. See decision 0030.
- **GitHub looks for secrets** in the repository and refuses a push that contains one.
- **The frontend has its own public repository,** `frikkinwave-frontend`, and runs on Vercel. The launch needs our own domain. See decision 0034.
- **The website looks like a gig poster,** uses six packages next to Next.js, and gets demo content from `make demo`. See decision 0035.
- **One local address for all APIs,** `http://localhost:18000`, and names for up to 100 IDs at once. See decision 0036.
- **`news_sources` holds a domain instead of a feed address,** because publishers are added when their first article arrives.
- **A position in Kafka that could not be saved is saved later.** Before, a queue could look unread forever.
- **The website's address is `https://www.frikkinwave.com`,** and `frikkinwave.com` redirects there. The Vercel project is `frikkinwave-web`. It publishes each change to the frontend's `main`. Its only setting is `NEXT_PUBLIC_API_URL`, `https://api.frikkinwave.com`. That name does not exist before step 14.
- **DNS is at Cloudflare since 2027-01-01,** because R2 serves images from our own address only if Cloudflare has the domain. All records are "DNS only", except `media.frikkinwave.com`. Production has its own two R2 buckets.
- **The cloud comes before step 11,** because the credit has an end date and the launch does not need the traffic tools. What step 15 needs from them is built before it.

## Known gaps
- `make cloud-down` makes a backup each time, and nothing deletes those. Erased people stay in them. The privacy page says so.
- Google Vision has no spending limit. That matters more once everybody can sign in.
- The nightly shutdown at Google loses events that are still in Kafka. `make cloud-down` does not.
- Alerts to a phone are not built. They need Grafana Cloud.
- Three experiments of the plan have no switch yet: one refresh at a time for a popular cache key, gRPC balancing, and database connections per container.
- Dead letters can be read but not sent again. No tool does that yet.

## Waiting for a decision
- Step 14, part 4. It costs money by the hour.
