# 0006. GCP: Cloud Run, Cloud SQL, Temporal self-hosted on a VM

Date: 2026-11-29 · Status: superseded by [0011](0011-azure-for-students.md)
(never applied; earlier: accepted as the `managed` shape, cost model superseded
by [0010](0010-free-tier-default.md))

## Context

v1 runs on a laptop behind a tunnel. v2 needs a public webhook endpoint, a
long-running worker, an isolated place to run untrusted code, a database for
Temporal, and secrets, all in Terraform.

## Decision

GCP (`infra/terraform/`):

| piece | where | why |
| --- | --- | --- |
| webhook intake | Cloud Run service, public, scales to zero | stateless; authenticated by the HMAC signature |
| worker | Cloud Run service, no ingress, min 1 instance, CPU always allocated | a Temporal worker long-polls, so it cannot scale to zero |
| Temporal server | one `e2-small` VM, private IP only, port 7233 open to the Cloud Run subnet | self-hosting teaches more; state is in Cloud SQL, so the VM is replaceable |
| database | Cloud SQL Postgres 16, private IP, TLS only, PITR | Temporal's persistence and visibility; the app keeps no tables |
| captures | Cloud Storage, mounted into the worker with FUSE | the code reads a directory as it does locally |
| sandbox | Cloud Run Job | see 0007 |
| secrets | Secret Manager, values added outside Terraform | no credential in a `.tf` file, a plan or the state |

## Alternatives

- **AWS ECS Fargate.** Fits long-polling workers better than Cloud Run, with
  more networking to set up. Every piece above has a direct equivalent.
- **Temporal Cloud.** Removes the VM and its database from the bill and from
  operations; the code is unchanged (`TEMPORAL_ADDRESS`, `TEMPORAL_API_KEY`).
  The fallback if self-hosting stalls.
- **GKE.** A non-goal: the same ideas with more operations work.

## Consequences

- About $85 a month before model tokens, most of it the always-on worker
  (~$55). Running the worker on the Temporal VM instead (an `e2-medium`,
  ~$25 for both) gives up the per-service isolation.
- Validated in CI on every change (`terraform fmt`, `validate`); not applied
  yet. The Temporal VM's TLS settings for Cloud SQL are the likeliest
  first-apply failure.
- A monthly budget with alerts at 50%, 90% and 100% (`budget.tf`) is part of
  the first apply.
- Gaps against the design doc: no `modules/` + `envs/dev` split; Terraform is
  applied by hand, CI deploys images only.
