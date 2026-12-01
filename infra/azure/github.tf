# GitHub Actions signs in to Azure with its OIDC token. No client secret and
# no storage key exist anywhere: a federated credential on a managed identity
# trusts tokens whose subject matches exactly, and nothing else.
#
# An exact subject cannot say "main only" for the deploy job: a job that uses
# the `production` environment gets the subject
# `repo:<owner>/<repo>:environment:production`, which names no branch. So the
# branch is enforced by the environment's deployment-branch rule (main only,
# set once with `gh api`, see README.md), and by deploy.yml's own guards.

locals {
  github_issuer   = "https://token.actions.githubusercontent.com"
  github_audience = ["api://AzureADTokenExchange"]
}

resource "azurerm_federated_identity_credential" "deployer" {
  name                = "github-production"
  resource_group_name = azurerm_resource_group.main.name
  parent_id           = azurerm_user_assigned_identity.main["deployer"].id
  issuer              = local.github_issuer
  audience            = local.github_audience
  subject             = "repo:${var.github_repository}:environment:production"
}

# The regression gate reads the corpus on pushes to main and on pull requests
# from this repository (fork PRs get no token at all).
resource "azurerm_federated_identity_credential" "gate" {
  for_each = {
    main         = "repo:${var.github_repository}:ref:refs/heads/main"
    pull-request = "repo:${var.github_repository}:pull_request"
  }
  name                = "github-${each.key}"
  resource_group_name = azurerm_resource_group.main.name
  parent_id           = azurerm_user_assigned_identity.main["gate"].id
  issuer              = local.github_issuer
  audience            = local.github_audience
  subject             = each.value
}

# Deploying: roll the api and the sandbox job to a new image, nothing more.
resource "azurerm_role_assignment" "deployer_rolls" {
  for_each = {
    api     = azurerm_container_app.api.id
    sandbox = azurerm_container_app_job.sandbox.id
  }
  scope                = each.value
  role_definition_name = "Contributor"
  principal_id         = azurerm_user_assigned_identity.main["deployer"].principal_id
}

# An app update re-sends the api's identity, which Azure checks the caller
# may assign.
resource "azurerm_role_assignment" "deployer_assigns_api_identity" {
  scope                = azurerm_user_assigned_identity.main["api"].id
  role_definition_name = "Managed Identity Operator"
  principal_id         = azurerm_user_assigned_identity.main["deployer"].principal_id
}

# Updating an app or a job is checked against its environment too: the caller
# must be allowed to "join" it.
resource "azurerm_role_definition" "environment_joiner" {
  name        = "${local.name} environment joiner"
  scope       = azurerm_resource_group.main.id
  description = "Place a container app or job in a ci-triage Container Apps environment."

  permissions {
    actions = ["Microsoft.App/managedEnvironments/join/action"]
  }

  assignable_scopes = [azurerm_resource_group.main.id]
}

resource "azurerm_role_assignment" "deployer_joins_environments" {
  for_each = {
    main = azurerm_container_app_environment.main.id
    box  = azurerm_container_app_environment.box.id
  }
  scope              = each.value
  role_definition_id = azurerm_role_definition.environment_joiner.role_definition_resource_id
  principal_id       = azurerm_user_assigned_identity.main["deployer"].principal_id
}

resource "azurerm_role_assignment" "gate_reads_corpus" {
  scope                = azurerm_storage_container.main["corpus"].id
  role_definition_name = "Storage Blob Data Reader"
  principal_id         = azurerm_user_assigned_identity.main["gate"].principal_id
}
