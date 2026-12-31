# Only the empty boxes. scripts/cloud_secrets.py fills them, so that no password is ever in
# Terraform's state. Each holds all entries of one service, as JSON.
locals {
  secrets = toset(concat(
    ["databases-admin", "grafana"],
    [
      for pair in setproduct(
        ["production", "staging"],
        [
          "auth", "chat", "concert", "feed", "media-worker", "news", "notification",
          "opportunity", "profile", "search", "social",
        ],
      ) : join("-", pair)
    ],
  ))
}

resource "google_secret_manager_secret" "service" {
  for_each  = local.secrets
  secret_id = each.key
  replication {
    auto {}
  }
  depends_on = [google_project_service.needed]
}

# External Secrets reads them, in any of our clusters. The name of its account is the same
# in a cluster that was deleted and created again, so nothing has to be set up twice.
resource "google_secret_manager_secret_iam_member" "external_secrets" {
  for_each  = google_secret_manager_secret.service
  secret_id = each.value.id
  role      = "roles/secretmanager.secretAccessor"
  member    = "${local.in_clusters}/subject/ns/platform/sa/external-secrets"
}
