terraform {
  required_version = ">= 1.9"

  required_providers {
    azurerm = {
      source  = "hashicorp/azurerm"
      version = "~> 4.0"
    }
  }

  # State lives in a storage account created once by hand (see README.md), so
  # nobody's laptop holds the only copy. Entra ID auth: the account has shared
  # keys switched off, like the one this configuration creates.
  backend "azurerm" {
    use_azuread_auth = true
    key              = "ci-triage.tfstate"
  }
}

provider "azurerm" {
  subscription_id = var.subscription_id
  # Data-plane calls (containers, blobs) with Entra ID, never an account key.
  storage_use_azuread = true

  features {
    key_vault {
      purge_soft_delete_on_destroy = false
    }
    resource_group {
      prevent_deletion_if_contains_resources = true
    }
  }
}
