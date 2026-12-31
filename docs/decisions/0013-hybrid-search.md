# 0013. Search combines filters, meaning and keywords

Date: 2026-12-30. Status: accepted. Decision 0033 changes how strict the filters are.

```text
"metal drummer in Noida"
   --> model --> drums, metal, Noida  (filters)
   --> meaning search  --\
   --> keyword search  ---> merge by rank --> boost near and active --> results
```

**Decision:** a model turns the query into filters. Qdrant then runs a meaning search and a keyword search with those filters, and the two lists are merged by rank.

**Why both searches:** meaning finds "someone who plays percussion" for "drummer", but is poor at exact names. Keywords find a band by name, but miss other wordings.

**Why merge by rank:** the two searches score on different scales, so their scores cannot be added. Their positions can.

**When a model fails or is slow:** the query is matched against the instrument and genre lists and searched by keyword only. The answer says so.

**Rebuilding:** each owning service can send everything it has to the `search.reindex` topic. Search never reads another service's tables, and replaying normal events would make Feed and Notification act again.

**Near** means the same city, then the same country, as in the feed. Musicians have no exact position.

**Costs:** results lag changes by a second or so, and each new query costs a model call. Understood queries are cached for a day.

**Measured by:** about 50 labelled queries, comparing recall@10 for keyword only, meaning only and hybrid.
