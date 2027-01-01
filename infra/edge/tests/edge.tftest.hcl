# Google is pretended, so this needs no account and creates nothing.
mock_provider "google" {}

variables {
  project = "a-project"
  regions = ["us", "mumbai"]
}

run "changes_go_home_and_reading_stays_near" {
  command = apply
  assert {
    condition = (
      length(google_compute_backend_service.gateway["home"].backend) == 1
      && length(google_compute_backend_service.gateway["nearby"].backend) == 2
    )
    error_message = "Only the US takes changes (decision 0017)."
  }
  assert {
    condition = toset([
      for rule in google_compute_url_map.api.path_matcher[0].route_rules[2].match_rules : rule.header_matches[0].exact_match
    ]) == toset(["POST", "PUT", "PATCH", "DELETE"])
    error_message = "Every method that changes something, before any path is looked at."
  }
  assert {
    condition = (
      contains(local.nearby_read, "/v1/feed") && contains(local.nearby_read, "/v1/notifications")
      && !contains(local.nearby_read, "/v1/search") && !contains(local.nearby_read, "/v1/conversations")
    )
    error_message = "Search and chat are always answered from the US."
  }
}

run "open_connections_are_not_cut" {
  command = apply
  assert {
    condition = (
      google_compute_backend_service.gateway["nearby-open"].timeout_sec == 3600
      && google_compute_backend_service.gateway["home-open"].timeout_sec == 3600
      && google_compute_backend_service.gateway["home"].timeout_sec == 30
    )
    error_message = "Live alerts and chat stay open. Other answers do not."
  }
}

run "staging_has_its_own_name" {
  command = apply
  variables {
    regions = ["us"]
    staging = true
  }
  assert {
    condition = anytrue([
      for rule in google_compute_url_map.api.host_rule : contains(rule.hosts, "api.staging.frikkinwave.com") && rule.path_matcher == "staging"
    ])
    error_message = "Staging is never mixed with production."
  }
}

run "staging_alone_never_answers_for_production" {
  command = apply
  variables {
    regions = []
    staging = true
  }
  assert {
    condition = alltrue([
      for name, one in google_compute_backend_service.gateway : length(one.backend) == (name == "staging" ? 1 : 0)
    ])
    error_message = "Only staging has somebody who answers."
  }
  assert {
    condition     = [for rule in google_compute_url_map.api.host_rule : rule.path_matcher if contains(rule.hosts, "*")] == ["production"]
    error_message = "Every other name stays production's."
  }
}
