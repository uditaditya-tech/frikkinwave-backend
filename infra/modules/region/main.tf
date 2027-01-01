# One region: its part of the network and its cluster. A new region is a new entry in
# regions.json, and nothing here changes.
terraform {
  required_providers {
    google = { source = "hashicorp/google" }
  }
}

variable "name" { type = string }
variable "project" { type = string }
variable "network" { type = string }
variable "node_account" { type = string }

variable "place" {
  type = object({
    region   = string
    zone     = string
    nodes    = string
    pods     = string
    services = string
  })
}

variable "pools" {
  description = "Groups of equal machines. only_for keeps everything else away from them."
  type = map(object({
    machine  = string
    min      = number
    max      = number
    spot     = optional(bool, false)
    only_for = optional(string)
  }))
}

resource "google_compute_subnetwork" "nodes" {
  name                     = var.name
  region                   = var.place.region
  network                  = var.network
  ip_cidr_range            = var.place.nodes
  private_ip_google_access = true
  secondary_ip_range {
    range_name    = "pods"
    ip_cidr_range = var.place.pods
  }
  secondary_ip_range {
    range_name    = "services"
    ip_cidr_range = var.place.services
  }
}

# The machines have no public address. This is their way out, to R2, Google and OpenAI.
resource "google_compute_router" "out" {
  name    = var.name
  region  = var.place.region
  network = var.network
}

resource "google_compute_router_nat" "out" {
  name                               = var.name
  router                             = google_compute_router.out.name
  region                             = var.place.region
  nat_ip_allocate_option             = "AUTO_ONLY"
  source_subnetwork_ip_ranges_to_nat = "ALL_SUBNETWORKS_ALL_IP_RANGES"
}

# A list of allowed addresses is for the control plane's own address, which is off here.
#trivy:ignore:GCP-0061
resource "google_container_cluster" "this" {
  name       = var.name
  location   = var.place.zone
  network    = var.network
  subnetwork = google_compute_subnetwork.nodes.id
  # Made for a session, and deleted after it. Nothing in it is the only copy.
  deletion_protection = false

  # The pools below replace the one that Google starts with.
  remove_default_node_pool = true
  initial_node_count       = 1
  node_config {
    # Google would take an E2 machine, and the trial has none in Mumbai.
    machine_type    = var.pools["general"].machine
    disk_size_gb    = 20
    service_account = var.node_account
    shielded_instance_config {
      enable_secure_boot = true
    }
  }

  release_channel {
    channel = "REGULAR"
  }
  ip_allocation_policy {
    cluster_secondary_range_name  = "pods"
    services_secondary_range_name = "services"
  }
  # Without it, the network rules in the charts would be ignored.
  datapath_provider = "ADVANCED_DATAPATH"
  private_cluster_config {
    enable_private_nodes = true
  }
  # kubectl comes in through a name that lets nobody through without a Google account of
  # this project. The addresses of the control plane are switched off.
  control_plane_endpoints_config {
    dns_endpoint_config {
      allow_external_traffic = true
    }
    ip_endpoints_config {
      enabled = false
    }
  }
  master_auth {
    client_certificate_config {
      issue_client_certificate = false
    }
  }
  # Pods can act as a Google account without a key.
  workload_identity_config {
    workload_pool = "${var.project}.svc.id.goog"
  }
  # Our own metrics and logs go to Grafana Cloud. Google keeps only those of the cluster
  # itself, because it charges for more.
  logging_config {
    enable_components = ["SYSTEM_COMPONENTS"]
  }
  monitoring_config {
    enable_components = ["SYSTEM_COMPONENTS"]
    managed_prometheus {
      enabled = false
    }
  }

  # Only for the first pool, which is gone. Google then shows another pool's settings here,
  # and a second `make cloud-up` would "correct" those, and take the firewall's tag away.
  lifecycle {
    ignore_changes = [node_config]
  }
}

resource "google_container_node_pool" "this" {
  for_each           = var.pools
  name               = each.key
  cluster            = google_container_cluster.this.id
  initial_node_count = each.value.min
  autoscaling {
    total_min_node_count = each.value.min
    total_max_node_count = each.value.max
    # Take a cheap machine wherever there is one, for those that can be taken away.
    location_policy = each.value.spot ? "ANY" : "BALANCED"
  }
  management {
    auto_repair  = true
    auto_upgrade = true
  }
  node_config {
    machine_type    = each.value.machine
    spot            = each.value.spot
    disk_size_gb    = 40
    disk_type       = "pd-balanced"
    service_account = var.node_account
    oauth_scopes    = ["https://www.googleapis.com/auth/cloud-platform"]
    tags            = ["frikkinwave-nodes"]
    labels          = { pool = each.key }
    dynamic "taint" {
      for_each = each.value.only_for == null ? [] : [each.value.only_for]
      content {
        key    = "only-for"
        value  = taint.value
        effect = "NO_SCHEDULE"
      }
    }
    workload_metadata_config {
      mode = "GKE_METADATA"
    }
    shielded_instance_config {
      enable_secure_boot = true
    }
  }
  lifecycle {
    ignore_changes = [initial_node_count]
  }
}

output "subnetwork" {
  value = google_compute_subnetwork.nodes.id
}

output "first_machine" {
  description = "What the cluster starts with, until its own pools are there."
  value       = google_container_cluster.this.node_config[0].machine_type
}
