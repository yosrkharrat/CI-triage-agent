# ci-triage on GCP
#
#   GitHub ──webhook──▶ Cloud Run: api (public, signature-checked)
#                           │  start_workflow / update / query
#                           ▼
#                  VM: Temporal server (private IP only) ──▶ Cloud SQL Postgres (private IP)
#                           ▲
#                           │ long-poll
#                  Cloud Run: worker (no ingress, CPU always on)
#                     │   │   └──▶ Cloud Run Job: sandbox (own SA, no roles, no VPC)
#                     │   └──▶ GCS: captures (mounted), sandbox results
#                     └──▶ model provider, GitHub
#
# Secrets are Secret Manager entries whose *values* are added outside Terraform
# (`gcloud secrets versions add`), so they never sit in the state file. The one
# exception is the database password, generated here: see database.tf.

locals {
  name   = "ci-triage"
  labels = { app = "ci-triage", managed-by = "terraform" }

  services = [
    "artifactregistry.googleapis.com",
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

  registry  = "${var.region}-docker.pkg.dev/${var.project_id}/${google_artifact_registry_repository.images.repository_id}"
  app_image = "${local.registry}/app:${var.image_tag}"
  box_image = "${local.registry}/sandbox:${var.image_tag}"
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

  # Keep the last ten images; a deploy can always roll back that far.
  cleanup_policies {
    id     = "keep-recent"
    action = "KEEP"
    most_recent_versions {
      keep_count = 10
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
