# Status

**Current step:** 1, Contracts (see Build order in `PLAN.md`)

**Next action:** write the reporting contracts, the last part of step 1.

## Step 1 checklist
- [x] Monorepo layout
- [x] gRPC definitions: Profile, Social
- [x] Event envelope and event schemas for every Kafka topic
- [x] REST API definitions for all services. News has none
- [x] Table designs for all services, and the Qdrant collection
- [x] Decision records for the major choices: 0001 to 0017
- [ ] Confirm the open decisions listed at the end of `PLAN.md`: only reporting content is left. Providers wait for steps 5, 8 and 9

## Done
- 2026-12-30: contracts approved for all ten services.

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
- **Reporting content will be built,** with an admin page and bans.
- **Build order unchanged,** accepting that the trial and its credit may expire before launch.

## Waiting for a decision
- Image moderation needs a provider by step 5, but the plan chooses model providers at steps 8 and 9.
- uv as the package manager (step 2) and Alembic for migrations (by step 4). Neither is in the plan.
