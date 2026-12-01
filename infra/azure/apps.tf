# Two Container Apps environments, on purpose:
#   - "ci-triage" is in the VNet, so the intake can reach Temporal on the VM's
#     private IP. It holds the api and nothing else.
#   - "ci-triage-box" is not in any VNet, so the sandbox, which runs a
#     stranger's commit and a command a model may have chosen, has no route to
#     the VM, and it has no identity, so there is nothing to steal from IMDS.
# Both run on the Consumption profile, inside the monthly free grant.

resource "azurerm_container_app_environment" "main" {
  name                           = local.name
  location                       = azurerm_resource_group.main.location
  resource_group_name            = azurerm_resource_group.main.name
  infrastructure_subnet_id       = azurerm_subnet.api.id
  internal_load_balancer_enabled = false
  logs_destination               = "azure-monitor"
  tags                           = local.tags

  workload_profile {
    name                  = "Consumption"
    workload_profile_type = "Consumption"
  }
}

# Logs through Azure Monitor, so no workspace key is wired anywhere.
resource "azurerm_monitor_diagnostic_setting" "apps" {
  name                       = "${local.name}-logs"
  target_resource_id         = azurerm_container_app_environment.main.id
  log_analytics_workspace_id = azurerm_log_analytics_workspace.main.id

  enabled_log {
    category_group = "allLogs"
  }
}

resource "azurerm_container_app_environment" "box" {
  name                = "${local.name}-box"
  location            = azurerm_resource_group.main.location
  resource_group_name = azurerm_resource_group.main.name
  tags                = local.tags
}

# --------------------------------------------------------------------------
# api: public, because GitHub delivers webhooks from the internet. Every
# request is authenticated by its HMAC signature; the review endpoints by a
# bearer token. It holds no work, so it scales to zero.
#
# Images are set by CI (`az containerapp update`), not by Terraform, so the
# image is in ignore_changes: an apply never rolls back a deploy.
# --------------------------------------------------------------------------

resource "azurerm_container_app" "api" {
  name                         = "${local.name}-api"
  container_app_environment_id = azurerm_container_app_environment.main.id
  resource_group_name          = azurerm_resource_group.main.name
  revision_mode                = "Single"
  workload_profile_name        = "Consumption"
  tags                         = local.tags

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.main["api"].id]
  }

  dynamic "secret" {
    for_each = toset(["github-webhook-secret", "review-token"])
    content {
      name                = secret.key
      identity            = azurerm_user_assigned_identity.main["api"].id
      key_vault_secret_id = "${azurerm_key_vault.main.vault_uri}secrets/${secret.key}"
    }
  }

  ingress {
    external_enabled           = true
    target_port                = 8080
    allow_insecure_connections = false

    traffic_weight {
      latest_revision = true
      percentage      = 100
    }
  }

  template {
    min_replicas = 0
    max_replicas = 3

    container {
      name    = "api"
      image   = local.image.app
      cpu     = 0.5
      memory  = "1Gi"
      command = ["ci-triage"]
      args    = ["serve", "--engine", "temporal", "--host", "0.0.0.0", "--port", "8080"]

      env {
        name  = "TEMPORAL_ADDRESS"
        value = "${azurerm_network_interface.vm.private_ip_address}:7233"
      }
      env {
        name  = "CI_TRIAGE_MODEL"
        value = var.model
      }
      env {
        name  = "CI_TRIAGE_POST_COMMENTS"
        value = var.post_comments ? "1" : "0"
      }
      # The intake fixes each run's options when it starts the workflow; this
      # turns the reproduce step on (the worker holds the sandbox's own settings).
      env {
        name  = "CI_TRIAGE_SANDBOX"
        value = "aca"
      }
      env {
        name        = "GITHUB_WEBHOOK_SECRET"
        secret_name = "github-webhook-secret"
      }
      env {
        name        = "CI_TRIAGE_REVIEW_TOKEN"
        secret_name = "review-token"
      }

      startup_probe {
        transport = "HTTP"
        path      = "/healthz"
        port      = 8080
      }
    }
  }

  lifecycle {
    ignore_changes = [template[0].container[0].image]
  }

  # The app resolves its Key Vault references at creation.
  depends_on = [azurerm_role_assignment.secret_reader]
}

# --------------------------------------------------------------------------
# sandbox: started by the worker, one execution per reproduction, with the
# repository, commit, command and a result URL passed as overrides.
#
# What it can do:
#   - reach the internet (git fetch, package installs need it)
#   - create one blob, through the SAS URL the worker hands it
# What it cannot do:
#   - reach the VM or Temporal: its environment is in no VNet
#   - present any credential: no managed identity
#   - run long: 15 minutes, then it is killed
#   - retry: a rerun is the worker's decision
# --------------------------------------------------------------------------

resource "azurerm_container_app_job" "sandbox" {
  name                         = local.sandbox_job_name
  location                     = azurerm_resource_group.main.location
  resource_group_name          = azurerm_resource_group.main.name
  container_app_environment_id = azurerm_container_app_environment.box.id
  replica_timeout_in_seconds   = 900
  replica_retry_limit          = 0
  tags                         = local.tags

  manual_trigger_config {
    parallelism              = 1
    replica_completion_count = 1
  }

  template {
    container {
      name   = "sandbox"
      image  = local.image.sandbox
      cpu    = 2
      memory = "4Gi"
    }
  }

  lifecycle {
    ignore_changes = [template[0].container[0].image]
  }
}

# The worker may read and start this one job, and nothing else in Container Apps.
resource "azurerm_role_definition" "sandbox_starter" {
  name        = "${local.name} sandbox starter"
  scope       = azurerm_resource_group.main.id
  description = "Read and start the ci-triage sandbox job, and read its executions."

  permissions {
    actions = [
      "Microsoft.App/jobs/read",
      "Microsoft.App/jobs/start/action",
      "Microsoft.App/jobs/executions/read",
    ]
  }

  assignable_scopes = [azurerm_resource_group.main.id]
}

resource "azurerm_role_assignment" "worker_starts_sandbox" {
  scope              = azurerm_container_app_job.sandbox.id
  role_definition_id = azurerm_role_definition.sandbox_starter.role_definition_resource_id
  principal_id       = azurerm_user_assigned_identity.main["worker"].principal_id
}
