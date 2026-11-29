# Self-hosted Temporal: one small VM, private IP only, Postgres on Cloud SQL.
#
# One VM is a single point of failure for *scheduling*, not for data: every
# workflow's state is in Cloud SQL, so replacing the VM loses nothing that was
# committed. For a service that triages a handful of runs an hour that trade is
# right. The upgrade path is Temporal Cloud (set TEMPORAL_ADDRESS and
# TEMPORAL_API_KEY on the two Cloud Run services and delete this file), not a
# hand-built cluster.

resource "google_service_account" "temporal" {
  account_id   = "${local.name}-temporal"
  display_name = "Temporal server VM"
}

# Only the database password, and only to read it.
resource "google_secret_manager_secret_iam_member" "temporal_db" {
  secret_id = google_secret_manager_secret.db_password.id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.temporal.email}"
}

resource "google_project_iam_member" "temporal_logs" {
  project = var.project_id
  role    = "roles/logging.logWriter"
  member  = "serviceAccount:${google_service_account.temporal.email}"
}

resource "google_compute_address" "temporal" {
  name         = "${local.name}-temporal"
  region       = var.region
  subnetwork   = google_compute_subnetwork.temporal.id
  address_type = "INTERNAL"
}

resource "google_compute_instance" "temporal" {
  name         = "${local.name}-temporal"
  machine_type = "e2-small"
  zone         = "${var.region}-b"
  tags         = ["temporal"]
  labels       = local.labels

  boot_disk {
    initialize_params {
      image = "cos-cloud/cos-stable"
      size  = 20
    }
  }

  network_interface {
    subnetwork = google_compute_subnetwork.temporal.id
    network_ip = google_compute_address.temporal.address
    # No access_config block: no public IP. Egress goes through Cloud NAT.
  }

  service_account {
    email  = google_service_account.temporal.email
    scopes = ["cloud-platform"]
  }

  shielded_instance_config {
    enable_secure_boot = true
  }

  metadata = {
    enable-oslogin = "TRUE"
    # cloud-init on Container-Optimized OS: a systemd unit that fetches the DB
    # password from Secret Manager at start and runs the pinned server image.
    user-data = templatefile("${path.module}/temporal-cloud-init.yaml", {
      image       = var.temporal_server_image
      address     = google_compute_address.temporal.address
      db_host     = google_sql_database_instance.temporal.private_ip_address
      db_user     = google_sql_user.temporal.name
      secret_path = "${google_secret_manager_secret.db_password.id}/versions/latest"
    })
  }

  allow_stopping_for_update = true
  depends_on                = [google_compute_router_nat.nat]
}
