# Frikkinwave global system plan

Dec 30, 2026 · @Udit Aditya

## Approach

Every part is built once, in its final form, and the complete system launches together: 10 services, two regions, a dedicated vector database, and one pipeline. Nothing is built as a small version to be replaced later.

Three rules make that work:

1. **Contracts first.** gRPC definitions, event schemas, APIs and table designs are agreed before any service is written, so services fit together without rework.
2. **Order still exists, but nothing is thrown away.** Feed needs Profile to exist, so services are finished one after another. Each is complete when it is finished.
3. **Experiments are switches, not rewrites.** The final code can turn caching, fan-out mode or connection balancing on and off. The before-and-after numbers come from changing a setting.

The cloud account is opened last. All services run together in Docker Compose and pass their tests in CI first, because the Google Cloud trial lasts 90 days from sign-up and cannot be paused.

**What launching once does not mean:** the environment is still destroyed after each session to save credit, and recreated from the same code. Normal releases also continue through the pipeline. Neither one changes the design.

## Goals and skills

The project exists to give firsthand experience of scaling a distributed system, for big tech system design interviews and GenAI roles. Each goal needs measured proof, not just a working feature.

| Goal | Where it is exercised | Proof to collect |
| --- | --- | --- |
| Scale reads | Redis, service replicas, Postgres replicas | p99 before and after each one |
| Scale writes | Kafka, batching, table partitioning | A 10x spike loses nothing and lag recovers |
| Geo reads | US and Mumbai regions | Latency from Asia with and without Mumbai |
| Regional content | Country ranking in the feed | Japanese users see more Japanese content |
| Feed fan-in, fan-out, celebrity | Feed service | Three modes compared with numbers |
| Hot keys | Viral post, very popular band | Load on one key before and after the fix |
| Terraform | All cloud resources | One command creates, one destroys |
| Kubernetes | Two GKE clusters | Autoscaling, rollouts, node failure |
| Load balancer and API gateway | Entry point of both regions | Routing and rate limits under load |
| Central auth | Auth service | Tokens verified without calling Auth |
| CI/CD | Monorepo pipeline | Only changed services build; bad releases roll back |
| Logs, metrics, traces | Grafana Cloud, Prometheus | One dashboard explains each bottleneck |
| AI engineering | Search, news, moderation | Recall@10, precision and recall |

### Skills covered

- **Data modelling:** identity separate from roles, supertype and subtype tables, partial unique indexes, history instead of deletes, partitioning
- **Concurrency:** row locks, write skew, guarded updates, idempotency keys, races between two admins
- **Distributed systems:** outbox, at-least-once delivery, idempotent consumers, dead-letter topics, eventual consistency, replica lag, read-your-own-writes
- **Communication:** REST, gRPC, Kafka, SSE, WebSockets, and when to use each
- **Scaling:** autoscaling signals, connection pooling, cache stampedes, hot keys, hot partitions, backpressure
- **Security:** OAuth and OIDC, JWT, refresh token rotation, CSRF, object-level permissions, prompt injection
- **Platform:** Docker, Kubernetes, Helm, Terraform, Argo CD, CI/CD, secrets, workload identity
- **Reliability:** SLOs, alerting, tracing, game days, incident reports, disaster recovery
- **AI:** embeddings, hybrid retrieval, structured LLM output, deduplication, evaluation, cost control

## Product requirements and rules

One person logs in once and can act as several profiles: musician, band, jam pad or venue. A user has no role column; permissions come from the profiles they own or administer.

### Profiles

- Users create musician, band, jam pad and venue profiles. One musician profile per user.
- Musicians choose instruments and genres from fixed lists. These changes never appear in the feed.
- Musicians can add YouTube performances and choose whether each is shared to the feed. Only the video ID is stored.
- Jam pads show their area publicly; the owner decides when to share the full address, because it may be a home.
- One website with a profile switcher. No subdomain per role.

### Bands

- A band works like a WhatsApp group: one or more members are admins, and there is always at least one.
- If the last admin leaves, the longest-serving member is promoted. If the last member leaves, the band becomes inactive, not deleted.
- Members keep `joined_at` and `left_at`. Each band chooses whether to display past members, and the API enforces that choice.
- A person who does not play can be a member with no instruments.

### Concerts

- Only the venue’s creator can create concerts there.
- The concert creator picks and announces the bands. Bands are notified and can remove themselves, which notifies the venue.
- Followers of the concert or of any band on it see it once in their feed.
- Changed or cancelled concerts update their feed items. “Tomorrow at 7pm” is always worked out from the stored start time.

