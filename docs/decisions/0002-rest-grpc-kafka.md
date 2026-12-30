# 0002. REST, gRPC and Kafka each have one job

Date: 2026-12-30. Status: accepted.

**Decision:** browsers use REST. A service that needs an answer uses gRPC. A service that announces a fact uses Kafka.

**Why:** a gRPC caller waits, so it depends on the other service being up. A Kafka producer does not wait and does not know its consumers. Choosing by "do I need an answer?" keeps slow or failed consumers away from user requests.

**Cost:** three styles to learn, test and monitor.

**Rejected:** REST between services (no typed contract or built-in deadlines), and events for everything (a permission check cannot wait for eventual consistency).
