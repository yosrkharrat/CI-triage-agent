# Secret *containers*. Their values are added by a person, once, outside
# Terraform:
#
#   printf %s "$VALUE" | gcloud secrets versions add ci-triage-github-webhook-secret --data-file=-
#
# so no credential ever appears in a .tf file, a plan, or the state. Each
# secret is readable by exactly the one service account that needs it.

locals {
  # secret id suffix => which runtime reads it
  secrets = {
    "github-webhook-secret"  = "api"
    "review-token"           = "api"
    "github-app-private-key" = "worker"
    "model-api-key"          = "worker"
    "langfuse-public-key"    = "worker"
    "langfuse-secret-key"    = "worker"
  }
}

resource "google_secret_manager_secret" "app" {
  for_each  = local.secrets
  secret_id = "${local.name}-${each.key}"
  labels    = local.labels
  replication {
    auto {}
  }
  depends_on = [google_project_service.enabled]
}

resource "google_secret_manager_secret_iam_member" "app" {
  for_each  = local.secrets
  secret_id = google_secret_manager_secret.app[each.key].id
  role      = "roles/secretmanager.secretAccessor"
  member = "serviceAccount:${
    each.value == "api" ? google_service_account.api.email : google_service_account.worker.email
  }"
}
