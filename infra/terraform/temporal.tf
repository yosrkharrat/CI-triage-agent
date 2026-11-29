# The Temporal VM. Private IP only; its port 7233 is open to the Cloud Run
# subnet alone (network.tf). What runs on it depends on var.shape:
#
# free: an e2-micro (always free in three US regions, with a 30 GB standard
#   disk) running two containers: the Temporal dev server, its state in SQLite
#   on the VM's disk, and the ci-triage worker. The VM runs as the worker's
#   service account, so it holds exactly the worker's permissions. A timer
#   pulls `:latest` every five minutes and restarts what changed, so CI deploys
#   by pushing an image and needs no access to the machine.
#   The cost: the dev server is one process with no replication, `start-dev`
#   is not what Temporal recommends for production, and Temporal and the
#   worker share 1 GB of memory.
#
# managed: an e2-small running the Temporal server against Cloud SQL
#   (database.tf), with its own service account that can read only the
#   database password. The worker runs on Cloud Run (run.tf).
#
# Either way the VM is a single point of failure for scheduling. In the managed
# shape it holds no data; in the free shape its disk is the data, so the disk
# survives the VM (auto_delete = false) and a snapshot schedule backs it up.
# The way past both is Temporal Cloud: set TEMPORAL_ADDRESS and
# TEMPORAL_API_KEY on the intake and the worker, and drop this file.

resource "google_service_account" "temporal" {
  count        = local.managed ? 1 : 0
  account_id   = "${local.name}-temporal"
  display_name = "Temporal server VM (managed shape)"
}

# managed: only the database password, and only to read it.
resource "google_secret_manager_secret_iam_member" "temporal_db" {
  count     = local.managed ? 1 : 0
  secret_id = google_secret_manager_secret.db_password[0].id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.temporal[0].email}"
}

locals {
  vm_account = local.managed ? one(google_service_account.temporal[*].email) : google_service_account.worker.email
}

resource "google_project_iam_member" "vm_logs" {
  project = var.project_id
  role    = "roles/logging.logWriter"
  member  = "serviceAccount:${local.vm_account}"
}

# free: the VM pulls the worker and Temporal images from the registry.
resource "google_artifact_registry_repository_iam_member" "vm_pulls" {
  count      = local.managed ? 0 : 1
  repository = google_artifact_registry_repository.images.name
  location   = var.region
  role       = "roles/artifactregistry.reader"
  member     = "serviceAccount:${local.vm_account}"
}

resource "google_compute_address" "temporal" {
  name         = "${local.name}-temporal"
  region       = var.region
  subnetwork   = google_compute_subnetwork.temporal.id
  address_type = "INTERNAL"
}

# free: the disk holds Temporal's SQLite database, so it is its own resource
# (it outlives the VM) with a daily snapshot. Standard, 30 GB: the free size.
resource "google_compute_disk" "temporal" {
  name   = "${local.name}-temporal-boot"
  zone   = "${var.region}-a"
  type   = "pd-standard"
  size   = local.managed ? 20 : 30
  image  = "cos-cloud/cos-stable"
  labels = local.labels

  lifecycle {
    # COS images move on; a new image must not replace the disk with the data.
    ignore_changes = [image]
  }
}

resource "google_compute_resource_policy" "daily_snapshot" {
  count  = local.managed ? 0 : 1
  name   = "${local.name}-daily-snapshot"
  region = var.region

  snapshot_schedule_policy {
    schedule {
      daily_schedule {
        days_in_cycle = 1
        start_time    = "04:00"
      }
    }
    retention_policy {
      max_retention_days    = 7
      on_source_disk_delete = "KEEP_AUTO_SNAPSHOTS"
    }
  }
}

resource "google_compute_disk_resource_policy_attachment" "daily_snapshot" {
  count = local.managed ? 0 : 1
  name  = google_compute_resource_policy.daily_snapshot[0].name
  disk  = google_compute_disk.temporal.name
  zone  = google_compute_disk.temporal.zone
}

resource "google_compute_instance" "temporal" {
  name         = "${local.name}-temporal"
  machine_type = local.managed ? "e2-small" : "e2-micro"
  zone         = google_compute_disk.temporal.zone
  tags         = ["temporal"]
  labels       = local.labels

  boot_disk {
    source      = google_compute_disk.temporal.id
    auto_delete = false
  }

  network_interface {
    subnetwork = google_compute_subnetwork.temporal.id
    network_ip = google_compute_address.temporal.address
    # No access_config block: no public IP. Egress goes through Cloud NAT.
  }

  service_account {
    email  = local.vm_account
    scopes = ["cloud-platform"]
  }

  shielded_instance_config {
    enable_secure_boot = true
  }

  metadata = {
    enable-oslogin = "TRUE"
    user-data = local.managed ? templatefile("${path.module}/temporal-cloud-init.yaml", {
      image       = var.temporal_server_image
      address     = google_compute_address.temporal.address
      db_host     = one(google_sql_database_instance.temporal[*].private_ip_address)
      db_user     = one(google_sql_user.temporal[*].name)
      secret_path = "${one(google_secret_manager_secret.db_password[*].id)}/versions/latest"
      }) : templatefile("${path.module}/free-cloud-init.yaml", {
      registry       = "${var.region}-docker.pkg.dev"
      app_image      = "${local.registry}/app:latest"
      temporal_image = "${local.registry}/temporal:latest"
      model          = var.model
      model_key_env  = local.model_key_env
      post_comments  = var.post_comments ? "1" : "0"
      github_app_id  = var.github_app_id
      langfuse_host  = var.langfuse_host
      sandbox_job    = google_cloud_run_v2_job.sandbox.id
      sandbox_bucket = google_storage_bucket.sandbox_results.name
      secrets = {
        github_app_key  = "${google_secret_manager_secret.app["github-app-private-key"].id}/versions/latest"
        model_key       = "${google_secret_manager_secret.app["model-api-key"].id}/versions/latest"
        langfuse_public = "${google_secret_manager_secret.app["langfuse-public-key"].id}/versions/latest"
        langfuse_secret = "${google_secret_manager_secret.app["langfuse-secret-key"].id}/versions/latest"
      }
    })
  }

  allow_stopping_for_update = true
  depends_on                = [google_compute_router_nat.nat]
}