### Auditions and jams

- Bands post auditions; musicians apply with PDFs, links or YouTube videos.
- Applying is not consent to join. Being selected sends an invite, which the musician must accept.
- Musicians can look for others to jam with and suggest a jam pad. This is not a booking.

### Requests and consent

Consent is required when an action makes a public claim about someone or gives someone access.

| Action | Who accepts |
| --- | --- |
| Band invites a musician | The musician |
| Musician asks to join (bands can turn this off) | Any band admin |
| Band lists a past member | That musician |
| Response to a jam post, or a direct jam invite | The author, or the invitee |
| First DM from a stranger | The recipient; one message is held until accepted |
| Promotion to admin, removal, follow | Nobody; the person is notified of the first two |

- States: pending, accepted, rejected, withdrawn, expired after 30 days, cancelled. Final states never change.
- A rejected musician waits 30 days before asking the same band again.
- An invite and a join request between the same two sides accept each other.
- Audition applicants are told when they are rejected. Declined DMs and jam invites stay silent.
- Blocking someone cancels pending requests and prevents new ones.
- Only accepted results reach the feed. Requests, rejections and removals never do.

### Feed, social and messaging

- The feed mixes activity, concert reminders, image posts, shared videos and real music news.
- It contains what the user follows plus nearby items, ranked with a boost for their country.
- Activity is posted automatically, with a “don’t share” option.
- Follow, like and comment work on posts, profiles, concerts and news as appropriate.
- DMs are between profiles. A band’s inbox is shared by its admins; a venue’s or jam pad’s goes to its creator.

### Search, news and notifications

- Semantic search covers the feed, people and all other profiles. DMs and portfolio files are never indexed.
- News comes only from an approved list of sources, links out, and never copies article text or photos. About one feed item in eight at most.
- Notifications go by email, SMS or WhatsApp, and browser. SMS and WhatsApp are kept for confirmations and reminders because each message costs money.

## Architecture and regions

```text
                 Browser (Next.js) --> Global load balancer (one IP)
                          |                              |
        US HOME REGION    v                              v   MUMBAI READ REGION
        API gateway  <--------------- writes ------- API gateway
             |                                           |
        all 10 services                    profile, social, feed-api, live
          |      |       |                          |               |
       Qdrant  Redis  Postgres ---- copy ----> Postgres replicas  Redis cache
          ^      ^    primaries
          |      |       | outbox
          workers <--- Kafka
```

The US holds the Postgres primaries, Kafka and all workers. Mumbai serves reads from its own replicas and cache, and forwards every write to the US.

- **Why the US is home:** testing happens from India, so the slow reads are felt directly and then improve when Mumbai is switched on. A real product would sit near most of its users.
- **More regions:** a region is one Terraform module. Tokyo or Europe is added by listing it, with no redesign.
- **Read-your-own-writes:** replicas lag slightly, so after a user changes something, their reads go to the primary for a few seconds.
- **Live alerts in Mumbai:** the `live` pods there subscribe to the US Redis, because alerts are published there.
- **US-only features:** search and chat are always served from the US, even for users in Asia. That extra latency is accepted.
- **If the US fails:** Mumbai still serves cached and replicated reads, but writes stop until the US returns. Automatic promotion of a replica is not part of this design.

### Which protocol, where

| Path | Protocol | Reason |
| --- | --- | --- |
| Browser to services | REST | Simple to debug and cache |
| Service needs an answer from a service | gRPC | Typed contract and deadlines |
| Service announces a fact | Kafka | The sender never waits for consumers |
| Server pushes to the browser | SSE | One-way, plain HTTP, reconnects by itself |
| Two-way chat | WebSocket | Both sides send constantly |

gRPC is used for Feed to Profile, Feed to Social, and Chat, Social, Concert and Opportunity to Profile. Calls are batched, always carry a deadline of about 200 ms, and fall back to cached data. Permission and block checks are the exception: their fallback is to refuse the write, because a cached answer could let a removed admin keep acting. Opening a feed is not a write, so its permission check may use a replica or a short cache. Clients use a headless Service with round-robin balancing, because one long-lived gRPC connection otherwise sends everything to a single pod.

## Services and workloads

Ten services run as 19 workloads: 16 long-running containers and 3 scheduled jobs. A service is split into several workloads only when the parts scale on different signals.

