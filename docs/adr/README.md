# Architecture decision records

One file per decision that shaped v2, in the order they were made. Each says
what was decided, what else was on the table, and what it costs. A decision
that is reversed gets a new record that supersedes the old one; the old one
stays.

| # | decision | status |
| --- | --- | --- |
| [0001](0001-measure-before-changing.md) | Measure v1's failure behaviour before changing it | accepted |
| [0002](0002-temporal-for-durable-execution.md) | Temporal replaces the SQLite queue | accepted |
| [0003](0003-typed-failures.md) | One `classify()` turns every exception into a typed failure | accepted |
| [0004](0004-review-as-workflow-update.md) | The human review gate is a workflow update, not a signal | accepted |
| [0005](0005-regression-gate-on-confidence-interval.md) | The eval gate fails on a significant drop, not a fixed one | accepted |
| [0006](0006-gcp-cloud-run-self-hosted-temporal.md) | GCP: Cloud Run, Cloud SQL, Temporal self-hosted on a VM | accepted as the managed shape; cost model superseded by 0010 |
| [0007](0007-sandbox-as-isolated-cloud-run-job.md) | The sandbox is a separate Cloud Run Job with a role-less identity | accepted, egress allowlist pending |
| [0008](0008-traces-over-otlp.md) | Traces go out over OTLP; Langfuse is a configuration, not a dependency | accepted |
| [0009](0009-keyless-deploys.md) | CI reaches GCP through workload identity federation only | accepted, not yet applied |
| [0010](0010-free-tier-default.md) | The free tier is the default shape; the managed shape is a switch | accepted, not yet applied |
| [0012](0012-run-on-the-mac-until-a-cloud-is-available.md) | Run on the owner's Mac until a cloud is available (0011, Azure, is on the `azure-deploy` branch) | accepted |
| [0013](0013-reproductions-as-github-actions-jobs.md) | Reproductions run as GitHub Actions jobs, after the verdict only | accepted |
| [0014](0014-improve-through-releases-not-self-written-memory.md) | The agent improves through versioned releases, never by writing its own memory; every report and trace names its prompt and code version | accepted |
| [0015](0015-delegation-as-a-detached-child-workflow.md) | Delegation is a detached child workflow, one per pull request, moved by signals | accepted, not yet run end to end |
