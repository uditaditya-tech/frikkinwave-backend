# 0004. Events go through an outbox table

Date: 2026-12-30. Status: accepted.

**Decision:** a change and its event are written to Postgres in one transaction. `outbox-relay` publishes the row to Kafka afterwards.

**Why:** Postgres and Kafka cannot commit together. Publishing directly either loses the event (crash after the commit) or announces something that never happened (rollback after publishing).

**Consequence:** delivery is at least once, so every consumer must ignore repeats.

**Ordering:** the relay uses an identity column, not `created_at`. `now()` is the time a transaction began, so one that waited for a lock can look older than the one it waited for. Order is guaranteed per key only, and only because the writer holds the aggregate's row lock.

**Rejected:** change data capture with Debezium. It is another system to run, and it is not in the plan.