| Service | Purpose | Workloads |
| --- | --- | --- |
| Auth | Google sign-in, sessions, token issuing | `auth`, `account-erasure-job` (scheduled) |
| Profile | Musicians, bands, members, jam pads, venues, requests | `profile` |
| Social | Posts, follows, likes, comments | `social`, `counter-worker` |
| Concert | Concerts, line-ups, reminders | `concert`, `reminder-job` (scheduled) |
| Opportunity | Auditions, jam posts, applications | `opportunity` |
| Feed | Builds and serves feeds | `feed-api`, `feed-fanout` |
| Chat | DMs over WebSocket | `chat` |
| Notification | Decides, sends and streams alerts | `notify-worker`, `notify-sender`, `live` |
| Search | Query parsing, hybrid search, indexing | `search-api`, `search-indexer` |
| News | Fetches and classifies music news | `news-job` (scheduled) |
| Shared | Image checks and resizing; event publishing | `media-worker`, `outbox-relay` |

- **`account-erasure-job`** runs daily and erases accounts whose 30-day deletion period is over.
- **`counter-worker`** batches likes and follower counts so a viral post does not queue thousands of updates on one row.
- **`notify-sender`** runs per channel, so slow email never delays browser alerts.
- **`media-worker`** checks type and size, removes location data, creates thumbnails and runs moderation before an image is shown.
- **`outbox-relay`** is one image with a small instance for each service that publishes events.
- **Next split, only if measured:** move follows out of Social if fan-out reads slow down posts.

All code lives in one monorepo. Separate deployment does not need separate repositories. Shared libraries hold technical code only, never business logic or database models.

## Infrastructure inventory

Everything runs on Google Cloud except media storage, DNS, the frontend, dashboards and code hosting. Sizes are starting points, to be corrected after the first load tests.

### Clusters and servers

| Component | US | Mumbai | Notes |
| --- | --- | --- | --- |
| GKE Standard cluster, zonal | 1 | 1 | Standard mode, so node scaling is visible |
| General nodes, 4 vCPU and 16 GB | 2–6 | 1–3 | Services and gateway |
| Stateful nodes, 2 vCPU and 8 GB | 3 | – | Kafka, Redis, Qdrant |
| Spot worker nodes, 4 vCPU | 0–4 | – | Kafka consumers, which can be interrupted |
| Traffic generator VMs, small | 1 | – | Plus one each in Tokyo and Frankfurt |

Each cluster has `production` and `platform` namespaces. The US cluster also has `staging`. Sharing one cluster saves money; companies usually separate these environments further.

### Data and storage

| Component | Technology | Set-up | Holds |
| --- | --- | --- | --- |
| Core database | Cloud SQL Postgres | US primary, 1 US replica, 1 Mumbai replica | Auth, Profile, Social, Concert, Opportunity, News |
| Activity database | Cloud SQL Postgres | US primary, 1 US replica, 1 Mumbai replica | Feed, Chat, Notification |
| Connection pooling | PgBouncer | In front of every database | Keeps pods from exhausting connections |
| Vector database | Qdrant, self-hosted | 3 pods, 2 copies of each shard, US | Embeddings, keyword vectors, filters |
| Cache | Redis | One per region | Profiles, feeds, rate limits |
| Realtime | Redis, separate instance | US only | Live alert channels, online status |
| Event stream | Kafka with the Strimzi operator | 3 brokers, 3 copies of each message | All events and jobs |
| Media storage | Cloudflare R2 (S3-compatible) | Public bucket and private bucket | Images; private portfolio PDFs |
| Platform storage | Google Cloud Storage | Survives cluster deletion | Terraform state, backups |

- **Two database instances, not one.** Feed, chat and notifications write far more than the rest. Separating them now avoids a migration later.
- **Each service has its own database** inside those instances and never reads another service’s tables.
- **Qdrant over Pinecone:** it combines meaning, keywords and filters in one query, runs in the same cluster and has no usage fee. It also teaches how to run a vector database.
- **Two Redis instances:** a full cache may drop keys, which must never affect live alerts.
- **R2 over Google storage for media:** downloads are not charged, and files survive when the cluster is destroyed.

### Network and edge

| Component | Technology | Job |
| --- | --- | --- |
| DNS | Cloudflare | Points the API domain to a fixed global IP |
| Global load balancer | Google Cloud, external HTTP(S) | Sends users to the nearest healthy region, ends TLS |
| API gateway | Envoy Gateway, one per region | Routing, token checks, rate limits, WebSocket and SSE |
| Private network | Google VPC across both regions | Mumbai to US writes, database traffic |
| Internal rules | Kubernetes NetworkPolicies | Only expected services can talk to each other |
| Frontend | Next.js on Cloudflare | Web app with the profile switcher |

