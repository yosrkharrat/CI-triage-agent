# ci-triage on Azure for Students: one resource group holds everything, so a
# teardown is one `terraform destroy` and a cost report is one filter.
#
#   GitHub ──webhook──▶ Container App api  (env "ci-triage", VNet)
#                          │ gRPC 7233, private IP
#                          ▼
#                      VM: Temporal dev server + worker  (public IP, egress only)
#                          └──▶ Container Apps Job sandbox  (env "ci-triage-box", no VNet, no identity)
#
# See docs/adr/0011-azure-for-students.md and README.md.

data "azurerm_client_config" "current" {}

locals {
  name = "ci-triage"
  tags = { app = "ci-triage", managed-by = "terraform" }

  # Globally unique names (storage account, key vault) get a short suffix that
  # is stable for a subscription.
  suffix = substr(md5(var.subscription_id), 0, 8)

  image = {
    app      = "ghcr.io/${var.image_owner}/ci-triage-app:latest"
    sandbox  = "ghcr.io/${var.image_owner}/ci-triage-sandbox:latest"
    temporal = "ghcr.io/${var.image_owner}/ci-triage-temporal:latest"
  }

  # The model provider's key arrives under the variable its SDK reads.
  model_key_env = {
    groq      = "GROQ_API_KEY"
    anthropic = "ANTHROPIC_API_KEY"
    openai    = "OPENAI_API_KEY"
    google    = "GOOGLE_API_KEY"
  }[split(":", var.model)[0]]
}

resource "azurerm_resource_group" "main" {
  name     = local.name
  location = var.location
  tags     = local.tags
}
