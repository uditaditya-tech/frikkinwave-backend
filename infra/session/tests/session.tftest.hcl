# Google is pretended, so this needs no account and creates nothing.
mock_provider "google" {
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
        for pool in values(region) : pool.min * tonumber(element(split("-", pool.machine), 2))
      ]
    ]))
    error_message = "More than 24 CPUs before anything has scaled."
  }
  assert {
    condition     = alltrue([for pool in values(local.sizes.full.mumbai) : !startswith(pool.machine, "e2-")])
    error_message = "The trial has no E2 machines in Mumbai."
  }
}

run "another_size_is_refused" {
  command = plan
  variables {
    size = "huge"
  }
  expect_failures = [var.size]
}