### Platform and delivery

| Component | Technology | Job |
| --- | --- | --- |
| Infrastructure as code | Terraform | Clusters, databases, network, node limits |
| App packaging | Helm | One chart shared by all services |
| Deployment | Argo CD | Keeps each cluster matching Git |
| Gradual rollout | Argo Rollouts | Canary and automatic rollback |
| Autoscaling | KEDA, GKE cluster autoscaler | Pods, then nodes |
| CI | GitHub Actions | Checks, builds, image publishing |
| Images | Google Artifact Registry | One image per service, tagged by commit |
| Secrets | Secret Manager, External Secrets | No secrets in Git |
| CI access to cloud | Workload Identity Federation | No stored cloud keys |

### Observability and testing

| Component | Technology |
| --- | --- |
| Dashboards, long-term metrics, logs, traces | Grafana Cloud |
| Metrics used for scaling and rollbacks | Prometheus in each cluster, short retention |
| Collection | OpenTelemetry, Grafana Alloy |
| Load and traffic | k6, Grafana Cloud k6 |
| Uptime checks | Grafana Synthetic Monitoring |

Prometheus stays inside the cluster so that autoscaling and rollbacks do not depend on an outside service. Only the metrics worth keeping are sent to Grafana Cloud.

### Outside services

| Need | Choice |
| --- | --- |
| Sign-in | Google (OpenID Connect) |
| Browser alerts when the tab is closed | Web Push |
| Email, SMS and WhatsApp | One provider each, behind a common interface |
| Embeddings and LLM | Model API, behind a common interface; embeddings must handle several languages, including Japanese |
| News | Approved RSS feeds, then NewsData.io if coverage is thin |

Fake users must never trigger real emails or messages. Synthetic accounts always use a test sender, which can also be made slow on purpose.

## Data model and events

Postgres is the source of truth. Redis, Qdrant and precomputed feeds can all be rebuilt from it.

### Tables by service

| Service | Tables |
| --- | --- |
| Auth | `users`, `identities`, `sessions` |
| Profile | `profiles`, `musicians`, `bands`, `jampads`, `venues`, `band_members`, `band_member_instruments`, `membership_requests`, `instruments`, `genres`, `musician_instruments`, `profile_genres`, `profile_videos`, `blocks` |
| Social | `posts`, `post_images`, `follows`, `follower_counts`, `likes`, `like_counts`, `comments`, `unavailable_profiles`, `report_cases`, `reports`, `moderation_actions` |
| Concert | `concerts`, `concert_performers` |
| Opportunity | `opportunities`, `applications`, `application_attachments`, `pdf_uploads`, `jam_invites` |
| Feed | `feed_items`, `feed_item_audiences`, `feed_entries`, `viewer_blocks` |
| Chat | `conversations`, `messages`, `read_states` |
| Notification | `notifications`, `deliveries`, `preferences`, `push_subscriptions`, `recipients`, `known_profiles`, `profile_controllers`, `concert_followers`, `phone_verifications` |
| News | `news_sources`, `news_stories`, `news_articles`, `news_story_genres` |

Every service that publishes events also has an `outbox_events` table. Every consumer records the event IDs it has handled, unless a unique key already does that job.

### Rules the database enforces

| Rule | How |
| --- | --- |
| One musician profile per user | Partial unique index on `profiles.owner_user_id` |
| One active membership per person and band | Partial unique index where `left_at` is empty |
| One open request per band and musician | Partial unique index where status is pending |
| One application per musician and audition | Unique on opportunity and applicant |
| One like per person and item | Primary key on profile and target |
| One conversation per pair | Unique on the two profile IDs in sorted order |
| No duplicate message after a retry | Unique on conversation, sender and `client_message_id` |
| No duplicate feed item | Unique on `source_event_id` |
| At least one band admin | Lock the band row for every membership change |

`feed_entries` is partitioned by profile and `messages` by conversation, because they grow fastest. Each feed keeps only its newest 500 or so entries.

### Kafka topics

