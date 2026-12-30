# 0005. Profile answers permission checks, and failure means no

Date: 2026-12-30. Status: accepted.

**Decision:** Chat, Social, Concert and Opportunity ask Profile over gRPC whether a user may act as a profile, on every write. Profile answers from its primary database. If it cannot answer in time, the write is refused with 503.

**Exception:** opening a feed may use a replica or an answer up to 60 seconds old (`allow_stale`). Otherwise every feed opened in Mumbai would wait for the US. A removed admin could see the band's feed for a minute, and could change nothing.

**Why:** Profile owns ownership and band admin data. A removed admin must lose access at once.

**Cost:** if Profile is down, writes in those services stop. Reads continue. Profile therefore runs at least two pods.

**Rejected:**
- Permissions inside the access token: wrong for up to 15 minutes after a removal.
- A copy in each service, kept up to date by events: wrong whenever Kafka lags.
- Falling back to a cached answer: wrong exactly when it matters.
