# Deploying ci-triage on GCP

Everything is in `terraform/`, in one of two shapes chosen by `var.shape`
([ADR 0010](../docs/adr/0010-free-tier-default.md)). CI checks it on every
change (`fmt`, `validate`); it has not been applied to a real project yet, so
expect the first `apply` to surface a mistake or two.

**`free` (default): about $3–5 a month.** Inside GCP's always-free
allowances except Cloud NAT. US regions only (`us-central1` by default).

```
GitHub ──webhook──▶ Cloud Run  api        public, HMAC-checked, scales to zero
                        │ start / update / query
                        ▼
                    VM e2-micro (private IP)
                      ├─ Temporal dev server, SQLite on the VM's disk (daily snapshot)
                      └─ worker ──▶ GitHub, model provider (through Cloud NAT)
                           └──▶ Cloud Run Job  sandbox   own SA, one role, no VPC
```

**`managed`: about $85 a month.** Temporal on an e2-small backed by Cloud SQL
Postgres (private IP, TLS, PITR); the worker on Cloud Run with CPU always on;
captures on a mounted bucket. The shape to run failure tests on while trial
credits last.

| piece | why it is shaped this way |
| --- | --- |
| **api** | Holds no work, so it can restart, scale or die without touching a triage. Public because GitHub delivers from the internet; every request is authenticated by its signature. |
| **Temporal VM** | Private IP only; port 7233 open to the Cloud Run subnet alone; SSH only through IAP. In the free shape it also runs the worker, as the worker's own service account, and its disk outlives it. |
| **worker** | Holds the GitHub App key and the model key; nothing can reach it. Free shape: a container on the VM, deployed by the VM pulling `:latest`. Managed: Cloud Run, `cpu_idle = false`, min 1. |
| **sandbox** | A Cloud Run Job, so a stranger's code never runs in the process holding the keys. Its identity can create objects in one bucket and nothing else, it has no VPC route, 15 minutes and no retries. |
| **secrets** | Secret Manager containers from Terraform; values added by hand, so no credential is in a `.tf` file, a plan or the state (the managed shape's generated DB password is the exception). Each secret is readable by one service account. |
| **budget** | Alerts at 50%, 90% and 100% of `monthly_budget`, on spend *before* credits, so trial credits burning down still alert. |
| **CI → GCP** | Workload Identity Federation. No service-account key exists. Only `main`, after CI passes, can become the deployer; any workflow in the repo can read the eval corpus; fork PRs get no token. |

## Cost, roughly (list prices)

| | free | managed |
| --- | --- | --- |
| Temporal VM | $0 (e2-micro, 30 GB standard disk) | ~$13 (e2-small) |
| worker | $0 (on the VM) | ~$55 (Cloud Run, always on) |
| database | $0 (SQLite on the VM) | ~$12 (Cloud SQL `db-f1-micro`) |
| api, sandbox, buckets, secrets, registry | ~$0–1 within free allowances | ~$2 |
| Cloud NAT | ~$1 + $0.045/GB | same |
| disk snapshots | ~$1 | — |
| **total, before model tokens** | **~$3–5** | **~$85** |

## First deploy (free shape)

All `gcloud` commands go through the `ci-triage` configuration, so the active
one on this machine is never changed:

```bash
export CLOUDSDK_ACTIVE_CONFIG_NAME=ci-triage
export PROJECT=ci-triage-dev-xxxx REGION=us-central1

# 0. Project, billing, a bucket for Terraform state.
gcloud projects create $PROJECT
gcloud billing projects link $PROJECT --billing-account=XXXXXX-XXXXXX-XXXXXX
gcloud config set project $PROJECT
gcloud storage buckets create gs://$PROJECT-tfstate --location=$REGION \
  --uniform-bucket-level-access --public-access-prevention
gcloud storage buckets update gs://$PROJECT-tfstate --versioning

cd infra/terraform
# Terraform authenticates with a short-lived token from that configuration,
# not with the machine-wide application-default credentials.
export GOOGLE_OAUTH_ACCESS_TOKEN=$(gcloud auth print-access-token)
terraform init -backend-config="bucket=$PROJECT-tfstate"

cat > dev.tfvars <<EOF
project_id        = "$PROJECT"
github_repository = "yosrkharrat/CI-triage-agent"
github_app_id     = "123456"
billing_account   = "XXXXXX-XXXXXX-XXXXXX"
EOF

# 1. The budget first, then the secret containers and the registry.
terraform apply -var-file=dev.tfvars -target=google_billing_budget.monthly \
  -target=google_secret_manager_secret.app -target=google_artifact_registry_repository.images

# 2. Secret values, by hand.
printf %s "$WEBHOOK_SECRET" | gcloud secrets versions add ci-triage-github-webhook-secret --data-file=-
printf %s "$REVIEW_TOKEN"   | gcloud secrets versions add ci-triage-review-token --data-file=-
gcloud secrets versions add ci-triage-github-app-private-key --data-file=app.pem
printf %s "$GROQ_API_KEY"   | gcloud secrets versions add ci-triage-model-api-key --data-file=-

# 3. First images (CI does this from then on), then everything else. Built
#    with Cloud Build (no local Docker needed; inside its free daily minutes).
REGISTRY=$REGION-docker.pkg.dev/$PROJECT/ci-triage
for i in app:. sandbox:sandbox temporal:infra/temporal; do
  gcloud builds submit ../../${i#*:} --region=$REGION --tag=$REGISTRY/${i%%:*}:latest
done
terraform apply -var-file=dev.tfvars
```

Then, in the repository's Actions variables: `GCP_REGION`, `GCP_REGISTRY`,
`GCP_WORKLOAD_IDENTITY_PROVIDER`, `GCP_DEPLOYER_SA` (from `terraform output`),
and an environment named `production`. Point the GitHub App's webhook at
`terraform output webhook_url`. Comments stay off (`post_comments = false`)
until the deployment has been watched in dry run.

Switching shape is `-var shape=managed` (plus `-var region=...` if wanted),
and setting the Actions variable `CI_TRIAGE_SHAPE=managed` so deploys roll the
Cloud Run worker.

## What to check on the first apply

- **Free: does the worker fit in memory?** `sudo journalctl -u ci-triage-worker`
  on the VM (SSH through IAP). An OOM restart loop means the 480 MB limit is
  too low for one triage; the fallbacks are a larger free-tier-adjacent VM
  (e2-small, ~$13) or the managed shape.
- **Managed: Temporal ↔ Cloud SQL TLS.** The instance only accepts encrypted
  connections; the VM passes `SQL_TLS_ENABLED=true` and
  `SQL_HOST_VERIFICATION=false` to the `auto-setup` image. `journalctl -u
  temporal` says why if the schema setup fails.
- **`auto-setup` and `start-dev` are the quick paths.** Neither is what
  Temporal recommends for production; the next step is the plain
  `temporalio/server` image with the schema applied by `temporal-sql-tool`, or
  Temporal Cloud.
