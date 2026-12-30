# 0003. Kafka messages are protobuf, one message type per topic

Date: 2026-12-30. Status: accepted.

**Decision:** each `*.events` topic carries one protobuf message with shared metadata and a `oneof` listing every fact that topic can announce.

**Why:** gRPC already needs protobuf, so `buf breaking` protects both. One type per topic means a consumer always knows how to decode a message, without a schema registry. Facts about the same thing stay in order because they share a topic and key.

**Cost:** messages are not readable without the schema. `outbox_events.type` stores the fact's name to help debugging.

**Consequence:** a consumer that sees no known payload must skip it, because a newer producer may have added a fact.

**Rejected:** JSON (a second schema language and a second compatibility check), and `google.protobuf.Any` (consumers must guess what is inside).
