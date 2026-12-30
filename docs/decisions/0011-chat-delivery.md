# 0011. Chat messages are numbered, saved first, then delivered

Date: 2026-12-30. Status: accepted.

```text
Browser --send--> Chat --1. save, number--> Postgres
                   |---2. acknowledge--> sender
                   |---3. Redis--> the pods holding the recipients' sockets
                   '---4. outbox, Kafka--> Notification, if they are offline
```

**Decision:** each message gets the next number in its conversation while the conversation row is locked. It is acknowledged only after it is saved.

**Why numbers:** Redis can drop a message, and sockets break. The browser sees a jump from 7 to 9, or reconnects with 7 as its last, and asks for everything after 7. Times cannot do this, because two messages can share one and clocks differ between pods.

**Access:** every send is checked with Profile, and each message goes to whoever runs the recipient profile at that moment. When a band's admins change, that user's sockets are also closed.

**Socket lifetime:** a socket ends when the access token that opened it expires, at most 15 minutes. Otherwise a signed-out user could keep one open for hours. Alerts over SSE follow the same rule.

**First messages:** any first message to a profile is a request, and only one is held. Replying accepts it. A decline is not revealed.

**Costs:** messages in one conversation are saved one at a time, which is fine for two sides. Browsers reconnect several times an hour.

**Rejected:** random message IDs sorted by time (gaps cannot be noticed), and delivering before saving (a message could be shown and then lost).
