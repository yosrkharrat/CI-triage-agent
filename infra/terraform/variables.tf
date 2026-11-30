variable "project_id" {
  description = "The GCP project everything is created in. Nothing outside it is touched."
  type        = string
}

variable "shape" {
  description = <<-EOT
    free: one e2-micro VM runs the Temporal dev server (SQLite on its disk) and
    the worker; intake and sandbox on Cloud Run. Inside GCP's always-free
    allowances except Cloud NAT, about $3-5 a month.
    managed: Temporal on its own VM backed by Cloud SQL Postgres, the worker on
    Cloud Run. About $85 a month. See docs/adr/0010-free-tier-default.md.
  EOT
  type        = string
  default     = "free"
  validation {
    condition     = contains(["free", "managed"], var.shape)
    error_message = "shape must be free or managed."
  }
}

variable "region" {
  description = "Region for everything. The free e2-micro VM and 5 GB of free storage exist only in us-west1, us-central1 and us-east1."
  type        = string
  default     = "us-central1"
  validation {
    condition     = var.shape != "free" || contains(["us-west1", "us-central1", "us-east1"], var.region)
    error_message = "The free shape needs us-west1, us-central1 or us-east1: the always-free VM and storage exist only there."
  }
}

variable "github_repository" {
  description = "owner/name of the repository whose Actions may deploy, e.g. yosrkharrat/CI-triage-agent."
  type        = string
}

variable "deploy_ref" {
  description = "The only git ref whose workflows may deploy."
  type        = string
  default     = "refs/heads/main"
}

variable "image_tag" {
  description = "Tag of the app and sandbox images to run. CI deploys by changing this."
  type        = string
  default     = "latest"
}

variable "model" {
  description = "provider:model the triage agent uses."
  type        = string
  default     = "groq:openai/gpt-oss-120b"
}

variable "post_comments" {
  description = "Post on pull requests. Off until the deployment has been watched in dry run."
  type        = bool
  default     = false
}

variable "temporal_server_image" {
  description = "managed shape: Temporal server image backed by Cloud SQL. Pin it; auto-setup creates the schema on first boot."
  type        = string
  default     = "temporalio/auto-setup:1.27.2"
}

variable "db_tier" {
  description = "managed shape: Cloud SQL machine tier. The smallest shared-core tier is enough for one Temporal history shard set."
  type        = string
  default     = "db-f1-micro"
}

variable "worker_min_instances" {
  description = "managed shape: Cloud Run workers kept running. A Temporal worker long-polls, so 0 means nothing is triaged until one is started."
  type        = number
  default     = 1
}

variable "github_app_id" {
  description = "The GitHub App's numeric id. Not a secret; its private key is."
  type        = string
}

variable "langfuse_host" {
  description = "Langfuse instance the worker exports traces to (OTLP). Unset keys disable export."
  type        = string
  default     = "https://cloud.langfuse.com"
}

variable "billing_account" {
  description = "Billing account id (XXXXXX-XXXXXX-XXXXXX) the budget alerts are set on."
  type        = string
}

variable "monthly_budget" {
  description = "Monthly budget, in budget_currency. Alerts at 50%, 90% and 100%."
  type        = number
  default     = 100
}

variable "budget_currency" {
  description = "Currency of the billing account."
  type        = string
  default     = "EUR"
}
