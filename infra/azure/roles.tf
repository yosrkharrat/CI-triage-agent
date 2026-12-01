# Who may do what, one assignment per need. Secrets are granted one by one,
# so each identity can read exactly the secrets its process uses. The secret
# scopes must exist, which the runbook guarantees by setting every value
# (an empty placeholder for unused Langfuse keys) before the full apply.

resource "azurerm_role_assignment" "secret_reader" {
  for_each             = local.secrets
  scope                = "${azurerm_key_vault.main.id}/secrets/${each.key}"
  role_definition_name = "Key Vault Secrets User"
  principal_id         = azurerm_user_assigned_identity.main[each.value].principal_id
}

# The worker writes sandbox results' SAS (which can grant no more than the
# worker holds) and nightly backups, and reads the results back.
resource "azurerm_role_assignment" "worker_blobs" {
  for_each             = toset(["sandbox-results", "backups"])
  scope                = azurerm_storage_container.main[each.key].id
  role_definition_name = "Storage Blob Data Contributor"
  principal_id         = azurerm_user_assigned_identity.main["worker"].principal_id
}

# Needed to ask for a user-delegation key, which signs the sandbox's SAS.
resource "azurerm_role_assignment" "worker_delegates" {
  scope                = azurerm_storage_account.main.id
  role_definition_name = "Storage Blob Delegator"
  principal_id         = azurerm_user_assigned_identity.main["worker"].principal_id
}
