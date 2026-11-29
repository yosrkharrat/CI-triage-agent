# GitHub Actions authenticates to GCP with its OIDC token. No service account
# key exists anywhere: the token is minted per job, lives for an hour, and is
# exchanged for credentials only if its claims match the conditions below.

resource "google_iam_workload_identity_pool" "github" {
  workload_identity_pool_id = "github"
  display_name              = "GitHub Actions"
  depends_on                = [google_project_service.enabled]
}

resource "google_iam_workload_identity_pool_provider" "github" {
  workload_identity_pool_id          = google_iam_workload_identity_pool.github.workload_identity_pool_id
  workload_identity_pool_provider_id = "github"
  display_name                       = "GitHub OIDC"

  oidc {
    issuer_uri = "https://token.actions.githubusercontent.com"
  }

  attribute_mapping = {
    "google.subject"       = "assertion.sub"
    "attribute.repository" = "assertion.repository"
    "attribute.ref"        = "assertion.ref"
    "attribute.event_name" = "assertion.event_name"
    # One yes/no flag for "may deploy": the deploy ref, from CI finishing on it
    # (workflow_run, which always runs the default branch's workflow file) or a
    # manual dispatch; never a pull_request event. Computed here so the binding
    # below needs no slashes in a principal-set value.
    "attribute.can_deploy" = "(assertion.ref == '${var.deploy_ref}' && assertion.event_name in ['workflow_run', 'workflow_dispatch']) ? 'yes' : 'no'"
  }

  # Tokens from any other repository are refused at the door, before any
  # binding below is even consulted.
  attribute_condition = "assertion.repository == '${var.github_repository}'"
}

locals {
  pool = google_iam_workload_identity_pool.github.name
}

# --------------------------------------------------------------------------
# Deploying: main only, through a service account that can push images and
# roll the two services and the job forward, and nothing else.
# --------------------------------------------------------------------------

resource "google_service_account" "deployer" {
  account_id   = "${local.name}-deployer"
  display_name = "GitHub Actions deploy (main only)"
}

resource "google_service_account_iam_member" "deployer_from_main" {
  service_account_id = google_service_account.deployer.name
  role               = "roles/iam.workloadIdentityUser"
  # Only a workflow running on the deploy ref, and not one triggered by a pull
  # request, may become the deployer.
  member = "principalSet://iam.googleapis.com/${local.pool}/attribute.can_deploy/yes"
}

resource "google_artifact_registry_repository_iam_member" "deployer_pushes" {
  repository = google_artifact_registry_repository.images.name
  location   = var.region
  role       = "roles/artifactregistry.writer"
  member     = "serviceAccount:${google_service_account.deployer.email}"
}

resource "google_cloud_run_v2_service_iam_member" "deployer_rolls_api" {
  name     = google_cloud_run_v2_service.api.name
  location = var.region
  role     = "roles/run.developer"
  member   = "serviceAccount:${google_service_account.deployer.email}"
}

resource "google_cloud_run_v2_service_iam_member" "deployer_rolls_worker" {
  count    = local.managed ? 1 : 0
  name     = google_cloud_run_v2_service.worker[0].name
  location = var.region
  role     = "roles/run.developer"
  member   = "serviceAccount:${google_service_account.deployer.email}"
}

resource "google_cloud_run_v2_job_iam_member" "deployer_rolls_sandbox" {
  name     = google_cloud_run_v2_job.sandbox.name
  location = var.region
  role     = "roles/run.developer"
  member   = "serviceAccount:${google_service_account.deployer.email}"
}

# Deploying a revision runs it as its service account, which needs actAs.
resource "google_service_account_iam_member" "deployer_acts_as" {
  for_each = {
    api     = google_service_account.api.name
    worker  = google_service_account.worker.name
    sandbox = google_service_account.sandbox.name
  }
  service_account_id = each.value
  role               = "roles/iam.serviceAccountUser"
  member             = "serviceAccount:${google_service_account.deployer.email}"
}

# --------------------------------------------------------------------------
# The regression gate: any workflow in this repository (pull requests from
# its own branches included) may *read* the eval corpus, directly as the
# federated identity, with no service account in between. Pull requests from
# forks get no OIDC token from GitHub, so they never reach this.
# --------------------------------------------------------------------------

resource "google_storage_bucket_iam_member" "gate_reads_corpus" {
  bucket = google_storage_bucket.corpus.name
  role   = "roles/storage.objectViewer"
  member = "principalSet://iam.googleapis.com/${local.pool}/attribute.repository/${var.github_repository}"
}
