output "webhook_url" {
  description = "Set this as the GitHub App's webhook URL."
  value       = "${google_cloud_run_v2_service.api.uri}/webhook"
}

output "workload_identity_provider" {
  description = "GCP_WORKLOAD_IDENTITY_PROVIDER, for the GitHub Actions variables."
  value       = google_iam_workload_identity_pool_provider.github.name
}

output "deployer_service_account" {
  description = "GCP_DEPLOYER_SA, for the GitHub Actions variables."
  value       = google_service_account.deployer.email
}

output "image_registry" {
  value = local.registry
}

output "corpus_bucket" {
  description = "CI_TRIAGE_CORPUS_BUCKET, for the regression gate."
  value       = google_storage_bucket.corpus.name
}

output "temporal_address" {
  value = local.temporal_address
}
