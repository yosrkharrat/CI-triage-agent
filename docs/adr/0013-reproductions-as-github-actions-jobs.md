# 0013. Reproductions run as GitHub Actions jobs, after the verdict only

Date: 2026-12-06 · Status: accepted. Follows [0012](0012-run-on-the-mac-until-a-cloud-is-available.md),
which turned reproductions off on the Mac.

## Context

A reproduction reruns a failed step at its commit and says whether the failure
happens again. It is what turns a verified diagnosis into a checked one. It
runs a stranger's code, and a command a model may have chosen, so it cannot run
on the owner's Mac, which holds the GitHub token and the model key (0012). The
cloud designs ran it as a Cloud Run Job (0007) or a Container Apps Job (0011),
neither of which can be applied.

Two more things came out of looking at what a reproduction actually runs:

- It ran only the failed step's script. A fresh machine has none of what the
  job's earlier steps installed, so `pytest -v` fails with "command not found",
  and that was counted as reproduced. Of the 43 captured runs, 39 have a
  failing `run:` step, and most of those need earlier steps to have run.
- The agent could also call the sandbox while diagnosing. Each try costs model
  requests, and the free tier already ends some runs at the 12-request budget
  (failure log, 5 Dec).

## Decision

- **A GitHub Actions run per reproduction**, in a separate public repository
  (`yosrkharrat/ci-triage-sandbox`) that holds no secrets, with
  `permissions: {}`. The workflow is `sandbox/github/reproduce.yml`. The worker
  dispatches it with the inputs and a fresh id, finds the run by its
  `run-name`, waits up to 25 minutes, cancels it after that, and reads a
  `result.json` artifact. That file is written by untrusted code, so it is
  checked for size before it is downloaded and unpacked, and for shape before
  it is believed. Backend: `CI_TRIAGE_SANDBOX=gha`.
- **After the verdict only.** On the Temporal engine, a configured sandbox
  checks a verified regression or flaky verdict once it is given. The agent
  gets the sandbox as a tool only with `CI_TRIAGE_SANDBOX_TOOL=1`.
- **Setup is replayed.** The failed job's earlier `run:` steps run first, in
  every backend. A setup that fails is reported as `setup failed at setup`. An
  exit of 127 (the command was not found) is reported as `command-not-found`.
  Neither is ever counted as reproduced. The sandbox job sets up Python 3.12
  itself, before anything untrusted runs.

## Alternatives

- **Read the result from the job log.** No artifact needed, but the untrusted
  command writes to the same log and could forge the markers.
- **`repository_dispatch`.** A free-form payload, but no `run-name` bound to an
  input, so the worker could not tell its run from another.
- **Docker on the Mac.** Already rejected in 0012.
- **Replay `uses:` steps too.** They are actions, not scripts. Only Python is
  provided; anything else gets what `ubuntu-latest` ships.

## Consequences

- Only public repositories can be reproduced: cloning a private one would
  need a token in the job.
- Every reproduction's log is public, in the sandbox repository.
- Each reproduction waits for a runner, about one to three minutes before the
  step even starts, and the run waits for the reproduction before it goes to
  review or is posted: up to 25 minutes, usually a few. That is deliberate. A
  reviewer then sees whether the failure happened again before approving.
- "Reproduced" means the command failed again after the setup succeeded. It
  does not check that it failed the same way: a missing service container, a
  job-level `env:` or a different working directory can make it fail for
  another reason. Checking the failure against the verdict's cited lines is
  left for later.
- Each setup step runs in a shell of its own from the checkout, as GitHub runs
  it. Variables and PATH entries a step writes to `$GITHUB_ENV` and
  `$GITHUB_PATH` reach the command; multi-line values do not.
- Replaying setup steps from composite actions (scripts under
  `$GITHUB_ACTION_PATH`) fails, and is reported as a setup failure: honest, but
  no answer. Projects whose tools come from `uses:` steps (poetry,
  pre-commit) report `command-not-found`.
- Minutes are free for a public repository.
