# Every night at 1 in India, whatever was forgotten is switched off. Google's timer calls
# Google's own API, so it needs neither this Mac, nor GitHub, nor a running cluster.
#
# `make cloud-down` is the clean way. This one saves money and nothing else: events that
# are still in Kafka are lost, because its disks go with the cluster.
locals {
  sql      = "https://sqladmin.googleapis.com/v1/projects/${var.project}/instances"
  clusters = "https://container.googleapis.com/v1/projects/${var.project}/locations"

  delete = merge(
    { for name, one in local.regions : "cluster-${name}" => "${local.clusters}/${one.zone}/clusters/${name}" },
    {
      for pair in setproduct(["core", "activity"], keys(local.regions)) :
      "replica-${join("-", pair)}" => "${local.sql}/${join("-", pair)}"
    },
    {
      # The load balancer is paid for by the hour, too.
      "address" = "https://compute.googleapis.com/compute/v1/projects/${var.project}/global/forwardingRules/api"
    },
  )
}

resource "google_service_account" "shutdown" {
  account_id = "nightly-shutdown"
  depends_on = [google_project_service.needed]
}

# It could name the primaries, too. Their deletion protection refuses that.
resource "google_project_iam_custom_role" "shutdown" {
  role_id = "nightlyShutdown"
  title   = "Nightly shutdown"
  permissions = [
    "cloudsql.instances.delete",
    "cloudsql.instances.get",
    "cloudsql.instances.update",
    "compute.globalForwardingRules.delete",
    "compute.globalForwardingRules.get",
    "container.clusters.delete",
    "container.clusters.get",
  ]
  depends_on = [google_project_service.needed]
}

resource "google_project_iam_member" "shutdown" {
  project = var.project
  role    = google_project_iam_custom_role.shutdown.id
  member  = google_service_account.shutdown.member
}

# Twice, because an unfinished change to a cluster makes Google refuse the first time. What
# is already gone answers 404, which is fine. Cloud SQL answers this account 403 instead.
resource "google_cloud_scheduler_job" "delete" {
  for_each  = local.delete
  name      = "nightly-delete-${each.key}"
  region    = local.home.region
  schedule  = "0,30 1 * * *"
  time_zone = "Asia/Kolkata"
  http_target {
    http_method = "DELETE"
    uri         = each.value
    oauth_token {
      service_account_email = google_service_account.shutdown.email
    }
  }
  depends_on = [google_project_iam_member.shutdown]
}

# After the replicas, which need a running primary.
resource "google_cloud_scheduler_job" "stop" {
  for_each  = google_sql_database_instance.primary
  name      = "nightly-stop-${each.key}"
  region    = local.home.region
  schedule  = "15,45 1 * * *"
  time_zone = "Asia/Kolkata"
  http_target {
    http_method = "PATCH"
    uri         = "${local.sql}/${each.key}"
    headers     = { "Content-Type" = "application/json" }
    body        = base64encode(jsonencode({ settings = { activationPolicy = "NEVER" } }))
    oauth_token {
      service_account_email = google_service_account.shutdown.email
    }
  }
  depends_on = [google_project_iam_member.shutdown]
}

# An email at about $50, $100 and $200. It warns, and stops nothing. The free credit is
# left out of the sum: otherwise it would stay silent until the credit is gone.
resource "google_billing_budget" "warn" {
  billing_account = var.billing_account
  display_name    = "Frikkinwave"
  budget_filter {
    projects               = ["projects/${local.number}"]
    calendar_period        = "YEAR"
    credit_types_treatment = "EXCLUDE_ALL_CREDITS"
  }
  amount {
    specified_amount {
      currency_code = var.budget.currency
      units         = var.budget.amount
    }
  }
  dynamic "threshold_rules" {
    for_each = [0.25, 0.5, 1]
    content {
      threshold_percent = threshold_rules.value
    }
  }
  depends_on = [google_project_service.needed]
}
