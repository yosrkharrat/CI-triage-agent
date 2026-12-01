# 0011. Deploy on Azure for Students instead of GCP

Date: 2026-12-01 · Status: accepted, not yet applied. Supersedes
[0006](0006-gcp-cloud-run-self-hosted-temporal.md),
[0007](0007-sandbox-as-isolated-cloud-run-job.md),
[0009](0009-keyless-deploys.md) and [0010](0010-free-tier-default.md).

## Context

The GCP Terraform (0006, 0010) was written and validated but never applied:
GCP will not run a VM, Cloud Run or Cloud NAT in a project without a billing
account, and a billing account needs a card. The owner is a student without
one. Azure for Students gives $100 of credit a year with no card, free monthly
hours for small VMs, and a hard stop when the credit runs out. That makes it
the only route that costs nothing out of pocket. The goal for now is a month
of live testing: dry-run triages, and the failure tests that need a deployed
stack.

## Decision

The same system as GCP's free shape, piece by piece, at about $4 a month:

| piece | GCP (superseded) | Azure |
| --- | --- | --- |
| Temporal + worker | e2-micro VM | B2ats v2 VM (free hours), Ubuntu, same systemd units and memory limits |
| VM egress | Cloud NAT | a static public IP, inbound closed (~$3.65, the main cost) |
| intake | Cloud Run | Container App, scales to zero, VNet-integrated environment |
| sandbox | Cloud Run Job, one-role service account | Container Apps Job in a second environment with **no VNet and no identity**; reports through a create-only SAS for one blob |
| images | Artifact Registry | ghcr.io, public |
| secrets | Secret Manager | Key Vault (RBAC), one identity per secret |
| CI → cloud | workload identity federation | federated credentials on managed identities; `main` enforced by the `production` environment's branch rule |
| budget | $100 alert | $5 alert, plus the credit's hard stop |

There is one shape. The managed shape (Cloud SQL, always-on worker) has no
Azure counterpart: it was never affordable on credits alone.

The sandbox is stricter than on GCP. There it had a service account whose only
role was to create objects, and could mint that account's token from the
metadata server. Here it has no identity at all; the one credential it holds
is a SAS the worker minted for a single blob, which expires half an hour later.

## Alternatives

- **Everything on one VM** (intake behind a proxy, sandbox as a container).
  No cheaper, since the VM needs its public IP either way, and it brings back
  two things the rebuild removed: webhooks lost while the service restarts
  (failure log, 29 Nov), and untrusted code next to the keys.
- **All serverless** (Temporal and the worker as always-on Container Apps).
  Always-on replicas are billed beyond the free grant, and Temporal's SQLite
  cannot safely live on Azure Files.
- **Keep GCP alongside.** Two infrastructures to keep valid for one that runs.
  Git history keeps the GCP Terraform.

## Consequences

- About $4 a month, almost all of it the public IP; inside the credit with
  room for a year.
- Region is whatever the student subscription allows (France Central first).
- The worker's sandbox client changed (`aca_sandbox.py` replaces
  `cloudrun_sandbox.py`) and gained two dependencies, `azure-identity` and
  `azure-storage-blob`, so the SAS signature is not hand-rolled.
- Azure's federated credentials match one exact subject. "Deploy only from
  main" therefore rests on a GitHub environment rule, set by hand, rather than
  on a condition in the cloud's trust policy as on GCP.
