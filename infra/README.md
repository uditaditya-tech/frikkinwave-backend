# Google Cloud

| Folder | What | When |
| --- | --- | --- |
| [foundation](foundation/) | Network, databases, images, secrets, address, nightly shutdown, budget | Always |
| [session](session/) | Clusters, machines, replicas | From `cloud-up` to `cloud-down` |
| [edge](edge/) | Load balancer | Last to come, first to go |
| [modules/region](modules/region/) | One region | Used by `session` for each entry it needs of [regions.json](regions.json) |

[Decision 0038](../docs/decisions/0038-google-cloud-in-three-parts.md) says why. `make infra` checks all of it without an account.

The project and the billing account are not in Git. They are given as `TF_VAR_project` and `TF_VAR_billing_account`.

## The first time (step 13)

1. The bucket for Terraform's state. It keeps old versions, so a broken state can be taken back.

   ```bash
   gcloud --configuration frikkinwave storage buckets create "gs://$TF_VAR_project-terraform" --location us-central1 --uniform-bucket-level-access --public-access-prevention
   ```

   ```bash
   gcloud --configuration frikkinwave storage buckets update "gs://$TF_VAR_project-terraform" --versioning
   ```

   Terraform reads the project through one service that has to be on before its first plan:

   ```bash
   gcloud --configuration frikkinwave services enable cloudresourcemanager.googleapis.com
   ```

2. Terraform uses the login of that `gcloud` configuration, for an hour at a time:

   ```bash
   export GOOGLE_OAUTH_ACCESS_TOKEN="$(gcloud --configuration frikkinwave auth print-access-token)"
   ```

3. In `foundation`: `terraform init -backend-config="bucket=$TF_VAR_project-terraform"`, then `plan`, read it, `apply`. The first time in two goes, so that the off switch is there before anything that costs money: with `-target=google_billing_budget.warn -target=google_cloud_scheduler_job.delete`, and then without. The databases start switched on. Start the timers `nightly-stop-core` and `nightly-stop-activity` by hand once: that proves them, and stops the databases.
4. Enter the records from `terraform output dns_records` at the DNS provider. They never change.
5. `uv run python -m scripts.cloud_secrets production`. It asks for the keys of others and makes the rest.
6. At OpenAI, add Google as an identity provider with the `sub` from `terraform output models_identity`.
7. At GitHub, what `.github/workflows/publish.yml` needs. The first two are no keys, but they name our project, and a secret is hidden in the public logs. The last one switches it on:

   ```bash
   gh secret set GOOGLE_IDENTITY_PROVIDER --body "$(terraform output -raw github_identity_provider)"
   ```

   ```bash
   gh secret set GOOGLE_IMAGES --body "$(terraform output -raw images)"
   ```

   ```bash
   gh variable set PUBLISH_IMAGES --body yes
   ```

8. Start the workflow "Publish" once, for every image, and then "Release to production".
9. Copy `deploy/cloud.example.yaml` to `.secrets/cloud.yaml` and fill it in.

## Every time (step 14)

`kubectl` needs Google's login helper, once on each computer:

```bash
gcloud components install gke-gcloud-auth-plugin
```

```bash
make cloud-up SIZE=small STAGING=only
```

```bash
make cloud-up SIZE=small
```

```bash
make demo WHERE=production
```

```bash
make cloud-down
```

The first is a rehearsal without production. The third fills the live site with made-up people. `cloud-up` and `cloud-down` show Terraform's plan and wait for a "yes". Each can be started again if it stopped halfway. Argo CD's own website, while a cluster is on:

```bash
KUBECONFIG=.secrets/kubeconfig-us kubectl -n argocd port-forward svc/argocd-server 8080:80
```
