# 0037. One chart for every service, tried in a real cluster

Date: 2026-12-31. Status: accepted.

```text
deploy/charts/service      what every service needs (probes, limits, network rules, ...)
      +
deploy/services/feed.yaml  what only Feed needs (20 lines)
      +
deploy/environments/*.yaml what differs between a check, small and full
      =
the files that Kubernetes gets
```

**One chart, eleven short files.** A better probe or network rule is written once. A separate chart for each service would be eleven copies that slowly differ.

**What was made by others keeps its makers' chart:** Strimzi runs Kafka, Envoy Gateway runs the gateway, and Qdrant has its own chart. [deploy/operators.yaml](../../deploy/operators.yaml) and [deploy/qdrant.yaml](../../deploy/qdrant.yaml) name one exact version each. Kafka's topics still come from `contracts/kafka/topics.yaml`.

**Closed by default.** No pod is reached unless a rule allows it, and only the callers that really call may use gRPC. Migrations get the database password and nothing else.

**The gateway also counts.** It reads the token to learn who asks, counts requests per person and per address in Redis, and refuses with our own `rate_limited`. It does not refuse bad tokens: the services do, in a format the website understands. If Redis is down, everybody is let through.

**PgBouncer gets a list of logins** from a Secret. Locally it looks them up in Postgres, which Cloud SQL does not allow.

**How it is tried:** every night GitHub starts all of it in `kind`, a Kubernetes inside Docker, and walks through it as a browser would. A second, smaller cluster tries releases and scaling. That replaces kubeconform from the plan: a real Kubernetes refuses more than a schema does. `make cluster` starts the same thing by hand.

**Why not in every pull request** (changed on 2027-01-01): one machine with 4 processors runs Kubernetes and all of our programs. It failed from overload more often than from a fault, and a check like that teaches people to ignore it. A branch that changes `deploy/` is tried by hand before it is merged: `gh workflow run nightly.yml --ref the-branch`.

**What this cannot show:** Google's load balancer, disks, Cloud SQL and more than one machine. Staging does, in step 13.
