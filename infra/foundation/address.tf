# The address and the certificates never change, so the DNS records are entered once.
resource "google_compute_global_address" "api" {
  name       = "api"
  depends_on = [google_project_service.needed]
}

locals {
  hosts = { production = var.api_host, staging = var.staging_host }
}

# Google makes and renews the certificates. A DNS record proves that the name is ours, so
# this works before the API can be reached.
resource "google_certificate_manager_dns_authorization" "api" {
  for_each   = local.hosts
  name       = each.key
  domain     = each.value
  depends_on = [google_project_service.needed]
}

resource "google_certificate_manager_certificate" "api" {
  for_each = local.hosts
  name     = each.key
  managed {
    domains            = [each.value]
    dns_authorizations = [google_certificate_manager_dns_authorization.api[each.key].id]
  }
}

resource "google_certificate_manager_certificate_map" "api" {
  name       = "api"
  depends_on = [google_project_service.needed]
}

resource "google_certificate_manager_certificate_map_entry" "api" {
  for_each     = local.hosts
  name         = each.key
  map          = google_certificate_manager_certificate_map.api.name
  hostname     = each.value
  certificates = [google_certificate_manager_certificate.api[each.key].id]
}
