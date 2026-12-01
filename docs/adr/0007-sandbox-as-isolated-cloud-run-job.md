# 0007. The sandbox is a separate Cloud Run Job with a role-less identity

Date: 2026-11-29 · Status: superseded by [0011](0011-azure-for-students.md):
the sandbox is now a Container Apps Job with no identity at all. The reasoning
here (a separate job, nothing shared with the keys) carries over.

## Context

Reproducing a failure checks out a stranger's commit and runs a command a
model may have chosen. Locally that runs in a locked-down Docker container.
On Cloud Run there is no Docker daemon, and the worker is the process holding
the GitHub App key and the model key.

## Decision

Each reproduction is an execution of a separate Cloud Run Job, started by the
worker with per-run overrides (repository, commit, command, and the
reproduction script itself, so the image does not change when the script
does).

- Its service account has no roles except `objectCreator` on one results
  bucket (create only: it cannot read, list or overwrite).
- No VPC access: Temporal and Cloud SQL are not routable from it.
- 15-minute timeout, no retries, 2 CPU and 4 GiB.
- It reports by writing one JSON object; the worker polls for it. The output
  is shown to a reviewer and never cited as evidence.

## Alternatives

- **Docker inside the worker.** Not available on Cloud Run, and it would put
  the untrusted code next to the keys.
- **gVisor on GKE, or a VM per run.** Stronger isolation, including the
  ability to block the metadata server; much more to operate.

## Consequences

- **The metadata server cannot be blocked on Cloud Run Jobs.** Untrusted code
  can always ask it for a token. The design therefore makes that token
  worthless (one create-only permission on one bucket). The design doc's
  escape test now expects "reachable, harmless", not "blocked".
- **Egress is open, not allowlisted.** The design doc requires "egress denied
  except package registries". Cloud Run cannot filter by hostname on its own;
  it needs the job's traffic routed through the VPC to an egress proxy or
  Cloud NGFW with FQDN rules. Not built yet.
- **Results through logs instead of a bucket** would let the job's identity
  hold no role at all. The cost is giving the worker read access to logs.
  Open.
