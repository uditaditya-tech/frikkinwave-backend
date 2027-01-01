# The one door from the internet. It comes after the gateways: each cluster keeps a list of
# its gateway's pods at Google, and this points to those lists.
#
#   api.frikkinwave.com --> reading profiles, posts, feeds, alerts --> nearest region
#                       --> everything else                         --> US
#
# Google's own network carries the second kind from Mumbai to the US (decision 0017).
locals {
  places = jsondecode(file("${path.module}/../regions.json"))
  routes = yamldecode(file("${path.module}/../../deploy/charts/gateway/values.yaml")).routes
  home   = one([for name, place in local.places : name if place.home])
  # Without production, its address answers 503. It never leads to staging.
  regions = length(var.regions) == 0 ? toset([]) : setunion(var.regions, [local.home])
  at_home = [for name in local.regions : name if name == local.home]

  # Services that also run far from home. tests/contracts/test_deploy.py holds this list to
  # the files of the charts.
  nearby      = ["feed-api", "live", "profile", "social"]
  nearby_read = sort(flatten([for name in local.nearby : local.routes[name].below]))

  groups = merge(
    { for name in local.regions : name => { zone = local.places[name].zone, group = "gateway-production" } },
    var.staging ? { staging = { zone = local.places[local.home].zone, group = "gateway-staging" } } : {},
  )

  # An answer has 30 seconds. Live alerts and chat stay open, and reconnect every hour.
  backends = merge(
    {
      home        = { groups = local.at_home, seconds = 30 }
      home-open   = { groups = local.at_home, seconds = 3600 }
      nearby      = { groups = local.regions, seconds = 30 }
      nearby-open = { groups = local.regions, seconds = 3600 }
    },
    var.staging ? { staging = { groups = ["staging"], seconds = 3600 } } : {},
  )
}

data "google_compute_global_address" "api" {
  name = "api"
}

data "google_compute_network_endpoint_group" "gateway" {
  for_each = local.groups
  name     = each.value.group
  zone     = each.value.zone
}

resource "google_compute_health_check" "gateway" {
  name                = "gateway"
  check_interval_sec  = 5
  timeout_sec         = 3
  healthy_threshold   = 1
  unhealthy_threshold = 2
  http_health_check {
    port_specification = "USE_SERVING_PORT"
    request_path       = "/healthz"
  }
}

resource "google_compute_backend_service" "gateway" {
  for_each              = local.backends
  name                  = each.key
  load_balancing_scheme = "EXTERNAL_MANAGED"
  protocol              = "HTTP"
  timeout_sec           = each.value.seconds
  health_checks         = [google_compute_health_check.gateway.id]
  # For the dashboards. Whatever a browser writes there is replaced.
  custom_request_headers = ["X-Country:{client_region}"]
  # Finish what is under way when a pod goes.
  connection_draining_timeout_sec = 30
  dynamic "backend" {
    for_each = each.value.groups
    content {
      group          = data.google_compute_network_endpoint_group.gateway[backend.value].id
      balancing_mode = "RATE"
      # Above this, people are sent to the next region.
      max_rate_per_endpoint = 1000
    }
  }
  # Addresses hold what people search for (decision 0036).
  log_config {
    enable = false
  }
}

resource "google_compute_url_map" "api" {
  name            = "api"
  default_service = google_compute_backend_service.gateway["home"].id

  host_rule {
    hosts        = ["*"]
    path_matcher = "production"
  }
  path_matcher {
    name            = "production"
    default_service = google_compute_backend_service.gateway["home"].id
    route_rules {
      priority = 1
      service  = google_compute_backend_service.gateway["home-open"].id
      match_rules {
        full_path_match = "/v1/chat/socket"
      }
    }
    route_rules {
      priority = 2
      service  = google_compute_backend_service.gateway["nearby-open"].id
      match_rules {
        full_path_match = "/v1/live"
      }
    }
    # Every change goes home.
    route_rules {
      priority = 3
      service  = google_compute_backend_service.gateway["home"].id
      dynamic "match_rules" {
        for_each = ["POST", "PUT", "PATCH", "DELETE"]
        content {
          prefix_match = "/"
          header_matches {
            header_name = ":method"
            exact_match = match_rules.value
          }
        }
      }
    }
    route_rules {
      priority = 4
      service  = google_compute_backend_service.gateway["nearby"].id
      dynamic "match_rules" {
        for_each = local.nearby_read
        content {
          prefix_match = match_rules.value
        }
      }
    }
  }

  dynamic "host_rule" {
    for_each = var.staging ? [var.staging_host] : []
    content {
      hosts        = [host_rule.value]
      path_matcher = "staging"
    }
  }
  dynamic "path_matcher" {
    for_each = var.staging ? ["staging"] : []
    content {
      name            = "staging"
      default_service = google_compute_backend_service.gateway["staging"].id
    }
  }
}

resource "google_compute_ssl_policy" "modern" {
  name            = "modern"
  profile         = "MODERN"
  min_tls_version = "TLS_1_2"
}

resource "google_compute_target_https_proxy" "api" {
  name            = "api"
  url_map         = google_compute_url_map.api.id
  certificate_map = "//certificatemanager.googleapis.com/projects/${var.project}/locations/global/certificateMaps/api"
  ssl_policy      = google_compute_ssl_policy.modern.id
}

# Only HTTPS. Nobody types the name of an API, so nothing redirects from HTTP.
resource "google_compute_global_forwarding_rule" "api" {
  name                  = "api"
  target                = google_compute_target_https_proxy.api.id
  ip_address            = data.google_compute_global_address.api.id
  port_range            = "443"
  load_balancing_scheme = "EXTERNAL_MANAGED"
}
