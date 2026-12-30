# Status

**Current step:** 1, Contracts (see Build order in `PLAN.md`)

**Next action:** write the Social and media contracts. The writing order after that is Concert and Opportunity, Feed, Notification and Chat, Search and News.

## Step 1 checklist
- [x] Monorepo layout
- [ ] gRPC definitions: Profile (done), Social
- [ ] Event envelope (done) and event schemas for every Kafka topic: `profile.events` and `auth.events` done, the rest to do
- [ ] REST API definitions for all services: Profile and Auth done
- [ ] Table designs for all services: shared tables, Profile and Auth done
- [ ] Decision records for the major choices: 0001 to 0006 written. To do: hybrid feed, two database instances, Qdrant, US home region
- [ ] Confirm the open decisions listed at the end of `PLAN.md`

## Done
- 2026-12-30: Profile and Auth contracts approved.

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
- **Build order unchanged,** accepting that the trial and its credit may expire before launch.

## Waiting for a decision
- uv as the package manager (step 2) and Alembic for migrations (by step 4). Neither is in the plan.
