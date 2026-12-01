# Deploying on Azure for Students

Date: 2026-12-01 · Status: approved approach, design for review

## Intent

Get the rebuilt service (Temporal workflow, webhook intake, worker, sandbox)
running live, at the lowest possible cost, for a month of testing. The owner
is a student with no card on a cloud account; Azure for Students gives $100 of
credit for 12 months with no card, which makes it the only route that costs
nothing out of pocket. The GCP Terraform in `infra/terraform` was written for
the same purpose but cannot be applied without a billing account.

What "testing" means here: the deferred items in
[docs/failure-log.md](../../failure-log.md) that need a deployed stack (the
review timer expiring for real, a sandbox escape attempt, a 200-webhook load
test), plus watching live triages in dry run.

## Goals

- The same system as the GCP free shape, on Azure: intake split from the
  worker, Temporal self-hosted with SQLite, sandbox isolated from the keys,
  secrets out of code and state, keyless deploys from GitHub.
- About $4 a month, inside the $100 credit with room to spare.
- `terraform apply` from a laptop, then CI deploys on every push to main.

## Non-goals

- A managed / high-availability shape. Azure gets one shape only.
- Keeping GCP deployable. "Instead" means GCP is removed (see Decisions).
- Changes to the triage logic, the workflow, or the eval.

## Anti-goals (a failure even if it works)

- Any line item that can exceed the credit on its own: NAT gateway (~$32),
  Azure Container Registry (~$5), Bastion, Application Gateway, a Log
  Analytics workspace without a daily cap, any VM size outside the free hours.
- Untrusted sandbox code able to reach Temporal or the worker over the
  network, or holding any credential (it can reach public Azure endpoints, as
  on GCP, but has nothing to present to them).
- A secret value *we set* in a `.tf` file, a plan, the state, an image, or CI
  logs. Keys Azure generates itself are switched off where they can be (see
  Decisions), and the rest are the documented exception.
- The GitHub App posting comments before the deployment has been watched in
  dry run (`post_comments = false` stays the default).

## Constraints

- **Azure for Students.** $100 for 12 months, renewable yearly while a
  student. No card, so spending stops at the credit: services are disabled
  rather than billed. Free hours each month for B1s, B2ats v2 and B2pts v2
  VMs (750 h each), plus free managed-disk and storage allowances. Microsoft
  publishes no country list; the owner must confirm Tunisia at sign-up.
  Student subscriptions may restrict regions or resource providers; the
  region is a variable, checked on first apply.
- **1 GB of RAM on the VM**, as on GCP's e2-micro: the existing memory limits
  (Temporal 320 MB, worker 480 MB, `CI_TRIAGE_CONCURRENCY=1`) carry over.
- **The repository is public**, so images can be public on GitHub's registry
  and pulled without credentials.
- Personal project: nothing on the agency's Azure or GitHub accounts.

## Approaches considered

| | what | cost | verdict |
|---|---|---|---|
| **A. VM + Container Apps** | VM for Temporal and worker; Container Apps for intake and sandbox | ~$4/month (public IP) | **chosen** |
| B. Everything on one VM | intake behind a reverse proxy, sandbox as a container on the VM | ~$4/month (still needs the IP) | not cheaper; brings back lost webhooks during a restart (failure log, 29 Nov) and puts untrusted code beside the keys |
| C. All serverless | Temporal and worker as always-on Container Apps | well over the free grant | always-on replicas are billed; Temporal's SQLite cannot safely live on Azure Files (SMB) |

The owner chose A, and accepted ~$4/month for this month of testing.

## Design

```
GitHub ──webhook──▶ Container App  api        env "ci-triage" (VNet, consumption)
                        │ gRPC 7233, private IP
                        ▼
                    VM B2ats v2 (public IP for egress only; inbound closed)
                      ├─ Temporal dev server, SQLite on a data disk
                      └─ worker ──▶ GitHub, model provider (direct, via the VM's IP)
                           └──▶ Container Apps Job  sandbox   env "ci-triage-box" (no VNet)
                                   writes its result to one blob through a SAS URL
```

