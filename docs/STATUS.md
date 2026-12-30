# Status

**Current step:** 2, Repository and CI (see Build order in `PLAN.md`)

**Next action:** Udit reviews and merges the step 2 pull request, and decides whether the repository goes public. Then plan step 3, Shared libraries.

## Done
- 2026-12-30: **step 1, Contracts.** All ten services plus reporting, and decisions 0001 to 0018. Model and message providers are chosen at steps 5, 8 and 9.

## Step 2 checklist
- [x] Python workspace with uv, Ruff and mypy
- [x] `make up` starts Postgres, PgBouncer, Redis, Kafka and Qdrant
- [x] Contract tests on real containers
- [x] Pull request checks and a nightly run
- [ ] Failing checks block a merge. GitHub allows this only if the repository is public or on a paid plan

## Decisions made since the plan
All 2026-12-30:
- **Layout:** `contracts/`, `services/`, `libs/`, `web/`, `tools/`, `deploy/`, `infra/`, `tests/e2e/`, `docs/decisions/`. Each folder is created at its own step. Generated code is not committed. A service's table design becomes its first migration, so there is only one copy.
- **Social, Concert and Opportunity call Profile over gRPC** for permission and block checks, and refuse the write if it fails. The plan listed no way to check. See decision 0005.
- **`auth.events` topic added,** because no service could learn that an account was created or deleted.
- **`media.events` topic added,** because nothing told the owning service that an upload had passed its checks.
- **`follower_counts` table added to Social,** because counting 1M follows on each call is too slow.
- **Google Cloud account opened early,** at step 1 instead of step 13. The `gcloud` configuration is named `frikkinwave`. Nothing has been created in the account. If the 90-day trial began that day, it ends around 2027-03-30; confirm the exact date on the Billing page.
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
- **Build order unchanged,** accepting that the trial and its credit may expire before launch.

## Waiting for a decision
- Image moderation needs a provider by step 5, but the plan chooses model providers at steps 8 and 9.
- Alembic for migrations, by step 4. It is not in the plan.
