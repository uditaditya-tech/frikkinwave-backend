# 0029. Chat in practice

Date: 2026-12-30. Status: accepted. Adds to decision 0011.

```text
send --> ask Profile --> lock, number, save --> ack --> Redis --> both sides' sockets
         may I? blocked?                                 |
         who reads it?                                   '--> lost? the browser comes back
```

**A message may miss a browser, but is never lost.** Redis keeps nothing. When a pod's connection to Redis breaks, all its sockets are closed with 1001 once Redis is back. Each browser reconnects and asks for everything after the last number it has. If only a single message is lost, the browser notices the gap at the next one, and the alert for the conversation still arrives.

**The ack comes before the delivery,** so a slow Redis does not slow down the sender.

**First listen, then open.** A socket is opened only once Redis has confirmed that it listens. Otherwise a message could slip in between what the browser fetches and what it hears.

**A removed admin loses access at once,** even with a chat open. Every read and every message asks Profile, and messages go only to those who run the profile at that moment. Closing their socket (4403) only tells their browser.

**Who is online** is what Redis already knows: whether anybody listens on that person's channel. Shown only once a conversation is accepted.

**Limits:** 30 messages a minute and 20 new people a day for each person, counted in Postgres in the same transaction as the message. A refused message or a retry is not counted. The minute starts with a person's first message, so 60 can fall close together at its edge.

**Alerts:** reading clears one only when everything is read. Answering counts as reading. Accepting by answering is not announced separately, because the message says it.

**A deleted profile's text is blanked.** `deleted_profiles` stops a message that was allowed a moment before.

**Privacy:** the text is only in Chat's database, and passes through Redis without being stored. At DEBUG, the web server would write every frame to the log, so that level is switched off for it in `HttpServer`.

**Costs:** each message asks Profile three questions at once. If Profile is down, nobody can write or read.
