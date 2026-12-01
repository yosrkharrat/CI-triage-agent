# Logs for the two Container Apps environments, capped well inside the free
# 5 GB a month. The VM's logs stay in journald.

resource "azurerm_log_analytics_workspace" "main" {
  name                         = local.name
  location                     = azurerm_resource_group.main.location
  resource_group_name          = azurerm_resource_group.main.name
  sku                          = "PerGB2018"
  retention_in_days            = 30
  daily_quota_gb               = 0.15
  local_authentication_enabled = false
  tags                         = local.tags
}

# Alerts only: it stops nothing. The student credit is the hard stop.
resource "azurerm_consumption_budget_subscription" "monthly" {
  name            = "${local.name}-monthly"
  subscription_id = "/subscriptions/${var.subscription_id}"
  amount          = var.monthly_budget
  time_grain      = "Monthly"

  time_period {
    start_date = var.budget_start
  }

  dynamic "notification" {
    for_each = [50, 90, 100]
    content {
      enabled        = true
      threshold      = notification.value
      operator       = "GreaterThanOrEqualTo"
      threshold_type = "Actual"
      contact_emails = [var.budget_email]
    }
  }
}
