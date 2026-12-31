# 0036. One address for all APIs, and names for IDs

Date: 2026-12-31. Status: accepted.

```text
website (localhost:3000) --> gateway (localhost:18000) --> /v1/feed      --> feed-api
                                                       --> /v1/profiles  --> profile
                                                       --> ...
```

**One address:** `make up` also starts Envoy, the same program that will be the gateway in the cloud. The website knows one address, and cookies belong to it. Envoy also says which website may call: only `WEB_URL`. Its list of paths is held to the contracts by a test, so a new endpoint cannot be forgotten.

**Differences to the cloud:** Envoy Gateway will also check tokens and limit how often somebody may ask. Locally, only the services check tokens, as they always do. That comes in step 12.

**It writes no access log,** because addresses hold what people search for.

**Names for IDs:** posts, comments, applications and jam invites return only the author's ID. `GET /v1/profiles?id=...&id=...` returns names and pictures of up to 100 at once. A page with 30 comments needs two requests instead of 31.

**Why not put the name into each answer:** every service would need Profile for every read, or a copy of all names. The browser already knows most of them.
