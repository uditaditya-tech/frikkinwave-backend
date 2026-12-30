# Status

**Current step:** 1, Contracts (see Build order in `PLAN.md`)

**Next action:** Udit reviews Profile's contracts. After approval, write Auth's contracts. The writing order after that is Social and media, Concert and Opportunity, Feed, Notification and Chat, Search and News.

## Step 1 checklist
- [x] Monorepo layout
- [ ] gRPC definitions: Profile (in review), Social
- [ ] Event envelope (in review) and event schemas for every Kafka topic: `profile.events` in review, the rest to do
- [ ] REST API definitions for all services: Profile in review
- [ ] Table designs for all services: shared tables and Profile in review
- [ ] Decision records for the major choices: 0001 to 0005 written. To do: hybrid feed, two database instances, Qdrant, US home region, token design
- [ ] Confirm the open decisions listed at the end of `PLAN.md`

## Done
Nothing finished yet.

## Decisions made since the plan
All 2026-12-30:
- **Layout:** `contracts/`, `services/`, `libs/`, `web/`, `tools/`, `deploy/`, `infra/`, `tests/e2e/`, `docs/decisions/`. Each folder is created at its own step. Generated code is not committed. A service's table design becomes its first migration, so there is only one copy.
- **Social, Concert and Opportunity call Profile over gRPC** for permission and block checks, and refuse the write if it fails. The plan listed no way to check. See decision 0005.
- **`auth.events` topic added,** because no service could learn that an account was created or deleted.
- **`media.events` topic added,** because nothing told the owning service that an upload had passed its checks.
- **`follower_counts` table added to Social,** because counting 1M follows on each call is too slow.

## Waiting for a decision
- Should Opportunity, Social and Concert also read `profile.events`? Blocking someone must cancel pending jam requests, and a hidden profile must disappear from these services.
- uv as the package manager (step 2) and Alembic for migrations (by step 4). Neither is in the plan.
