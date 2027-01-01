# What costs money by the hour. `make cloud-up` creates it, `make cloud-down` destroys it.
locals {
  places = jsondecode(file("${path.module}/../regions.json"))

  # The free trial allows 24 CPUs in all, 8 machines with an address, and in Mumbai none of
  # the cheaper E2 machines. small takes 8 to 12 CPUs, and full takes 18 to 24: nothing can
  # ask for more than the trial has, or a region could take what the other one needs.
  sizes = {
    small = {
      us = {
        general = { machine = "e2-standard-4", min = 2, max = 3 }
      }
    }
    full = {
      us = {
        general = { machine = "e2-standard-4", min = 2, max = 3 }
        # Kafka, Redis and Qdrant, away from everything that comes and goes.
        stateful = { machine = "e2-standard-2", min = 3, max = 3, only_for = "data" }
        # Kafka's consumers can be interrupted at any time, so they take the machines that
        # Google may take back.
        workers = { machine = "e2-standard-2", min = 0, max = 1, spot = true, only_for = "workers" }
      }
      mumbai = {
        general = { machine = "n2-standard-4", min = 1, max = 1 }
      }
    }
  }
  regions = local.sizes[var.size]
  copies  = var.size == "full" ? setproduct(["core", "activity"], keys(local.regions)) : []
}

data "google_compute_network" "main" {
  name = "frikkinwave"
}

data "google_service_account" "nodes" {
  account_id = "cluster-nodes"
}

module "region" {
  source       = "../modules/region"
  for_each     = local.regions
  name         = each.key
  project      = var.project
  network      = data.google_compute_network.main.id
  node_account = data.google_service_account.nodes.email
  place        = local.places[each.key]
  pools        = each.value
}

# Google's load balancer talks to the gateway's pods directly, and only it may.
resource "google_compute_firewall" "load_balancer" {
  name          = "load-balancer"
  network       = data.google_compute_network.main.id
  source_ranges = ["35.191.0.0/16", "130.211.0.0/22"]
  target_tags   = ["frikkinwave-nodes"]
  allow {
    protocol = "tcp"
    ports    = ["10080"]
  }
}

# Copies of the databases for reading (decision 0017). Named core-us, core-mumbai, ...
resource "google_sql_database_instance" "replica" {
  for_each             = { for pair in local.copies : join("-", pair) => { of = pair[0], in = pair[1] } }
  name                 = each.key
  region               = local.places[each.value.in].region
  database_version     = "POSTGRES_18"
  master_instance_name = each.value.of
  deletion_protection  = false
  settings {
    edition               = "ENTERPRISE"
    tier                  = var.database_tier
    availability_type     = "ZONAL"
    disk_type             = "PD_SSD"
    disk_autoresize_limit = 50
    location_preference {
      zone = local.places[each.value.in].zone
    }
    ip_configuration {
      ipv4_enabled    = false
      private_network = data.google_compute_network.main.id
      ssl_mode        = "ENCRYPTED_ONLY"
    }
    # Must not be below that of the primary.
    database_flags {
      name  = "max_connections"
      value = "200"
    }
  }
  lifecycle {
    ignore_changes = [settings[0].disk_size]
  }
}

# Mumbai needs two things from the US: the Redis that carries live alerts, and the keys
# that prove a token. Fixed private addresses, so that its settings can name them.
resource "google_compute_address" "inside" {
  for_each     = length(local.regions) > 1 ? toset(["redis-live", "auth"]) : []
  name         = each.key
  region       = local.places["us"].region
  subnetwork   = module.region["us"].subnetwork
  address_type = "INTERNAL"
}

output "regions" {
  value = { for name in keys(local.regions) : name => local.places[name].zone }
}

output "replicas" {
  value = { for name, one in google_sql_database_instance.replica : name => one.private_ip_address }
}

output "inside" {
  value = { for name, one in google_compute_address.inside : name => one.address }
}