| Topic | Key | Read by |
| --- | --- | --- |
| `auth.events` | User ID | Profile, Notification |
| `profile.events` | Profile ID | Feed, Search, Notification, Chat, Social, Concert, Opportunity |
| `social.events` | Post or profile ID | Feed, Search, Notification, `counter-worker` |
| `social.likes` | Post ID plus a random suffix | `counter-worker` |
| `concert.events` | Concert ID | Feed, Search, Notification |
| `opportunity.events` | Opportunity ID | Feed, Search, Notification, Profile |
| `chat.events` | Conversation ID | Notification only |
| `news.events` | Story ID | Feed, Search |
| `feed.fanout-jobs` | Batch ID | `feed-fanout` workers |
| `notify.email`, `notify.sms`, `notify.push` | User ID | `notify-sender` |
| `search.reindex` | ID of the thing | `search-indexer` |
| `moderation.events` | User or profile ID | Auth, Profile |
| `media.uploads` | File ID | `media-worker` |
| `media.events` | File ID | Profile, Social, Opportunity |

- Each consumer has its own dead-letter topic.
- Start with 12 partitions on busy topics. Consumers beyond the partition count sit idle.
- The random suffix on likes stops one viral post from filling a single partition.
- Event fields are only ever added, never renamed or reused. CI rejects breaking changes.
- `chat.events` never carries the message text and never goes to Search.
- `auth.events` carries email addresses, so it has short retention and only the two readers listed.
- `media.events` reports whether an upload passed its checks. The owning service shows a file only after that.

## Key designs

### Sign-in and permissions

Google proves who the user is, Auth issues the token, the gateway checks it, and each service decides what the user may do.

1. The user approves Google sign-in, and Google returns a one-time code.
2. Auth exchanges the code, verifies Google’s ID token, and finds or creates the user by Google’s `sub` value, not by email.
3. Auth issues its own access token (15 minutes) and refresh token (replaced on each use), both in `HttpOnly` cookies with CSRF protection.
4. Gateways and services verify tokens with Auth’s cached public key, so Auth is not called on each request.

A banned user can keep access for up to 15 minutes. Every request names the profile it acts as, and the service checks ownership or band admin status each time. Public profiles return 403 when editing is refused; private items return 404.

### Publishing events safely

Saving data and publishing an event cannot be one step across Postgres and Kafka. The change and its outbox row are saved in one transaction, and `outbox-relay` publishes the row afterwards. A crash can cause a duplicate but never a loss, and consumers ignore duplicates.

### Feed

The hybrid feed is built once, with a follower limit that decides how each author is handled.

| Follower limit set to | Behaviour | Use |
| --- | --- | --- |
| 0 | Everything is gathered when the feed is opened (fan-in) | Experiment |
| Unlimited | Every post is written to every follower (fan-out) | Experiment |
| A measured value | Normal authors fan out; celebrities are merged on read | Final design |

- Fan-out jobs are split into follower batches with different keys, so one celebrity does not fill a single partition.
- One concert that involves several followed bands appears once.
- Nearby and country-boosted items are merged on read. New jam pads have no followers, so nearby is how they are found.

### Live alerts and chat

- **SSE:** the notification is saved to Postgres, then announced on a Redis channel for that user. The pod holding the connection pushes a small hint, and the browser fetches the details.
- **Reconnecting:** the browser sends the last event ID it saw, and missed alerts are resent from Postgres. Random delays prevent everyone reconnecting or refetching together.
- **Chat:** a message is acknowledged only after it is saved. Redis delivers it to the right pod, and Kafka tells Notification in case the recipient is offline.
- **Removed admins:** `BandAdminChanged` clears cached access and closes their open sockets, because a socket is otherwise checked only when it connects.

### Search

This is hybrid search, not RAG: it returns ranked profiles and posts, not a written answer.

1. **Understand:** an LLM turns “metal drummer in Noida” into instrument, genre and city. Results are cached, with plain keyword search as the fallback.
2. **Retrieve:** Qdrant runs meaning and keyword search with hard filters for type, instrument, genre and place.
3. **Rank:** the two lists are merged with reciprocal rank fusion, then adjusted for distance and activity.
4. **Blend:** people, bands, posts and venues share one results page.

The same embeddings power “posts like this”. Quality is measured with about 50 labelled queries and recall@10 for keyword only, vector only and hybrid.

### Music news

1. Every 30 minutes, fetch from approved sources.
2. Group articles about the same story using embeddings.
3. Classify and extract artist, country and date with an LLM, checked against a fixed schema.
4. Match to users by genre and country, and publish one story with links to its sources.

Article text is untrusted, so the LLM has no tools. News never creates a concert and never sends an alert. Quality is measured on about 200 hand-labelled articles.

## Scaling rules

