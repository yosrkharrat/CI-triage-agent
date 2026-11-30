# A hard monthly budget with alerts at 50%, 90% and 100% of it, applied
# before anything that costs money. A budget alerts; it does not stop spend.
# The stop is `terraform destroy` on the dev stack when it is not in use.

resource "google_billing_budget" "monthly" {
  billing_account = var.billing_account
  display_name    = "${local.name} monthly"

  budget_filter {
    projects        = ["projects/${data.google_project.this.number}"]
    calendar_period = "MONTH"
    # Spend before credits. On trial credits the net figure stays near zero
    # until they run out, so a budget on it would never alert while they burn.
    credit_types_treatment = "EXCLUDE_ALL_CREDITS"
  }

  amount {
    specified_amount {
      currency_code = var.budget_currency
      units         = tostring(var.monthly_budget)
    }
  }

  dynamic "threshold_rules" {
    for_each = [0.5, 0.9, 1.0]
    content {
      threshold_percent = threshold_rules.value
      spend_basis       = "CURRENT_SPEND"
    }
  }

  # No all_updates_rule: without one, alerts are emailed to the billing
  # account's admins, which is what is wanted. A rule exists only to add a
  # Pub/Sub topic or a monitoring channel.

  depends_on = [google_project_service.enabled]
}

data "google_project" "this" {
  project_id = var.project_id
}
