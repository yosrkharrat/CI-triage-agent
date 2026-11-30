# The two long-running Cloud Run services. Each has its own service account,
# holding only what its process uses.
#
# Images are set by CI (`gcloud run deploy`), not by Terraform, so `image` is
# in ignore_changes: an apply never rolls back a deploy, and a deploy never
# makes the plan dirty.

resource "google_service_account" "api" {
  account_id   = "${local.name}-api"
  display_name = "ci-triage webhook intake"
}

resource "google_service_account" "worker" {
  account_id   = "${local.name}-worker"
  display_name = "ci-triage Temporal worker"
}

resource "google_storage_bucket_iam_member" "worker_captures" {
  bucket = google_storage_bucket.captures.name
  role   = "roles/storage.objectUser"
  member = "serviceAccount:${google_service_account.worker.email}"
}

resource "google_storage_bucket_iam_member" "worker_reads_results" {
  bucket = google_storage_bucket.sandbox_results.name
  role   = "roles/storage.objectViewer"
  member = "serviceAccount:${google_service_account.worker.email}"
}

locals {
  temporal_address = "${google_compute_address.temporal.address}:7233"

  # The model provider's key arrives under the variable its SDK reads.
  model_key_env = {
    groq      = "GROQ_API_KEY"
    anthropic = "ANTHROPIC_API_KEY"
    openai    = "OPENAI_API_KEY"
    google    = "GOOGLE_API_KEY"
  }[split(":", var.model)[0]]
}

# --------------------------------------------------------------------------
# api: public, because GitHub delivers webhooks from the internet. Every
# request is authenticated by its HMAC signature; the review endpoints by a
# bearer token. It holds no work, so it scales to zero.
# --------------------------------------------------------------------------

resource "google_cloud_run_v2_service" "api" {
  name                = "${local.name}-api"
  location            = var.region
  ingress             = "INGRESS_TRAFFIC_ALL"
  deletion_protection = false
  labels              = local.labels

  template {
    service_account                  = google_service_account.api.email
    max_instance_request_concurrency = 40

    scaling {
      min_instance_count = 0
      max_instance_count = 3
    }

    vpc_access {
      network_interfaces {
        network    = google_compute_network.vpc.id
        subnetwork = google_compute_subnetwork.run.id
      }
      egress = "PRIVATE_RANGES_ONLY"
    }

    containers {
      image   = local.app_image
      command = ["ci-triage"]
      args    = ["serve", "--engine", "temporal", "--host", "0.0.0.0", "--port", "8080"]

      ports {
        container_port = 8080
      }
      resources {
        limits = { cpu = "1", memory = "512Mi" }
      }
      env {
        name  = "TEMPORAL_ADDRESS"
        value = local.temporal_address
      }
      env {
        name  = "CI_TRIAGE_MODEL"
        value = var.model
      }
      env {
        name  = "CI_TRIAGE_POST_COMMENTS"
        value = var.post_comments ? "1" : "0"
      }
      env {
        name = "GITHUB_WEBHOOK_SECRET"
        value_source {
          secret_key_ref {
            secret  = google_secret_manager_secret.app["github-webhook-secret"].secret_id
            version = "latest"
          }
        }
      }
      env {
        name = "CI_TRIAGE_REVIEW_TOKEN"
        value_source {
          secret_key_ref {
            secret  = google_secret_manager_secret.app["review-token"].secret_id
            version = "latest"
          }
        }
      }
      startup_probe {
        http_get {
          path = "/healthz"
        }
      }
    }
  }

  lifecycle {
    ignore_changes = [template[0].containers[0].image, client, client_version]
  }

  depends_on = [google_secret_manager_secret_iam_member.app]
}

resource "google_cloud_run_v2_service_iam_member" "api_public" {
  name     = google_cloud_run_v2_service.api.name
  location = var.region
  role     = "roles/run.invoker"
  member   = "allUsers"
}

# --------------------------------------------------------------------------
# worker (managed shape): no ingress at all. A Temporal worker long-polls the server, so its
# CPU must stay allocated between requests (cpu_idle = false) and at least one
# instance must exist. It answers /healthz only so Cloud Run knows it is up.
# --------------------------------------------------------------------------

resource "google_cloud_run_v2_service" "worker" {
  # managed shape only; the free shape runs the worker on the Temporal VM.
  count               = local.managed ? 1 : 0
  name                = "${local.name}-worker"
  location            = var.region
  ingress             = "INGRESS_TRAFFIC_INTERNAL_ONLY"
  deletion_protection = false
  labels              = local.labels

  template {
    service_account = google_service_account.worker.email
    # Cloud Storage volumes need the second-generation environment.
    execution_environment = "EXECUTION_ENVIRONMENT_GEN2"

    scaling {
      min_instance_count = var.worker_min_instances
      max_instance_count = 3
    }

    vpc_access {
      network_interfaces {
        network    = google_compute_network.vpc.id
        subnetwork = google_compute_subnetwork.run.id
      }
      egress = "PRIVATE_RANGES_ONLY"
    }

    volumes {
      name = "captures"
      gcs {
        bucket    = google_storage_bucket.captures.name
        read_only = false
      }
    }

    containers {
      image   = local.app_image
      command = ["ci-triage"]
      args    = ["worker", "--health-port", "8080"]

      ports {
        container_port = 8080
      }
      resources {
        limits   = { cpu = "1", memory = "2Gi" }
        cpu_idle = false
      }
      volume_mounts {
        name       = "captures"
        mount_path = "/data"
      }

      dynamic "env" {
        for_each = {
          TEMPORAL_ADDRESS         = local.temporal_address
          GITHUB_APP_ID            = var.github_app_id
          CI_TRIAGE_MODEL          = var.model
          CI_TRIAGE_POST_COMMENTS  = var.post_comments ? "1" : "0"
          CI_TRIAGE_CAPTURES       = "/data/captures"
          CI_TRIAGE_CACHE          = "/data/verdict-cache"
          CI_TRIAGE_SANDBOX        = "cloudrun"
          CI_TRIAGE_SANDBOX_JOB    = google_cloud_run_v2_job.sandbox.id
          CI_TRIAGE_SANDBOX_BUCKET = google_storage_bucket.sandbox_results.name
          LANGFUSE_HOST            = var.langfuse_host
        }
        content {
          name  = env.key
          value = env.value
        }
      }

      dynamic "env" {
        for_each = {
          GITHUB_APP_PRIVATE_KEY = "github-app-private-key"
          (local.model_key_env)  = "model-api-key"
          LANGFUSE_PUBLIC_KEY    = "langfuse-public-key"
          LANGFUSE_SECRET_KEY    = "langfuse-secret-key"
        }
        content {
          name = env.key
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.app[env.value].secret_id
              version = "latest"
            }
          }
        }
      }

      startup_probe {
        http_get {
          path = "/healthz"
        }
      }
    }
  }

  lifecycle {
    ignore_changes = [template[0].containers[0].image, client, client_version]
  }

  depends_on = [google_secret_manager_secret_iam_member.app]
}