Terraform sets the limits and Kubernetes does the scaling: KEDA adds pods, and GKE adds nodes when pods no longer fit. Postgres does not scale automatically; it is resized or given replicas.

Pods needed = current pods × (current value ÷ target), rounded up. Four pods at 90% CPU with a 60% target become six.

| Workload | Scales on | Starting target | Min–max |
| --- | --- | --- | --- |
| `auth` | CPU | 60% | 2–3 |
| `profile`, `social` | CPU | 60% | 2–6 |
| `concert`, `opportunity` | CPU | 60% | 1–3 |
| `feed-api`, `search-api` | Requests per pod | 70% of one pod’s measured limit | 2–10 |
| `feed-fanout` | Kafka lag | 1,000 messages per pod | 1–12 |
| `counter-worker`, `notify-worker` | Kafka lag | 500 messages per pod | 1–6 |
| `notify-sender`, `media-worker`, `search-indexer` | Kafka lag | 200 messages per pod | 1–4 |
| `live`, `chat` | Open connections | 5,000 per pod | 2–6 |
| `outbox-relay` | Fixed | – | 1 per publishing service |

Every number is a starting guess until k6 measures the real limit of one pod.

- **Not CPU for the Feed API:** it mostly waits on Redis and Postgres, so it can be slow while CPU looks low.
- **Leave out `replicas`** wherever autoscaling is on, or a deploy resets the pod count during a spike.
- **Database ceiling:** pods × connections per pod must stay under the limit, which is why PgBouncer is in front.
- **Open connections do not rebalance:** new `live` and `chat` pods receive only new connections.
- **Trial quota:** the free trial does not allow quota increases, so the vCPU limit may be reached before these maximums.

## CI/CD, testing and deployment

Each image is built once, tested in staging, and the same image goes to production.

### Pipeline

1. **Pull request.** All checks below must pass before merging.
2. **Merge.** Only changed services are built, scanned, tagged with the commit and published.
3. **Staging.** Argo CD deploys, migrations run first, then smoke, end-to-end and a 2-minute k6 test.
4. **Approval.** Merging the change that updates the production version is the approval.
5. **Production.** Mumbai first, then the US, with automatic rollback on errors or slow p99.

If the cluster is switched off, the pipeline publishes the image and skips the deploy. The next start-up picks up the latest version.

### Tests

| Stage | What is tested | Tools |
| --- | --- | --- |
| Pull request | Style, types, unit tests | Ruff, mypy, pytest |
| Pull request | Services with real Postgres, Redis, Kafka and Qdrant | Testcontainers |
| Pull request | Breaking gRPC and event changes | `buf breaking` |
| Pull request | Kubernetes and Terraform files | kubeconform, `terraform validate` |
| Pull request | Known vulnerabilities | Trivy |
| Nightly | Whole system starts and talks to itself | Docker Compose; temporary Kubernetes inside CI |
| Staging | Sign up, follow, post, see it in the feed | End-to-end tests |
| Staging | p99 and error limits | k6 |
| By hand | Full load, failures, hot keys | k6, failure scripts |

Tests that must exist: two admins leaving at once, two admins answering the same request, a crash before publishing, a duplicate event, and a removed admin losing chat access.

There is no local Kubernetes. The temporary cluster exists only inside a CI run, to catch broken deployment files before any cloud money is spent.

### Deployment strategies

| Workload | Strategy | Reason |
| --- | --- | --- |
| `feed-api` | Canary: 10%, 50%, 100% | Most traffic and most risk |
| Other web services | Rolling, never below full capacity | Simple and safe enough |
| Kafka consumers | Rolling | No web traffic to split |
| `live`, `chat` | One pod at a time | Each restart disconnects users |

- **Zero downtime needs** readiness probes, a short delay before stopping, and finishing requests already in progress.
- **Database changes** work with both old and new code: add, write to both, switch reads, then remove in a later release.
- **Blue-green** is understood but not used, because it doubles the pods. **Feature flags** separate deploying code from releasing it.
- **Canary needs traffic,** so k6 runs during the rollout.

## Traffic, monitoring and experiments

Synthetic users around the world keep the system busy while it is on, and every experiment produces a before-and-after number.

### Synthetic global traffic

| Layer | Source | Purpose |
| --- | --- | --- |
| Steady users | k6 on small VMs in the US, Tokyo and Frankfurt | Constant background load |
| Global spikes | Grafana Cloud k6 | Bursts from many cities, including Mumbai and Tokyo |
| Uptime | Grafana Synthetic Monitoring | Regular checks from outside |

