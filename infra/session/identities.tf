# What programs inside our clusters may do at Google. It is here and not in ../foundation,
# because Google knows such programs only once the project has had a cluster.
locals {
  boxes = jsondecode(file("${path.module}/../secrets.json"))
  secrets = toset(concat(
    local.boxes.shared,
    [for pair in setproduct(local.boxes.environments, local.boxes.services) : join("-", pair)],
  ))
}

data "google_project" "this" {
  project_id = var.project
}

# External Secrets reads the secrets, in any of our clusters.
resource "google_secret_manager_secret_iam_member" "external_secrets" {
  for_each  = local.secrets
  secret_id = each.key
  role      = "roles/secretmanager.secretAccessor"
  member = join("/", [
    "principal://iam.googleapis.com/projects/${data.google_project.this.number}",
    "locations/global/workloadIdentityPools/${var.project}.svc.id.goog",
    "subject/ns/platform/sa/external-secrets",
  ])
  depends_on = [module.region]
}

# Search and News may act as the account that OpenAI knows (decision 0038).
resource "google_service_account_iam_member" "models" {
  for_each           = toset(["search", "news"])
  service_account_id = "projects/${var.project}/serviceAccounts/model-caller@${var.project}.iam.gserviceaccount.com"
  role               = "roles/iam.workloadIdentityUser"
  member             = "serviceAccount:${var.project}.svc.id.goog[production/${each.key}]"
  depends_on         = [module.region]
}
