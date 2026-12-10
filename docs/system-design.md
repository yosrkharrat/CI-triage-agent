# System design: ci-triage v2

ci-triage reads a failed GitHub Actions run, decides why it is red, and cites
the log lines that prove it. Every citation is checked against the real log,
and a verdict resting on a quote the log does not contain is never posted.
v2 runs that pipeline as one Temporal workflow per failed run, on GCP, with
typed contracts between every step. This document describes the system as
built; the decisions behind it are in [adr/](adr/README.md), and what
Temporal changed, measured, is in [TEMPORAL.md](../TEMPORAL.md).

## Components

```
                 GitHub ──workflow_run webhook──▶ ┌─────────────┐
                                                  │ intake (API)│  verify HMAC, start workflow
   reviewer ──approve/reject (bearer token)─────▶ │ Cloud Run   │  update / query
                                                  └──────┬──────┘
                                                         │ gRPC
                                                  ┌──────▼──────┐      ┌──────────────┐
                                                  │  Temporal   │─────▶│  Cloud SQL   │
                                                  │  server, VM │      │  Postgres 16 │
                                                  └──────▲──────┘      └──────────────┘
                                                         │ long-poll
   model provider ◀──── diagnose ─────────────── ┌───────┴──────┐ ───▶ GCS: captures, verdict cache
   GitHub API     ◀──── capture, find PR, post ── │    worker    │
                                                  │  Cloud Run   │ ───▶ Cloud Run Job: sandbox
                                                  └──────────────┘        (role-less, no VPC)
```

Two shapes deploy this ([ADR 0010](adr/0010-free-tier-default.md)). The
default, `free`, puts Temporal (the dev server, SQLite on disk) and the worker
together on one e2-micro VM, inside GCP's always-free allowances. `managed`,
drawn above, splits them: Temporal on Cloud SQL, the worker on Cloud Run.

| component | runs | holds | reaches |
| --- | --- | --- | --- |
| intake | `ci-triage serve --engine temporal` | nothing; it can restart or scale freely | Temporal |
| worker | `ci-triage worker` | GitHub App key, model key | Temporal, GitHub, model, GCS, sandbox job |
| Temporal | `temporalio/auto-setup` on a VM | every run's state, as workflow histories | Cloud SQL |
| sandbox | Cloud Run Job, one execution per reproduction | nothing | the internet; one results bucket (create only) |
| dashboard | Next.js (`dashboard/`) | the review token, server side | the intake |

## A run, end to end

1. **Intake.** GitHub delivers `workflow_run.completed`. The intake checks the
   `X-Hub-Signature-256` HMAC, keeps failed conclusions only, and starts
   workflow `triage/<repo>/<run_id>/<attempt>` with `REJECT_DUPLICATE`. A
   redelivery, or a second envelope about the same attempt, is refused by the
   server and answered `duplicate`. A re-run is a new attempt and a new
   workflow.
2. **Capture** (activity). Run metadata, jobs, logs, diff and history are
   fetched from GitHub into `captures/attempt-<n>/<repo>__<run>/`. Keyed on
   the attempt and never overwritten, so the citation check later reads the
   exact bytes the model was shown. Only the path enters the workflow
   history, never the logs.
3. **Diagnose** (activity, heartbeating). The pydantic-ai agent reads the
   capture through three tools (`get_logs`, `get_diff`, `test_history`) and
   returns a typed `Verdict`: category, confidence, summary, reasoning, and
   citations (log path, line range, verbatim quote). An output validator
   checks every citation before the verdict is accepted and sends failing
   ones back to the model, up to twice. The answer is cached under a hash of
   every input the model saw.
4. **Verify citations** (activity). Every quote is looked up again at its
   coordinates. Never cached, never skipped: this decides whether anything
   may be posted.
5. **Reproduce** (activity, optional). For a regression or a flake, rerun the
   failing step at the commit in the sandbox job. Shown to the reviewer,
   never cited.
6. **Decide** (workflow code, pure). `decide()`, unchanged from v1: a failed
   citation or a low-confidence, `unknown` or fix-proposing verdict waits for
   review; otherwise it is posted if there is an open PR and posting is on.
7. **Review** (workflow update, when needed). The workflow waits on a durable
   timer for `review(decision)`. The update's validator refuses a second
   decision and refuses to approve a failed citation.
8. **Post** (activity). Find the comment carrying the run's hidden marker and
   edit it, or create it. A retried post edits rather than duplicates.
