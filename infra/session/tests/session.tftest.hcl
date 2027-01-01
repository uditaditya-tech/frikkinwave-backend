# Google is pretended, so this needs no account and creates nothing.
mock_provider "google" {
  mock_data "google_project" {
    defaults = { number = "1234" }
  }
  mock_data "google_compute_network" {
    defaults = { id = "projects/a-project/global/networks/frikkinwave" }
  }
  mock_data "google_service_account" {
    defaults = { email = "cluster-nodes@a-project.iam.gserviceaccount.com" }
  }
}

variables {
  project = "a-project"
}

run "small_is_one_cluster" {
  command = plan
  assert {
    condition     = output.regions == { us = "us-central1-a" }
    error_message = "Only the US."
  }
  assert {
    condition     = length(google_sql_database_instance.replica) == 0 && length(google_compute_address.inside) == 0
    error_message = "No replicas, and nobody far away to talk to."
  }
}

run "full_is_both_regions" {
  command = plan
  variables {
    size = "full"
  }
  assert {
    condition     = output.regions == { us = "us-central1-a", mumbai = "asia-south1-a" }
    error_message = "Both regions."
  }
  assert {
    condition = {
      for name, one in google_sql_database_instance.replica : name => "${one.master_instance_name} ${one.region}"
      } == {
      core-us         = "core us-central1"
      core-mumbai     = "core asia-south1"
      activity-us     = "activity us-central1"
      activity-mumbai = "activity asia-south1"
    }
    error_message = "One copy of each database in each region."
  }
}

# e2-standard-4 has 4 CPUs, and so on. Google refuses what is above the trial's limits.
run "fits_into_the_free_trial" {
  command = plan
  variables {
    size = "full"
  }
  assert {
    condition = 24 >= sum(flatten([
      for region in values(local.sizes.full) : [
        for pool in values(region) : pool.max * tonumber(element(split("-", pool.machine), 2))
      ]
    ]))
    error_message = "More than 24 CPUs when everything has grown as far as it can."
  }
  assert {
    condition     = alltrue([for pool in values(local.sizes.full.mumbai) : !startswith(pool.machine, "e2-")])
    error_message = "The trial has no E2 machines in Mumbai."
  }
  assert {
    condition     = module.region["mumbai"].first_machine == "n2-standard-4"
    error_message = "Not even for the machine that a new cluster starts with."
  }
}

run "only_these_programs_get_rights_at_google" {
  command = plan
  assert {
    condition = alltrue([
      for one in google_secret_manager_secret_iam_member.external_secrets :
      one.role == "roles/secretmanager.secretAccessor"
      && one.member == "principal://iam.googleapis.com/projects/1234/locations/global/workloadIdentityPools/a-project.svc.id.goog/subject/ns/platform/sa/external-secrets"
    ]) && length(google_secret_manager_secret_iam_member.external_secrets) == 24
    error_message = "Only External Secrets reads secrets, and it reads all of them."
  }
  assert {
    condition = toset([for one in google_service_account_iam_member.models : one.member]) == toset([
      "serviceAccount:a-project.svc.id.goog[production/search]",
      "serviceAccount:a-project.svc.id.goog[production/news]",
    ])
    error_message = "Only Search and News ask models."
  }
}

run "another_size_is_refused" {
  command = plan
  variables {
    size = "huge"
  }
  expect_failures = [var.size]
}