### Pieces, GCP → Azure

| piece | GCP (today) | Azure | monthly |
|---|---|---|---|
| Temporal + worker | e2-micro, COS, cloud-init | **B2ats v2** (x86, 2 vCPU, 1 GB), Ubuntu 24.04 LTS, cloud-init installs Docker; same two systemd units, same memory limits | $0 (free hours) |
| Temporal's disk | separate PD, daily snapshot | separate **64 GB P6 data disk** (outlives the VM); nightly online SQLite backup to Blob, 7 kept | $0 (free disk allowance) + pennies |
| VM egress | Cloud NAT | **Standard static public IP** on the VM; NSG denies all inbound except 7233 from the api subnet | ~$3.65 |
| VM admin access | SSH via IAP | none open; `az vm run-command` for debugging | $0 |
| intake | Cloud Run, scales to 0 | **Container App** `ci-triage-api`, min 0 / max 3, external HTTPS ingress on the managed domain, in a VNet-integrated environment (workload-profiles env, Consumption profile, /27 subnet) | $0 (free grant) |
| sandbox | Cloud Run Job, own SA | **Container Apps Job** `ci-triage-sandbox`, manual trigger, 2 vCPU / 4 GiB, 900 s timeout, 0 retries, in a **second environment with no VNet**, and **no managed identity** | $0 (grant covers ~100 15-min runs) |
| sandbox result | bucket, objectCreator role | worker mints a **user-delegation SAS** for one blob (create + write only, ~20 min expiry) and passes the URL in the execution's env; the sandbox has no identity at all | pennies |
| images | Artifact Registry | **ghcr.io**, public packages, pushed by `GITHUB_TOKEN` | $0 |
| secrets | Secret Manager | **Key Vault** (RBAC mode); the api reads its two through Container Apps Key Vault references; the worker reads its own on the VM through the managed identity, into `/run` as today | pennies |
| identities | one SA per runtime | **user-assigned managed identities**: `api` (2 secrets), `worker` (its secrets; start the sandbox job; delegation key + write on the results container), `deployer`, `gate`. The VM runs as `worker` | $0 |
| CI → cloud | Workload Identity Federation | **federated credentials on managed identities** (no app registration, no client secret): `deployer` trusts only the `production` environment on main; `gate` trusts this repo's push-to-main and pull_request subjects | $0 |
| corpus for the gate | bucket | container `corpus` in the same storage account; `gate` has Blob Data Reader on it | pennies |
| logs | Cloud Logging | one Log Analytics workspace with a **daily cap** (~0.15 GB) to stay in the free 5 GB/month; VM logs stay in journald | $0 |
| budget | billing budget, $100 default | **subscription budget, $5** (expected spend ~$4), alerts at 50/90/100% ($2.50, $4.50, $5); plus the student credit's own hard stop | $0 |
| Terraform state | GCS bucket | `azurerm` backend, a storage account created by hand once (as on GCP) | pennies |

### Code changes

- `src/ci_triage/aca_sandbox.py`: `ContainerAppsJobSandbox`, the
  counterpart of `cloudrun_sandbox.py`. Gets a token from the VM's IMDS for
  the worker identity; mints the SAS; starts an execution of the job through
  the ARM REST API with env overrides; polls the blob until it exists or the
  timeout passes. Same `Reproduction` results, same patch size check (sized
  to the Container Apps override limit, base64 included). Selected by
  `CI_TRIAGE_SANDBOX=aca`.
- `sandbox/entry.py`: upload to a SAS URL (`RESULT_URL`) instead of minting
  a GCP token. Keeps `clip()`.
- `cloudrun_sandbox.py` and its tests are deleted with the GCP infra.

### CI changes

