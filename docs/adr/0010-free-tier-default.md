# 0010. The free tier is the default shape; the managed shape is a switch

Date: 2026-11-29 · Status: superseded by [0011](0011-azure-for-students.md)
(never applied: GCP needs a billing account). Earlier: supersedes the cost
model of [0006](0006-gcp-cloud-run-self-hosted-temporal.md), not its pieces.

## Context

The managed design (0006) costs about $85 a month, most of it an always-on
worker on Cloud Run (~$55) and Cloud SQL (~$12), whether or not a single run
fails. This is a personal portfolio project: it should keep running, with a
live URL, long after any trial credits are spent. GCP's always-free allowances
cover Cloud Run within limits, 5 GB of storage, and one e2-micro VM in three
US regions; they cover no Cloud SQL and nothing like an always-on Cloud Run
instance.

## Decision

`var.shape` chooses between two shapes of the same system, `free` by default.

| piece | free | managed |
| --- | --- | --- |
| webhook intake | Cloud Run, scales to zero | same |
| sandbox | Cloud Run Job | same |
| Temporal server | dev server on an **e2-micro**, SQLite on its disk | server on an e2-small, **Cloud SQL Postgres** |
| worker | a container **on the same VM**, 1 triage at a time | Cloud Run, CPU always on, min 1 |
| captures | the VM's disk | a mounted Cloud Storage bucket |
| region | us-central1 (free VM regions only, enforced) | any |
| deploy of the worker | the VM pulls `:latest` every 5 minutes | `gcloud run services update` |
| cost | ~$3–5 a month (Cloud NAT; the rest is inside free allowances) | ~$85 a month |

In the free shape the VM runs as the worker's service account, so it holds
exactly the worker's permissions and no more. Its disk is a separate resource
that outlives the VM, with a daily snapshot kept for 7 days, because the disk
is Temporal's database. The Temporal binary comes from our own image, built
from a release pinned by version and SHA-256.

## Alternatives

- **Managed only, paused between sessions.** Simpler: one shape. Costs ~$85 a
  month whenever it is on, and nothing once the trial ends unless it is torn
  down, so there is no lasting demo.
- **A public IP on the VM instead of Cloud NAT.** About $3.65 a month against
  about $1, and an address on the internet.
- **Temporal Cloud.** Removes the VM entirely; needs credits or a paid plan.

## Consequences

- The free shape gives up what the original brief asked of the deployment:
  managed Postgres, and separate identities for Temporal and the worker. The
  managed shape keeps both, one variable away, and is the one to measure
  failure behaviour on while credits last.
- `temporal server start-dev` is one process with SQLite and no replication;
  Temporal does not recommend it for production. A VM loss means restoring
  from the last daily snapshot, losing up to a day of run history.
- 1 GB of memory for COS, Temporal and the Python worker together. Each
  container has a hard limit (320 MB and 480 MB) so the one that outgrows it is
  restarted alone. Whether the worker fits is the first thing to check after
  the first apply.
- A pull-based deploy means CI cannot see when the worker has rolled; the
  deploy waits five minutes before updating the intake, to keep the
  worker-first order.
- Comparing the two shapes on the same failure tests becomes a measurement in
  its own right: SQLite on one small VM against Cloud SQL.
