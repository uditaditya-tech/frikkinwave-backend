output "dns_records" {
  description = "To enter once at the DNS provider."
  value = concat(
    [for host in values(local.hosts) : { type = "A", name = host, value = google_compute_global_address.api.address }],
    [
      for one in google_certificate_manager_dns_authorization.api : {
        type  = one.dns_resource_record[0].type
        name  = one.dns_resource_record[0].name
        value = one.dns_resource_record[0].data
      }
    ],
  )
}

output "images" {
  value = "${google_artifact_registry_repository.images.location}-docker.pkg.dev/${var.project}/${google_artifact_registry_repository.images.name}"
}

output "databases" {
  value = { for name, one in google_sql_database_instance.primary : name => one.private_ip_address }
}

output "github_identity_provider" {
  value = google_iam_workload_identity_pool_provider.github.name
}

output "models_identity" {
  description = "sub is what OpenAI has to be told."
  value       = { email = google_service_account.models.email, sub = google_service_account.models.unique_id }
}
