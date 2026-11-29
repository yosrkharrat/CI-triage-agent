terraform {
  required_version = ">= 1.9"

  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 6.30"
    }
    random = {
      source  = "hashicorp/random"
      version = "~> 3.6"
    }
  }

  # State lives in a bucket created once by hand (see infra/README.md), so
  # nobody's laptop holds the only copy and two applies cannot interleave.
  backend "gcs" {
    prefix = "ci-triage/state"
  }
}

provider "google" {
  project = var.project_id
  region  = var.region
}
