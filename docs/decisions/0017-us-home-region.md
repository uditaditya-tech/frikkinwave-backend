# 0017. The US takes every write, and Mumbai serves reads

Date: 2026-12-30. Status: accepted.

**Decision:** primaries, Kafka and workers run only in the US. Mumbai has read replicas, a cache, and the services that mostly read: profile, social, feed and live.

**Why:** one place for writes means no conflicting changes to resolve. Testing happens from India, so the gain from switching Mumbai on can be felt and measured.

**Replica lag:** a person who just changed something reads from the primary for a few seconds. A live hint carries the notification's number, so the primary answers if the replica does not have it yet.

**Costs:** writes, search and chat from Asia cross the ocean. If the US fails, writes stop, and nothing is promoted automatically.

**Rejected:** writing in both regions. Two admins could change one band in two places, and the rules that rely on row locks would no longer hold.
