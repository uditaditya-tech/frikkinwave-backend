# 0039. Releases through Argo CD

Date: 2026-12-31. Status: accepted.

```text
merge --> images --> branch `releases`: staging/ ----> Argo CD --> staging
                                             |
              "Release to production" copies |
                                             v
                                       production/ --> Argo CD --> production, both regions
```

**The cluster pulls, nobody pushes.** Argo CD in each cluster compares it with this repository and makes it equal. GitHub has no way into a cluster, and a new cluster fills itself.

**Which version runs is on a branch of its own,** `releases`, with one folder for each environment: a copy of `deploy/` as it was at that commit, and `release.yaml`, which names that commit and one for each image. It first held only that small file, and the rest came from `main`. Argo CD refuses that, two branches of one repository in one application, which only the first start at Google showed (2027-01-01). One folder is also safer: a merge can no longer change a setting of production before its release. The plan had it on `main`. There, a robot would need the right to pass the protection of `main`, and every release would start the checks again. Its history is the list of releases, and going back is reverting one commit. Starting the workflow "Release to production" is the approval.

**Everything waits for what it needs:** secrets, then Kafka, Redis and Qdrant, then services and gateway together. Migrations run before the new pods. A broken version is retried, and a fix is taken without waiting for that to end.

**`feed-api` changes gradually: 10%, 50%, 100%.** Argo Rollouts asks the cluster's own Prometheus about the new pods alone, every 20 seconds: more than 2% errors, or 1% of requests slower than a second, twice, and all traffic goes back. The others replace one pod after another.

**Pods follow the work, by KEDA:** CPU, messages waiting in Kafka, requests, or open connections. The table in the plan is tested against the files. No file names a number of pods where scaling is on.

**Staging can run alone:** `make cloud-up SIZE=small STAGING=only` is a rehearsal without production. The API's address then answers 503 and never leads to staging. With `STAGING=too`, staging comes first. It has its own databases, Kafka and buckets, and nothing starts if its buckets are production's. The website always talks to production, so staging is tested through its API, with made-up accounts.

**Mumbai runs the same charts with `readOnly`:** Profile, Social, Feed and live alerts, without consumers, jobs, migrations and relays. A test holds that list to the load balancer's.

**Metrics:** each cluster keeps everything for 6 hours, for scaling and going back. About twenty sums, named `kept:`, go to Grafana Cloud through Alloy, with logs and traces. The dashboard is code and uses only those, and a test asks a real Prometheus every query.

**`make cloud-down` loses no event:** it closes the load balancer, waits until the outboxes and Kafka are empty, makes backups, and only then deletes. It ends with a list of what still costs money.

**Kafka's topics are not guarded:** normally each one waits for Strimzi's operator before it can be deleted. With a whole environment the operator goes first, and switching off at Google hung for that reason. The nightly check now removes an environment, too, and looks for disks left behind.

**Seen at Google on 2027-01-01, in staging:** the start, a gradual release, Alloy sending to Grafana Cloud, and CPU numbers for scaling. Not yet: a release that arrives while nobody does anything, more than one pod by scaling, and two regions together.
