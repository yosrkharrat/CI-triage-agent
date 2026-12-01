# Secret *names* only. Values are set by a person, once, outside Terraform:
#
#   az keyvault secret set --vault-name <vault> -n github-webhook-secret --file <(...)
#
# so no credential ever appears in a .tf file, a plan, or the state. Each
# secret is readable by exactly the one identity that needs it (roles.tf).

locals {
  # secret name => which runtime reads it
  secrets = {
    "github-webhook-secret"  = "api"
    "review-token"           = "api"
    "github-app-private-key" = "worker"
    "model-api-key"          = "worker"
    "langfuse-public-key"    = "worker"
    "langfuse-secret-key"    = "worker"
  }
}

resource "azurerm_key_vault" "main" {
  name                       = "ci-triage-${local.suffix}"
  location                   = azurerm_resource_group.main.location
  resource_group_name        = azurerm_resource_group.main.name
  tenant_id                  = data.azurerm_client_config.current.tenant_id
  sku_name                   = "standard"
  rbac_authorization_enabled = true
  purge_protection_enabled   = false
  soft_delete_retention_days = 7
  tags                       = local.tags
}

# Whoever applies this sets the secret values.
resource "azurerm_role_assignment" "operator_sets_secrets" {
  scope                = azurerm_key_vault.main.id
  role_definition_name = "Key Vault Secrets Officer"
  principal_id         = data.azurerm_client_config.current.object_id
}