9. **Delegate** (child workflow, when `CI_TRIAGE_DELEGATE` is `review` or
   `auto`). An eligible fix is handed to Claude in a workflow of its own, one
   per pull request, which follows the fix branch's CI until it is fixed,
   given up, or out of time ([TEMPORAL.md](../TEMPORAL.md#delegation), ADR
   0015). It starts before step 7, so approving the delegation can approve
   the diagnosis too.

The workflow's `state` query answers `GET /runs`; its result is the final
`RunState`.

## Contracts

Every activity takes one pydantic model and returns one
(`src/ci_triage/temporal/contracts.py`), through Temporal's pydantic data
converter: `RunRef → Capture → Diagnosis → Citations → Reproduction →
PostRequest/Posted`, with `ReviewDecision` in and `RunState` out.

Failures are typed the same way (`src/ci_triage/failures.py`): every
exception is classified once into a `FailureKind`, and an activity raises it
as an `ApplicationError` whose type is that kind.

| kind | retried | wait |
| --- | --- | --- |
| `quota` | yes | the provider's `retry-after`, else 30 min |
| `provider_down` (5xx, 529, timeout, no connection) | yes | backoff, 5 s doubling to 2 min |
| `github_rate_limited` | yes | until GitHub's reset |
| `github_down` | yes | backoff, 2 s doubling to 5 min |
| `too_large` (413), `bad_output`, `over_budget`, `model_refused`, `github_denied`, `bug` | never | — |

## Guarantees, and what makes each hold

| guarantee | mechanism | tested by |
| --- | --- | --- |
| one triage per run attempt | workflow id = natural key, `REJECT_DUPLICATE` | chaos `duplicate-webhooks`; `test_temporal_intake.py` |
| one comment per run, however many retries | marker-keyed upsert on GitHub | chaos `kill-after-comment` |
| no comment quotes a line not in the log | verify step + `decide()`; the update validator refuses to approve one | `test_temporal.py` |
| a run is decided by one reviewer | update validator; updates handled one at a time | 8 simultaneous approvals, 1 wins |
| a worker crash loses no run | heartbeats; the step is retried on another worker | chaos `kill-mid-triage` |
| a delivery during a worker restart is kept | intake and worker are separate processes | chaos `webhook-while-down` |
| a provider outage or quota does not fail a run | typed failures + retry policies | chaos `model-*`; `test_failures.py` |
| a workflow change cannot silently break runs in flight | replay of a recorded history in CI | `test_temporal_replay.py` |
| one delegation per pull request | delegation workflow id = `delegation/<repo>/<pr>` | `test_temporal_delegation.py` |
| a redelivered fix-branch run is judged once | the delegation records the runs it was sent | `test_temporal_delegation.py` |

## Security

- **Inbound.** The intake is public because GitHub must reach it; every
  webhook is authenticated by its HMAC, review endpoints and `/runs` by a
  bearer token once one is configured.
- **Identities.** One service account per component, each with only what its
  process uses (`infra/terraform/`). Each secret is readable by one service
  account. No secret value is in Terraform.
- **Untrusted code** runs only in the sandbox job: no VPC route, a 15-minute
  limit, and an identity whose only permission is to create one object. The
  metadata server is reachable from it (Cloud Run cannot block it), so its
  token is made worthless rather than unobtainable. Egress allowlisting is
  not built yet (ADR 0007).
- **Prompt injection.** Log quotes reach the PR comment and the Claude fix
  brief fenced and labelled as data. A citation must still match the log
  byte for byte, so injected text cannot make up evidence.
- **CI to cloud.** OIDC federation only; deploys only from main after CI
  passes (ADR 0009).

## Observability

One OpenTelemetry trace per run: Temporal's interceptor spans the workflow and
each activity, and pydantic-ai's spans (model, tokens, tool calls) nest under
`diagnose`. Exported to Langfuse, Logfire or any OTLP backend by environment
(ADR 0008). The eval gate in CI fails a change whose citation rate drops
significantly below the committed baseline (ADR 0005). Every span, eval report
and gate result names the agent it came from: a hash of the prompt, tool
schemas and loop limits, and the commit (ADR 0014). The agent keeps no memory
of its own between runs; it changes only through a reviewed release.

## Capacity

The binding limit is the model's token quota, not the system: one triage is
about 19k tokens over several requests, and a free tier allows about ten a
day. Each worker runs at most `CI_TRIAGE_CONCURRENCY` (default 4) triages at
once; adding workers only helps with quota to spare. GitHub's limit (5,000
requests per hour per installation, about ten per run) is second. Temporal's
own throughput is not a concern at this volume.

## Not built yet

- Delegation on the Temporal engine has not been run end to end on
  ci-triage-demo yet; its workflows are tested against a dev server with stub
  activities, and its rules are the SQLite engine's, which have been.
- Sandbox egress allowlist; Terraform `plan`/`apply` from CI; worker
  versioning for rolling deploys.
- Progress streaming to the dashboard from the workflow, and the review
  "edit" decision.
- The deployed stack: Terraform is written, not applied.
