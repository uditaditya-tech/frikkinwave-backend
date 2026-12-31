terraform {
  required_version = "~> 1.15"
  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 8.12"
    }
  }
  # The bucket is given on the command line: its name holds the project.
  backend "gcs" {
    prefix = "foundation"
  }
}

provider "google" {
  project = var.project
  # Budgets are asked for in the name of our project.
  billing_project       = var.project
  user_project_override = true
}
