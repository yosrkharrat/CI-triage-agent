# The sandbox: a Cloud Run Job that checks out a stranger's commit and runs a
# command a model may have chosen. It is a separate job, not a thread in the
# worker, so that what it runs shares nothing with the process holding the
# GitHub App key and the model key.
#
# What it can do:
#   - reach the internet (git fetch, package installs need it)
#   - write one object into the sandbox-results bucket, which is how it reports
#
# What it cannot do:
#   - reach the VPC: no vpc_access block, so Temporal and Cloud SQL are not
#     routable from it
#   - read any secret, bucket or API: its service account holds one role,
#     objectCreator on sandbox-results (create, not read, overwrite or list)
#   - run long: 15 minutes, then it is killed
#   - retry: max_retries = 0; a rerun is the worker's decision
#
# Its output is untrusted data. The worker treats it as such: a reproduction
# is shown to a reviewer, never cited as evidence.

resource "google_service_account" "sandbox" {
  account_id   = "${local.name}-sandbox"
  display_name = "ci-triage sandbox (untrusted code)"
}

resource "google_storage_bucket_iam_member" "sandbox_writes_results" {
  bucket = google_storage_bucket.sandbox_results.name
  role   = "roles/storage.objectCreator"
  member = "serviceAccount:${google_service_account.sandbox.email}"
}

resource "google_cloud_run_v2_job" "sandbox" {
  name                = "${local.name}-sandbox"
  location            = var.region
  deletion_protection = false
  labels              = local.labels

  template {
    task_count = 1

    template {
      service_account = google_service_account.sandbox.email
      max_retries     = 0
      timeout         = "900s"

      containers {
        image = local.box_image
        resources {
          limits = { cpu = "2", memory = "4Gi" }
        }
        env {
          name  = "RESULT_BUCKET"
          value = google_storage_bucket.sandbox_results.name
        }
      }
    }
  }

  lifecycle {
    ignore_changes = [template[0].template[0].containers[0].image, client, client_version]
  }
}

# The worker may start this one job, with per-run overrides (repo, commit,
# command), and nothing else in Cloud Run.
resource "google_cloud_run_v2_job_iam_member" "worker_runs_sandbox" {
  name     = google_cloud_run_v2_job.sandbox.name
  location = var.region
  role     = "roles/run.developer"
  member   = "serviceAccount:${google_service_account.worker.email}"
}

resource "google_service_account_iam_member" "worker_acts_as_sandbox" {
  service_account_id = google_service_account.sandbox.name
  role               = "roles/iam.serviceAccountUser"
  member             = "serviceAccount:${google_service_account.worker.email}"
}
