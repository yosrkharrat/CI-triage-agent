output "resource_group" {
  description = "AZURE_RESOURCE_GROUP, for the GitHub Actions variables."
  value       = azurerm_resource_group.main.name
}

output "key_vault" {
  description = "The vault to set secret values in."
  value       = azurerm_key_vault.main.name
}

output "storage_account" {
  description = "CI_TRIAGE_CORPUS_ACCOUNT, for the regression gate; also holds sandbox results and backups."
  value       = azurerm_storage_account.main.name
}

output "temporal_private_ip" {
  description = "Temporal's frontend, reachable from the api subnet only."
  value       = azurerm_network_interface.vm.private_ip_address
}

output "webhook_url" {
  description = "Set this as the GitHub App's webhook URL."
  value       = "https://${azurerm_container_app.api.ingress[0].fqdn}/webhook"
}

output "sandbox_job_id" {
  value = azurerm_container_app_job.sandbox.id
}

# Repository Actions variables (Settings → Secrets and variables → Actions →
# Variables), named as the workflows read them.
output "github_actions_variables" {
  value = {
    AZURE_TENANT_ID          = data.azurerm_client_config.current.tenant_id
    AZURE_SUBSCRIPTION_ID    = var.subscription_id
    AZURE_RESOURCE_GROUP     = azurerm_resource_group.main.name
    AZURE_DEPLOYER_CLIENT_ID = azurerm_user_assigned_identity.main["deployer"].client_id
    AZURE_GATE_CLIENT_ID     = azurerm_user_assigned_identity.main["gate"].client_id
    CI_TRIAGE_IMAGE_OWNER    = var.image_owner
  }
}
