# Two instances (decision 0016). They are stopped whenever nothing runs: `activation_policy`
# is changed by scripts/cloud.py and the nightly shutdown, not from here.
#
# The databases inside and their logins are made by the job in deploy/charts/data, which
# also does it for the throwaway cluster.
resource "google_sql_database_instance" "primary" {
  for_each         = toset(["core", "activity"])
  name             = each.key
  region           = local.home.region
  database_version = "POSTGRES_18"
  # Two locks: this one stops Terraform, the one below everybody.
  deletion_protection = true

  settings {
    # The default would be Enterprise Plus, at several times the price.
    edition                     = "ENTERPRISE"
    tier                        = var.database_tier
    availability_type           = "ZONAL"
    disk_type                   = "PD_SSD"
    disk_size                   = 10
    disk_autoresize_limit       = 50
    deletion_protection_enabled = true
    retain_backups_on_delete    = true

    location_preference {
      zone = local.home.zone
    }
    ip_configuration {
      ipv4_enabled    = false
      private_network = google_compute_network.main.id
      ssl_mode        = "ENCRYPTED_ONLY"
    }
    # Any moment of the last 7 days can be restored. A stopped database makes no backups,
    # so scripts/cloud.py makes one before it stops them.
    backup_configuration {
      enabled                        = true
      point_in_time_recovery_enabled = true
      transaction_log_retention_days = 7
      start_time                     = "15:00"
      backup_retention_settings {
        retained_backups = 7
      }
    }
    # PgBouncer keeps far below this.
    database_flags {
      name  = "max_connections"
      value = "200"
    }
  }

  lifecycle {
    ignore_changes  = [settings[0].activation_policy, settings[0].disk_size]
    prevent_destroy = true
  }
  depends_on = [google_service_networking_connection.databases]
}
