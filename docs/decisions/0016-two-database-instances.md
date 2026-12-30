# 0016. Two Postgres instances

Date: 2026-12-30. Status: accepted.

**Decision:** Auth, Profile, Social, Concert, Opportunity and News share the core instance. Feed, Chat and Notification share the activity instance. Each service has its own database inside.

**Why:** the activity services write far more. One fan-out can add a million rows, and on a shared instance that would slow down sign-in and profiles.

**Cost:** two instances and four replicas to pay for while a session runs.

**Rejected:** one instance (moving busy tables later is a risky migration), and one per service (nine instances is far too expensive).
