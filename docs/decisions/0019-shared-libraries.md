# 0019. How shared code handles failure

Date: 2026-12-30. Status: accepted.

**Decision:** one package, `libs/service`, holds the technical code every service uses. `libs/contracts` is generated from the protobuf files and never committed. Both hold no business rules and no database models.

**When handling an event fails**

| Cause | What happens |
| --- | --- |
| The system is down (database, Kafka, another service) | The consumer waits, for as long as it takes |
| The event itself fails | After 5 attempts it moves to `<topic>.<consumer>.dlq`, and later events continue |
| The event holds a fact this version does not know | It is skipped, because a newer service sent it |

Without the first row, a short database outage would move thousands of good events to the dead letters.

**Order:** a database lock lets one relay publish at a time. Kafka messages in a batch succeed or are given up together, so one cannot overtake another. An event that goes to the dead letters does lose its place, so a consumer holding a copy must compare `aggregate_version`.

**Clean-up:** published outbox rows are deleted after 7 days, and the record of handled events after 14. The second must stay longer than any topic's retention, or an old event could take effect twice.

**gRPC:** every call must state a deadline and what to do on failure, either a fallback or a refusal. There are no defaults, so neither can be forgotten.

**Logs:** only fields on an approved list are written. Error text is left out, because Postgres quotes the row that failed.

**Packages:** `psycopg` with plain SQL, because the designs depend on exact locks and statements. `confluent-kafka` and `PyJWT`.

**Costs:** a change to `libs/service` affects every service. Leaving out error text makes some problems slower to diagnose.

**Rejected:** several small libraries (nearly every service needs all of them), and an ORM (it hides the SQL that the race tests prove).
