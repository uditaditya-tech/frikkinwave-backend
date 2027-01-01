# Only the empty boxes. scripts/cloud_secrets.py fills them, so that no password is ever in
# Terraform's state. Each holds all entries of one service, as JSON.
locals {
  boxes = jsondecode(file("${path.module}/../secrets.json"))
  secrets = toset(concat(
    local.boxes.shared,
    [for pair in setproduct(local.boxes.environments, local.boxes.services) : join("-", pair)],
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
