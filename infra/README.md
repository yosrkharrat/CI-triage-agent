# Deploying ci-triage on GCP

Everything is in `terraform/`. Nothing here has been applied yet: it has not
met a real project, so expect the first `apply` to surface a mistake or two
(the Temporal VM's TLS settings for Cloud SQL are the likeliest; see below).

```
GitHub ──webhook──▶ Cloud Run  api      public, HMAC-checked, scales to zero
                        │ start / update / query
                        ▼
                    VM  Temporal  ◀── long-poll ──  Cloud Run  worker   no ingress, CPU always on
                        │ private IP                     │  │
                        ▼                                │  └──▶ Cloud Run Job  sandbox
                    Cloud SQL Postgres 16 (private IP)   │        own SA, one role, no VPC
                                                         └──▶ GCS captures (FUSE mount)
```

| piece | why it is shaped this way |
| --- | --- |
| **api** | Holds no work, so it can restart, scale or die without touching a triage. Public because GitHub delivers from the internet; every request is authenticated by its signature. |
| **worker** | A Temporal worker long-polls, so it needs CPU between requests (`cpu_idle = false`) and at least one instance. It holds the GitHub App key and the model key, and nothing can reach it. |
| **Temporal** | Self-hosted on one `e2-small` VM, private IP only, frontend port open to the Cloud Run subnet alone. The VM is a single point of failure for scheduling, not for data: all state is in Cloud SQL. Swap for Temporal Cloud by setting `TEMPORAL_ADDRESS` and `TEMPORAL_API_KEY` and deleting `temporal.tf`. |
| **Cloud SQL** | Temporal's persistence and visibility. The app keeps no tables of its own: a run's state is its workflow history. Private IP, TLS only, PITR on. |
| **sandbox** | A Cloud Run Job, so a stranger's code never runs in the process holding the keys. Its service account can create objects in one bucket and nothing else, it has no VPC route, 15 minutes and no retries. |
| **secrets** | Secret Manager containers from Terraform; values added by hand, so no credential is in a `.tf` file, a plan or the state (the generated DB password is the one exception). Each secret is readable by one service account. |
| **CI → GCP** | Workload Identity Federation. No service-account key exists. Only `main`, after CI passes, can become the deployer; any workflow in the repo can read the eval corpus; fork PRs get no token at all. |

## First deploy

```bash
# 0. One-time: a bucket for Terraform state.
gcloud storage buckets create gs://$PROJECT-tfstate --location=europe-west1 \
  --uniform-bucket-level-access --public-access-prevention
gcloud storage buckets update gs://$PROJECT-tfstate --versioning

cd infra/terraform
terraform init -backend-config="bucket=$PROJECT-tfstate"

# 1. Everything but the services, so the secrets exist before anything reads them.
terraform apply -var project_id=$PROJECT -var github_repository=owner/CI-triage-agent \
  -var github_app_id=123456 \
  -target=google_secret_manager_secret.app -target=google_artifact_registry_repository.images

# 2. Secret values, by hand.
printf %s "$WEBHOOK_SECRET" | gcloud secrets versions add ci-triage-github-webhook-secret --data-file=-
printf %s "$REVIEW_TOKEN"   | gcloud secrets versions add ci-triage-review-token --data-file=-
gcloud secrets versions add ci-triage-github-app-private-key --data-file=app.pem
printf %s "$GROQ_API_KEY"   | gcloud secrets versions add ci-triage-model-api-key --data-file=-
printf %s "$LF_PUBLIC"      | gcloud secrets versions add ci-triage-langfuse-public-key --data-file=-
printf %s "$LF_SECRET"      | gcloud secrets versions add ci-triage-langfuse-secret-key --data-file=-

# 3. Push a first image (CI does this from then on), then the rest.
docker build -t $REGISTRY/app:latest . && docker push $REGISTRY/app:latest
docker build -t $REGISTRY/sandbox:latest sandbox && docker push $REGISTRY/sandbox:latest
terraform apply -var ...   # same vars as step 1
```

Then, in the repository's Actions variables: `GCP_REGION`, `GCP_REGISTRY`,
`GCP_WORKLOAD_IDENTITY_PROVIDER`, `GCP_DEPLOYER_SA` (from `terraform output`),
and an environment named `production`. For the regression gate,
`CI_TRIAGE_CORPUS_BUCKET` plus a `GATE_GROQ_API_KEY` secret, and the corpus:

```bash
tar czf - fixtures | gcloud storage cp - gs://$(terraform output -raw corpus_bucket)/corpus.tar.gz
```

Point the GitHub App's webhook at `terraform output webhook_url`. Comments stay
off (`post_comments = false`) until the deployment has been watched in dry run.

## What to check on the first apply

- **Temporal ↔ Cloud SQL TLS.** The instance only accepts encrypted
  connections; the VM passes `SQL_TLS_ENABLED=true` and
  `SQL_HOST_VERIFICATION=false` to the `auto-setup` image. If the schema setup
  fails, `journalctl -u temporal` on the VM (SSH through IAP) says why.
- **`auto-setup` is the quick path.** It creates the schema on first boot and
  is not what Temporal recommends for production. The next step is the plain
  `temporalio/server` image with the schema applied once by `temporal-sql-tool`.
- **Cloud Storage FUSE** mounts need the `gcs` volume type, which is GA on
  Cloud Run's second-generation environment.

## What it costs, roughly (europe-west1, list prices)

| | per month |
| --- | --- |
| worker: 1 vCPU, 2 GiB, always allocated | ~$55 |
| Cloud SQL `db-f1-micro` + 10 GB | ~$12 |
| Temporal VM `e2-small` | ~$13 |
| Cloud NAT, storage, api at idle | ~$5 |
| **total, before model tokens** | **~$85** |

The worker is most of it. The cheaper shape is to run the worker as a second
container on the Temporal VM (an `e2-medium` holds both for ~$25 together), at
the price of the per-service isolation above. Temporal Cloud's credits would
remove the VM and the database from the bill entirely.
