# Managed Postgres for Temporal's persistence and visibility stores.
#
# The application keeps no tables of its own any more: a run's state is its
# workflow's history. So this database is Temporal's alone, and losing it is
# losing every run in flight. Hence point-in-time recovery and deletion
# protection, even on the smallest tier.

resource "google_sql_database_instance" "temporal" {
  name             = "${local.name}-temporal"
  database_version = "POSTGRES_16"
  region           = var.region

  deletion_protection = true

  settings {
    tier              = var.db_tier
    edition           = "ENTERPRISE"
    availability_type = "ZONAL"
    disk_autoresize   = true
    user_labels       = local.labels

    ip_configuration {
      ipv4_enabled                                  = false
      private_network                               = google_compute_network.vpc.id
      enable_private_path_for_google_cloud_services = true
      ssl_mode                                      = "ENCRYPTED_ONLY"
    }

    backup_configuration {
      enabled                        = true
      point_in_time_recovery_enabled = true
      start_time                     = "03:00"
    }

    database_flags {
      name  = "max_connections"
      value = "100"
    }
  }

  depends_on = [google_service_networking_connection.sql]
}

resource "google_sql_database" "temporal" {
  name     = "temporal"
  instance = google_sql_database_instance.temporal.name
}

resource "google_sql_database" "visibility" {
  name     = "temporal_visibility"
  instance = google_sql_database_instance.temporal.name
}

# Generated here, so it is in the Terraform state. The state bucket is the
# reason that is acceptable: it is private, versioned, and readable only by the
# people who can already read this secret. Everything else stays out of state.
resource "random_password" "db" {
  length  = 32
  special = false
}

resource "google_sql_user" "temporal" {
  name     = "temporal"
  instance = google_sql_database_instance.temporal.name
  password = random_password.db.result
}

resource "google_secret_manager_secret" "db_password" {
  secret_id = "${local.name}-db-password"
  labels    = local.labels
  replication {
    auto {}
  }
}

resource "google_secret_manager_secret_version" "db_password" {
  secret      = google_secret_manager_secret.db_password.id
  secret_data = random_password.db.result
}
