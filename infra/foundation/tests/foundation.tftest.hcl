# Google is pretended, so this needs no account and creates nothing.
mock_provider "google" {
  mock_data "google_project" {
    defaults = { number = "1234" }
  }
}

variables {
  project         = "a-project"
  billing_account = "AAAAAA-BBBBBB-CCCCCC"
}

run "databases_are_private_and_hard_to_lose" {
  command = plan
  assert {
    condition     = toset(keys(google_sql_database_instance.primary)) == toset(["core", "activity"])
    error_message = "Two instances (decision 0016)."
  }
  assert {
    condition = alltrue([
      for one in google_sql_database_instance.primary :
      one.deletion_protection && one.settings[0].deletion_protection_enabled
      && !one.settings[0].ip_configuration[0].ipv4_enabled
      && one.settings[0].backup_configuration[0].point_in_time_recovery_enabled
      && one.settings[0].edition == "ENTERPRISE"
    ])
    error_message = "A primary is protected, private, backed up, and not Enterprise Plus."
  }
}

run "only_our_main_branch_publishes_images" {
  command = plan
  assert {
    condition = (
      google_iam_workload_identity_pool_provider.github.attribute_condition
      == "assertion.repository == 'uditaditya-tech/frikkinwave-backend' && assertion.ref == 'refs/heads/main'"
    )
    error_message = "Nobody else may."
  }
  assert {
    condition     = google_artifact_registry_repository_iam_member.github.role == "roles/artifactregistry.writer"
    error_message = "And it may do nothing more."
  }
}

run "the_night_ends_everything_that_costs_by_the_hour" {
  command = plan
  assert {
    condition = toset(keys(google_cloud_scheduler_job.delete)) == toset([
      "cluster-us", "cluster-mumbai", "address",
      "replica-core-us", "replica-core-mumbai", "replica-activity-us", "replica-activity-mumbai",
    ])
    error_message = "Clusters, replicas and the load balancer."
  }
  assert {
    condition = (
      google_cloud_scheduler_job.delete["cluster-mumbai"].http_target[0].uri
      == "https://container.googleapis.com/v1/projects/a-project/locations/asia-south1-a/clusters/mumbai"
    )
    error_message = "The names are those that ../session gives."
  }
  assert {
    condition = alltrue([
      for one in google_cloud_scheduler_job.stop :
      jsondecode(base64decode(one.http_target[0].body)).settings.activationPolicy == "NEVER"
      && one.time_zone == "Asia/Kolkata"
    ])
    error_message = "The primaries are stopped, never deleted."
  }
}

run "the_budget_counts_what_the_free_credit_pays" {
  command = plan
  assert {
    condition     = google_billing_budget.warn.budget_filter[0].credit_types_treatment == "EXCLUDE_ALL_CREDITS"
    error_message = "Or it is silent until the credit is gone."
  }
}

run "every_service_has_a_box_for_its_secrets" {
  command = plan
  assert {
    condition     = length(google_secret_manager_secret.service) == 24
    error_message = "Two shared boxes, and one per service in each environment."
  }
}
