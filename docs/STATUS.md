# Status

**Current step:** 4, Auth and Profile (see Build order in `PLAN.md`)

**Next action:** Udit reviews both pull requests (Auth first, then Profile, which builds on it) and creates the Google sign-in client. Then plan step 5.

## Done
- 2026-12-30: **step 1, Contracts.** All ten services plus reporting, and decisions 0001 to 0018. Model and message providers are chosen at steps 5, 8 and 9.
- 2026-12-30: **step 2, Repository and CI.** The repository is public, and failing checks block a merge.
- 2026-12-30: **step 3, Shared libraries.** Tested against crashes and outages on real Postgres and Kafka.

## Step 4 checklist
- [x] Migrations, images, and building only changed services
- [x] Auth: sign-in, sessions, deletion, erasure job, bans, fake users
- [ ] One real Google sign-in
- [x] Profile: all four types, bands, requests, blocks, gRPC answers, and reactions to Auth, Social and Opportunity
- [x] First k6 numbers: about 1,000 requests per second from one container. See `MEASUREMENTS.md`.

## Decisions made since the plan
All 2026-12-30:
- **Layout:** `contracts/`, `services/`, `libs/`, `web/`, `tools/`, `deploy/`, `infra/`, `tests/e2e/`, `docs/decisions/`. Each folder is created at its own step. Generated code is not committed. A service's table design becomes its first migration, so there is only one copy.
- **Social, Concert and Opportunity call Profile over gRPC** for permission and block checks, and refuse the write if it fails. The plan listed no way to check. See decision 0005.
- **`auth.events` topic added,** because no service could learn that an account was created or deleted.
- **`media.events` topic added,** because nothing told the owning service that an upload had passed its checks.
- **`follower_counts` table added to Social,** because counting 1M follows on each call is too slow.
- **Google Cloud account opened early,** at step 1 instead of step 13. Nothing has been created in it.
- **Social, Concert and Opportunity read `profile.events`,** so blocks cancel pending jam requests, and hidden or erased profiles disappear there too.
- **`account-erasure-job` added to Auth,** the 19th workload. It runs daily, because nothing in the plan erased accounts after 30 days.
- **`counter-worker` also reads `social.events`,** to keep `follower_counts` in batches.
- **`unavailable_profiles` table added to Social,** so hiding a profile changes one row.
- **`jam_invites` and `pdf_uploads` tables added to Opportunity,** for direct jam invites, and so PDFs are checked before they are attached.
- **`viewer_blocks` table added to Feed,** a copy of blocks used only for display, so nearby items leave out blocked people without a call to the US.
- **Opening a feed may use a slightly old permission check** (`allow_stale`), the only exception to decision 0005.
- **Five tables added to Notification.** Four are copies built from events, so alerts do not depend on other services and a reminder can find a concert's followers. `phone_verifications` confirms a number before SMS or WhatsApp.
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
- **Build order unchanged.**

## Known gaps
- Dead letters can be read but not sent again. No tool does that yet.
- Profile's reaction to audition results is tested with made-up events until Opportunity exists (step 6).

## Waiting for a decision
- Image moderation needs a provider by step 5, but the plan chooses model providers at steps 8 and 9.
