# ci-triage on GCP, in one of two shapes (var.shape).
#
# free (default): inside the always-free allowances, ~$3-5/month for Cloud NAT.
#
#   GitHub ──webhook──▶ Cloud Run: api (public, signature-checked, scales to zero)
#                           │  start_workflow / update / query
#                           ▼
#                  VM e2-micro (private IP only)
#                     ├── Temporal dev server, SQLite on the VM's disk
#                     └── worker ──▶ model provider, GitHub (through Cloud NAT)
#                           └──▶ Cloud Run Job: sandbox (own SA, one role, no VPC)
#
# managed: Temporal on an e2-small VM backed by Cloud SQL Postgres (private IP),
# the worker on Cloud Run (no ingress, CPU always on), captures on a mounted
# bucket. ~$85/month.
#
# Secrets are Secret Manager entries whose *values* are added outside Terraform
# (`gcloud secrets versions add`), so they never sit in the state file. The one
# exception is the database password, generated here: see database.tf.

locals {
  managed = var.shape == "managed"
  name    = "ci-triage"
  labels  = { app = "ci-triage", managed-by = "terraform" }

  services = [
    "artifactregistry.googleapis.com",
    "billingbudgets.googleapis.com",
    "cloudbuild.googleapis.com",
    "cloudresourcemanager.googleapis.com",
    "compute.googleapis.com",
    "iam.googleapis.com",
    "iamcredentials.googleapis.com",
    "run.googleapis.com",
    "secretmanager.googleapis.com",
    "servicenetworking.googleapis.com",
    "sqladmin.googleapis.com",
    "sts.googleapis.com",
    "storage.googleapis.com",
  ]

  registry       = "${var.region}-docker.pkg.dev/${var.project_id}/${google_artifact_registry_repository.images.repository_id}"
  app_image      = "${local.registry}/app:${var.image_tag}"
  box_image      = "${local.registry}/sandbox:${var.image_tag}"
  temporal_image = "${local.registry}/temporal:${var.image_tag}"
}

resource "google_project_service" "enabled" {
  for_each           = toset(local.services)
  service            = each.value
  disable_on_destroy = false
}

resource "google_artifact_registry_repository" "images" {
  repository_id = local.name
  location      = var.region
  format        = "DOCKER"
  labels        = local.labels

  # Keep the last three versions of each image, so a deploy can roll back
  # twice. The free allowance is 0.5 GB, and the sandbox image alone is ~1 GB.
  cleanup_policy_dry_run = false
  cleanup_policies {
    id     = "keep-recent"
    action = "KEEP"
    most_recent_versions {
      keep_count = 3
    }
  }
  cleanup_policies {
    id     = "delete-older"
    action = "DELETE"
    condition {
      older_than = "604800s"
    }
  }

  depends_on = [google_project_service.enabled]
}

# --------------------------------------------------------------------------
# Storage
# --------------------------------------------------------------------------

# Captured runs. Mounted into the worker with Cloud Storage FUSE, so the code
# reads and writes a directory as it does locally. Keyed on the run attempt and
# never overwritten (see activities.py).
resource "google_storage_bucket" "captures" {
  name                        = "${var.project_id}-${local.name}-captures"
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  labels                      = local.labels

  # Logs are GitHub's to keep; ours are a working copy. A verdict worth keeping
  # is moved into the eval corpus, which lives in its own bucket.
  lifecycle_rule {
    condition {
      age = 90
    }
    action {
      type = "Delete"
    }
  }
}

# The eval corpus (fixtures with their logs), read by the regression gate in CI.
resource "google_storage_bucket" "corpus" {
  name                        = "${var.project_id}-${local.name}-corpus"
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  labels                      = local.labels

  versioning {
    enabled = true
  }
}

# Where a sandbox execution leaves its result for the worker to read.
resource "google_storage_bucket" "sandbox_results" {
  name                        = "${var.project_id}-${local.name}-sandbox-results"
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  labels                      = local.labels

  lifecycle_rule {
    condition {
      age = 3
    }
    action {
      type = "Delete"
    }
  }
}
