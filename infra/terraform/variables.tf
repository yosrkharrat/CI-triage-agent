variable "project_id" {
  description = "The GCP project everything is created in. Nothing outside it is touched."
  type        = string
}

variable "region" {
  description = "Region for Cloud Run, Cloud SQL and the Temporal VM."
  type        = string
  default     = "europe-west1"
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
  description = "Temporal server image for the self-hosted VM. Pin it; auto-setup creates the schema on first boot."
  type        = string
  default     = "temporalio/auto-setup:1.27.2"
}

variable "db_tier" {
  description = "Cloud SQL machine tier. The smallest shared-core tier is enough for one Temporal history shard set."
  type        = string
  default     = "db-f1-micro"
}

variable "worker_min_instances" {
  description = "Workers kept running. A Temporal worker long-polls, so 0 means nothing is triaged until one is started."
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