- `deploy.yml`: build and push the three images to ghcr (`packages: write`),
  log in to Azure with `azure/login` (OIDC, `deployer` identity), update the
  api app and the sandbox job to the new tag. The worker on the VM keeps
  pulling `:latest` every 5 minutes; the intake update waits for it, as now.
  The fork-PR guard added on 30 Nov stays.
- `ci.yml`: the regression gate logs in as `gate` and downloads the corpus
  with `az storage blob download --auth-mode login`; the `terraform` job
  validates `infra/azure` instead of `infra/terraform`.

### Decisions

- **GCP is removed, not kept alongside.** `infra/terraform` and
  `cloudrun_sandbox.py` are deleted (git history keeps them). ADRs 0006, 0007,
  0009 and 0010 are marked *superseded by 0011*, not deleted. New
  **ADR 0011** records this move and why (no card; cost table above).
  README, `infra/README.md` → `infra/azure/README.md`, system-design.md and
  TEMPORAL.md are updated where they name GCP.
- **The sandbox gets no identity.** On GCP it had one role; on Azure a SAS
  URL scoped to one blob is narrower still, and a job with no identity has
  nothing to steal from IMDS.
- **The sandbox's environment has no VNet**, so it cannot route to the VM.
  The api's environment needs the VNet to reach Temporal on a private IP.
- **First deploy is by hand** (as on GCP): images pushed, secrets set with
  `az keyvault secret set`, then `terraform apply`; CI takes over after.
- **Generated keys.** The storage account has shared-key access disabled;
  the provider and the state backend authenticate with Entra ID
  (`storage_use_azuread`, `use_azuread_auth`). The Container Apps
  environment sends logs with destination `azure-monitor` and a diagnostic
  setting into the workspace, so no workspace key is wired anywhere, and the
  workspace has local auth disabled. Whatever key attributes the provider
  still records in state are unusable with key auth off; `infra/azure/README.md`
  names them as the exception, as the GCP README named the DB password.
- **"Deployer only from main"** is enforced in two places, since an Azure
  federated credential matches only the exact subject
  (`repo:<owner>/<repo>:environment:production`, which carries no branch): the
  `production` environment gets a deployment-branch rule allowing `main`
  only, set once by hand with `gh api` and documented in the README (no
  GitHub provider in Terraform, so no extra token on the laptop); and the
  deploy workflow's own guards (push to this repository, from 30 Nov) stay.

## Scope of this build

- **In:** everything needed for the stack to run live in dry run and for CI
  to deploy it.
- **The regression gate is rewired, not switched on.** It stays skipped until
  its variable is set. Switching it on (uploading the corpus, deciding on a
  separate `GATE_GROQ_API_KEY` so a cold sweep does not spend the live
  service's quota) is a separate decision for later.
- **The deployed failure tests are a follow-up**, run after this build. The
  load test there means the intake: 200 signed webhooks in a minute, all
  accepted, de-duplicated, none lost; triages may queue or park on 429s. The
  sandbox escape test starts the job directly with hostile commands, not
  through a triage. Neither needs a test mode in the worker.

## Left to the builder

- Exact region: the nearest one where the student subscription allows B2ats
  v2, Container Apps workload-profile environments and Key Vault (France
  Central or West Europe first). Verify on the first plan.
- Whether the free VM hours apply to B2ats v2 in that region; fall back to
  B1s (same RAM) if not.
- The Container Apps env-override size limit, and therefore the patch cap.
- The nightly backup mechanism (sqlite3 online backup from a systemd timer is
  the expected route).
- Resource names, tags, variable names, output names.

## Rollout and teardown

1. Owner signs up for Azure for Students and confirms the subscription.
2. Hand steps: state storage account, `terraform init`, apply secrets'
   vault, set secret values, push first images, full apply.
3. Point the GitHub App's webhook at the api's URL. Dry run.
4. (Follow-up, see Scope) Run the deployed failure tests; log them in the
   failure log.
5. At month's end the owner decides: keep running (~$4/month) or
   `terraform destroy`.
