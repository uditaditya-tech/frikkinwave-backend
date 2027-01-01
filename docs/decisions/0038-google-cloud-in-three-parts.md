# 0038. Google Cloud in three parts

Date: 2026-12-31. Status: accepted.

```text
infra/foundation   always there, about $13 a month   network, stopped databases, images,
                                                     secrets, address, nightly shutdown
infra/session      only while it is used             clusters, machines, replicas
infra/edge         after the gateways are running    load balancer
```

**Why three:** a session is destroyed with one command, and that command cannot reach the databases. The load balancer is last, because it points to the gateway's pods, and first to go.

**Two sizes of the same thing.** `small` is the US with one of everything, about $0.45 an hour. `full` adds Mumbai, replicas and machines of their own for Kafka. The free trial allows 24 CPUs, no E2 machines in Mumbai, and cannot be raised, so `full` starts with 18 and can grow to exactly 24. A new cluster starts with one machine of its own, which Google would choose as E2. Mumbai would have refused it, so the type is named.

**The load balancer separates reading from changing.** It knows the method and the path of a request. Changes, search and chat go to the US, and reading goes to the nearest region. The plan had Mumbai's gateway pass changes on. This way they take one step less, and nothing breaks for writers when Mumbai does.

**Of the $13 a month,** more than half is the fixed address: Google charges $0.01 an hour for one that nothing uses. It is worth it, because the DNS records are then entered once. The rest is for disks, backups, images, timers and secrets. The first estimate of $5 had left out the address.

**Every night at 1 in India** Google's own timer deletes clusters, replicas and the load balancer, and stops the databases. It needs no computer of ours. It cannot delete a primary, because those are protected twice.

**No stored keys:**

| Who | Proves itself with | May |
| --- | --- | --- |
| GitHub, only on `main` | a token of GitHub | publish images |
| External Secrets | its account in the cluster | read our secrets |
| Search and News | a statement of Google about the pod, shown to OpenAI | ask models |

The last one answers what decision 0030 left open. The statement names a Google account, not a cluster, so a new cluster is recognised at once.

**Rights of programs in our clusters are made with the session,** not with what always stays. Google knows such programs only once the project has had a cluster, and refuses the rights before that.

**Secrets never pass through Terraform,** because its state keeps a copy of everything. Terraform makes empty boxes, and `scripts/cloud_secrets.py` fills them.

**The databases inside are made by a job in the cluster.** Terraform could make logins, but Google gives those the rights of an administrator. The job is the same in the throwaway cluster, where the admin is no superuser either.

**Backups:** any moment of the last 7 days, plus one before every stop. A stopped database makes none.

**The budget counts what the free credit pays.** Otherwise it would warn only after the $300 are gone.

**Tested without an account:** `terraform test` with a pretended Google. It cannot show limits, permissions or whether Google accepts a value. That is step 13.
