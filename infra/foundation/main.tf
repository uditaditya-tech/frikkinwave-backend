# What always stays: about $13 a month for an address, two disks, their backups, images,
# timers and some secrets, while nothing runs. The rest, paid by the hour, is in ../session
# and ../edge.
locals {
  regions = jsondecode(file("${path.module}/../regions.json"))
  home    = one([for name, region in local.regions : region if region.home])
}

data "google_project" "this" {
  project_id = var.project
}

resource "google_project_service" "needed" {
  for_each = toset([
    "artifactregistry.googleapis.com",
    "billingbudgets.googleapis.com",
    "certificatemanager.googleapis.com",
    "cloudresourcemanager.googleapis.com",
    "cloudscheduler.googleapis.com",
    "compute.googleapis.com",
    "container.googleapis.com",
    "iam.googleapis.com",
    "iamcredentials.googleapis.com",
    "secretmanager.googleapis.com",
    "servicenetworking.googleapis.com",
    "sqladmin.googleapis.com",
    "sts.googleapis.com",
  ])
  service            = each.key
  disable_on_destroy = false
}

# One private network over all regions.
resource "google_compute_network" "main" {
  name                    = "frikkinwave"
  auto_create_subnetworks = false
  routing_mode            = "GLOBAL"
  depends_on              = [google_project_service.needed]
}

# Where Google puts the databases. They have no public address.
resource "google_compute_global_address" "databases" {
  name          = "databases"
  purpose       = "VPC_PEERING"
  address_type  = "INTERNAL"
  address       = "10.100.0.0"
  prefix_length = 16
  network       = google_compute_network.main.id
}

resource "google_service_networking_connection" "databases" {
  network                 = google_compute_network.main.id
  service                 = "servicenetworking.googleapis.com"
  reserved_peering_ranges = [google_compute_global_address.databases.name]
}

# One image per service, named by commit.
resource "google_artifact_registry_repository" "images" {
  repository_id = "frikkinwave"
  location      = local.home.region
  format        = "DOCKER"
  docker_config {
    # A name can never point to another image later.
    immutable_tags = true
  }
  # Storage is paid for. Going back further than ten versions is never needed.
  cleanup_policies {
    id     = "keep-ten"
    action = "KEEP"
    most_recent_versions {
      keep_count = 10
    }
  }
  cleanup_policies {
    id     = "delete-old"
    action = "DELETE"
    condition {
      older_than = "604800s"
    }
  }
  depends_on = [google_project_service.needed]
}
