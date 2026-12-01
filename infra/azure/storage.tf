# One storage account, three private containers. Shared-key access is off:
# every caller (Terraform, the worker, CI) authenticates with Entra ID, and the
# sandbox only ever holds a SAS for one blob that the worker minted.

resource "azurerm_storage_account" "main" {
  name                            = "citriage${local.suffix}"
  location                        = azurerm_resource_group.main.location
  resource_group_name             = azurerm_resource_group.main.name
  account_kind                    = "StorageV2"
  account_tier                    = "Standard"
  account_replication_type        = "LRS"
  min_tls_version                 = "TLS1_2"
  shared_access_key_enabled       = false
  default_to_oauth_authentication = true
  allow_nested_items_to_be_public = false
  tags                            = local.tags
}

locals {
  containers = toset(["sandbox-results", "corpus", "backups"])
}

resource "azurerm_storage_container" "main" {
  for_each              = local.containers
  name                  = each.key
  storage_account_id    = azurerm_storage_account.main.id
  container_access_type = "private"
}

# Sandbox results are read once, seconds after they are written; backups are
# kept a week.
resource "azurerm_storage_management_policy" "main" {
  storage_account_id = azurerm_storage_account.main.id

  rule {
    name    = "backups-7-days"
    enabled = true
    filters {
      blob_types   = ["blockBlob"]
      prefix_match = ["backups/"]
    }
    actions {
      base_blob {
        delete_after_days_since_modification_greater_than = 7
      }
    }
  }

  rule {
    name    = "sandbox-results-2-days"
    enabled = true
    filters {
      blob_types   = ["blockBlob"]
      prefix_match = ["sandbox-results/"]
    }
    actions {
      base_blob {
        delete_after_days_since_modification_greater_than = 2
      }
    }
  }
}
