# Who may do what, without a single stored key.
locals {
  number      = data.google_project.this.number
  pools       = "principal://iam.googleapis.com/projects/${local.number}/locations/global/workloadIdentityPools"
  in_clusters = "${local.pools}/${var.project}.svc.id.goog"
}

# GitHub proves with a token of its own which repository and branch is running.
resource "google_iam_workload_identity_pool" "github" {
  workload_identity_pool_id = "github"
  depends_on                = [google_project_service.needed]
}

resource "google_iam_workload_identity_pool_provider" "github" {
  workload_identity_pool_id          = google_iam_workload_identity_pool.github.workload_identity_pool_id
  workload_identity_pool_provider_id = "actions"
  attribute_mapping = {
    "google.subject"       = "assertion.sub"
    "attribute.repository" = "assertion.repository"
  }
  # Pull requests, also those of strangers, and other branches get nothing.
  attribute_condition = "assertion.repository == '${var.repository}' && assertion.ref == 'refs/heads/main'"
  oidc {
    issuer_uri = "https://token.actions.githubusercontent.com"
  }
}

resource "google_artifact_registry_repository_iam_member" "github" {
  repository = google_artifact_registry_repository.images.name
  location   = google_artifact_registry_repository.images.location
  role       = "roles/artifactregistry.writer"
  member = join("", [
    replace(local.pools, "principal://", "principalSet://"),
    "/${google_iam_workload_identity_pool.github.workload_identity_pool_id}",
    "/attribute.repository/${var.repository}",
  ])
}

# The machines of the clusters. They report on themselves and fetch our images.
resource "google_service_account" "nodes" {
  account_id = "cluster-nodes"
  depends_on = [google_project_service.needed]
}

resource "google_project_iam_member" "nodes" {
  project = var.project
  role    = "roles/container.defaultNodeServiceAccount"
  member  = google_service_account.nodes.member
}

resource "google_artifact_registry_repository_iam_member" "nodes" {
  repository = google_artifact_registry_repository.images.name
  location   = google_artifact_registry_repository.images.location
  role       = "roles/artifactregistry.reader"
  member     = google_service_account.nodes.member
}

# Search and News show this account to OpenAI instead of a key (decision 0038). It may do
# nothing at Google.
resource "google_service_account" "models" {
  account_id = "model-caller"
  depends_on = [google_project_service.needed]
}

resource "google_service_account_iam_member" "models" {
  for_each           = toset(["search", "news"])
  service_account_id = google_service_account.models.name
  role               = "roles/iam.workloadIdentityUser"
  member             = "serviceAccount:${var.project}.svc.id.goog[production/${each.key}]"
}