- **Data:** 1 million fake users and one band followed by all of them, created by a repeatable script.
- **Behaviour:** about 90% reading, 9% liking or following, 1% posting, with a few bands getting most views.
- **Rhythm:** 24 hours squeezed into 1, so Tokyo, India, Europe and the US peak in turn.
- **Method:** k6 arrival-rate mode, so load does not drop when the system slows down.
- **Sign-in:** an internal job creates tokens for fake accounts. It is never reachable from the internet.

Grafana Cloud’s free plan includes 500 k6 user-hours, 100,000 uptime checks and 10,000 metrics, kept for 14 days ([plan](https://grafana.com/signup), [retention](https://grafana.com/pricing/)). Save screenshots after each session.

### Live dashboard

- **Global:** requests per second and p99 by country
- **Services:** rate, errors and latency for each
- **Scaling:** pods running and wanted, nodes
- **Kafka:** messages in, consumer lag, dead letters
- **Data:** cache hit rate, database connections, replica lag
- **AI:** model calls, cost, search latency
- **Releases:** a marker for each deploy

Traces link a slow request to the service that caused it. Alerts go to a phone.

### Experiments

Each one uses a setting or a script on the finished system.

| Experiment | Expected failure | Fix to switch on |
| --- | --- | --- |
| Ramp up traffic on one pod | p99 rises before errors | None; this is the baseline |
| 10x spike with autoscaling | Errors while pods and nodes start | Spare capacity |
| 20 pods, 10 connections each | Postgres runs out of connections | PgBouncer |
| 5 Profile pods over plain gRPC | One pod does all the work | Round-robin balancing |
| Feed without cache or replicas | Database overload | Redis, then replicas |
| Popular cache key expires | Stampede on the database | One refresh at a time, random expiry |
| 10,000 users like one post | Updates queue on one row | Batched counters |
| Celebrity posts to 1M followers | Huge fan-out delay | Hybrid feed limit |
| Very slow email provider | Growing backlog | Timeouts, retries, dead letters |
| Kill a node | Dropped requests | Disruption budgets, graceful shutdown |
| Release during load | Dropped requests | Probes and drain delay |
| Release a deliberately slow version | p99 rises | Canary rolls back |
| Restart `live` with thousands connected | Reconnect storm | Random delay |
| Turn Mumbai on and off | High latency from Asia | Regional reads |
| Turn the US off | Writes fail | Observe and document |

### Game days

A script breaks one random thing at a random time. The cause must be found using only alerts, dashboards, logs and traces, followed by a short incident report.

### How to describe this in interviews

Say the traffic was synthetic, and do not call it production experience. These lines are accurate once the work is done:

- “I split authentication from business identity: one user, many profiles.”
- “REST at the edge, gRPC when a service needs an answer, Kafka when it announces a fact.”
- “The first bottleneck was not where I expected. Here is what I measured and changed.”
- “I ran synthetic global traffic, injected random failures and debugged them from my own telemetry.”
- “I can rebuild the whole platform from code, and I have timed it many times.”

## Cost and sessions

The full two-region system will cost roughly $2–4 an hour, so $300 of credit covers about 75–150 hours, or 25–50 three-hour sessions. These are estimates to check against the billing page after the first session.

Google Cloud gives new customers [$300 for 90 days](https://docs.cloud.google.com/free). The trial cannot be paused, and nothing is charged unless the account is upgraded. AWS credits are already used up, and Azure’s $200 lasts only 30 days. One zonal GKE cluster’s fee is [covered each month](https://cloud.google.com/kubernetes-engine/pricing); the second costs $0.10 an hour.

**Check eligibility first:** the credit is not available to anyone who has paid for Google Cloud, Google Maps Platform or Firebase, or used the trial before.

### What stays and what goes

| Always kept | Only during a session |
| --- | --- |
| Terraform state, images, secrets, DNS, fixed IP | Both GKE clusters and all nodes |
| Postgres primaries, stopped | Running databases and all replicas |
| Media in R2, dashboards in Grafana Cloud | Kafka, Redis, Qdrant, load balancer, traffic VMs |

Three commands run a session: `make cloud-up`, `make traffic` and `make cloud-down`. Qdrant is restored from a snapshot, or rebuilt from Postgres.

### Protection

- **Automatic shutdown every night at 1am,** set up before the first cluster exists.
- Budget alerts at $50, $100 and $200. They warn but do not stop spending.
- After each shutdown, list leftover disks and load balancers. Those created by Kubernetes are not in Terraform’s state.
- Uptime checks are paused with the system, or alerts fire all night.
- Maximum pods and nodes everywhere, and a daily spending limit on model calls.
- Load-test only this system. Never use free “stress test” or “IP stresser” websites.
- Turn the cloud on only with an experiment ready and its expected result written down.

## Build order

Each step is finished in its final form before the next begins. The cloud is not needed until step 13.

1. **Contracts.** gRPC definitions, event schemas, REST APIs, table designs and a short record of each major decision.
2. **Repository and CI.** Monorepo, Docker Compose with Postgres, Redis, Kafka and Qdrant, and all pull request checks.
3. **Shared libraries.** Token checks, outbox, idempotent consumer, gRPC client with deadlines, logging, metrics and tracing.
4. **Auth and Profile.** Google sign-in, all profile types, bands, invites and the admin rules.
5. **Social and media.** Posts, uploads, moderation, follows, likes with batched counters, comments.
6. **Concert and Opportunity.** Line-ups, reminders, auditions, applications, jam posts.
7. **Feed.** Hybrid design with the follower limit, nearby items and country ranking.
8. **Notification and Chat.** Email, SMS and WhatsApp, Web Push, SSE and WebSockets.
9. **Search and News.** Indexing, hybrid search, “posts like this”, news pipeline, and both evaluation sets.
10. **Frontend.** The complete Next.js app with the profile switcher.
11. **Data and traffic tools.** Fake user generator, k6 scenarios, failure scripts.
12. **Infrastructure code.** Terraform for both regions, Helm, Argo CD, scaling rules, dashboards, `make cloud-up` and `make cloud-down`. Tested as far as possible in CI.
13. **Open the Google Cloud account.** Automatic shutdown and budget alerts first, then the parts that are always kept.
14. **Launch.** Staging, then production in both regions.
15. **Experiments, then game days,** with results recorded after each one.

### Finished means

- [ ] A new user can sign in, join a band through an audition and see it in the feed
- [ ] Both regions serve traffic, and one command creates or destroys everything
- [ ] A release under load drops no requests, and a bad release rolls itself back
- [ ] A post by the 1M-follower band reaches feeds without delaying other posts
- [ ] Every experiment has a recorded result, and every game day has an incident report
- [ ] Search and news quality are measured and reported

## Risks, open decisions and exclusions

The largest risk is launching everything at once: the first cloud start-up will probably fail several times, using trial days and credit.

### Risks

| Risk | How it is reduced |
| --- | --- |
| Many failures at first launch | Whole system runs nightly in CI; two weeks of the trial reserved for fixing |
| No scaling results to show until step 15 | k6 runs against Docker Compose from step 4, giving early single-machine numbers |
| Work stops halfway | Each finished service works and is tested on its own |
| Trial vCPU limit is too low | Check the quota on day one; lower the maximums or run one region at a time |
| Credit runs out | Pay for occasional sessions, or run the US region alone |
| SMS and WhatsApp need sender approval | Apply early; the test sender works meanwhile |
| Competes with interview prep and the Movie RAG project | Set a weekly limit for this project |

### Decisions to confirm

Each has a default, so none blocks step 1.

- [x] **Account deletion.** Default: hide profiles at once, delete personal data after 30 days, and apply the “last admin leaves” rule to bands.
- [x] **Reporting content.** Default: users can report posts and profiles, and a simple admin page handles them.
- [x] **Edit and delete messages.** Default: delete only, leaving “message deleted”.
- [x] **Band group chat.** Default: not included; DMs are between two profiles.
- [x] **Two database instances** instead of one. Decided: two (decision 0016).
- [ ] **Model and message providers.** Choose at steps 8 and 9, after comparing current prices.

### Deliberately left out

| Left out | Reason |
| --- | --- |
| Booking, payments, equipment vendors | Not part of this project |
| Subdomains per role | More work and a worse experience for people with several roles |
| GraphQL | One frontend; adds caching and permission work without serving a goal |
| Celery and Pub/Sub | Kafka covers both |
| pgvector and Pinecone | Qdrant is the dedicated vector database |
| Password login | Google sign-in removes password storage and resets |
| Local Kubernetes | Development uses Docker Compose; Kubernetes runs in the cloud |
| Service mesh | gRPC balancing is handled by the client |
| RAG and the AI writing assistant | Users want results to browse; RAG is shown in the Movie RAG project |
| Automatic failover of writes to another region | High complexity; the outage is still tested and documented |
