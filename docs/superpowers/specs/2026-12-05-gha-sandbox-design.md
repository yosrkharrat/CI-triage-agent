# Reproductions as GitHub Actions jobs

Date: 2026-12-05 · Branch: `gha-sandbox` (off `main`) · Follows ADR 0012

## Why

On the Mac, reproductions are off: they run a stranger's code, and the Mac
holds the keys (ADR 0012). A reproduction is what turns a verified diagnosis
into a checked one: does the failure happen again at that commit? This brings
it back by running each reproduction as a GitHub Actions job in a separate,
public, keyless repo. The owner chose: **only after the verdict**, never as a
tool the agent calls while diagnosing, because that spends model requests the
free tier does not have.

## Goals

- `CI_TRIAGE_SANDBOX=gha` makes the Temporal workflow's `reproduce` step
  dispatch a job to `CI_TRIAGE_SANDBOX_REPO` and record how it ended.
- A reproduction means something: the failing job's earlier `run:` steps are
  replayed as setup first, and a setup failure is reported as one, never as
  "reproduced".
- Nothing new on the Mac runs untrusted code; the job holds no token that can
  write anywhere.

## Non-goals

- The agent's sandbox tool during diagnosis (stays off on the Temporal engine;
  a setting can turn it back on).
- Private repositories (the job would need a token to clone them).
- Replaying `uses:` steps other than Python (the sandbox job sets up Python 3.12
  itself; a Node or Rust project gets what `ubuntu-latest` ships).
- Trying patches (fix plans) through this backend in the live service; the
  backend supports patches, nothing new calls it with one.

## Anti-goals

- A secret in the sandbox repo, or a job token with write permissions.
- A missing tool or a failed install reported as a reproduced failure.
- The worker hanging on a job that never starts or never ends.

## Approaches

| | what | verdict |
|---|---|---|
| **`workflow_dispatch` in a public sandbox repo, result as an artifact** | worker dispatches with inputs (id, repo, sha, setup, command, patch, script), finds the run by its `run-name`, polls it, downloads a `result.json` artifact | **chosen** |
| Result read from the job log | no artifact; parse markers out of the log | the untrusted command writes to the same log and could forge the markers |
| `repository_dispatch` | free-form payload | no run-name binding to an input, so finding the run is guesswork |
| Docker on the Mac | already rejected (ADR 0012) | |

## Design

- **Sandbox repo** (`yosrkharrat/ci-triage-sandbox`, public, no secrets): one
  workflow, `.github/workflows/reproduce.yml`, kept in this repo as
  `sandbox/github/reproduce.yml` and copied there. `permissions: {}`,
  `run-name: reproduce ${{ inputs.id }}`, `timeout-minutes: 20`,
  `ubuntu-latest`. Steps: `actions/setup-python@v5` (3.12); a `run` step that
  runs `REPRO_SCRIPT` from the inputs with Python's `subprocess` (840 s limit),
  patch on stdin, and writes `result.json` (`exit_code`, `timed_out`, `output`
  clipped as `sandbox/entry.py` does); `actions/upload-artifact@v4` with
  `if: always()`, retention 1 day.
- **Setup replay**: `failing_setup()` in `TriageContext` returns the scripts of
  the failed job's `run:` steps before the failing one, read from its log as
  `failing_step` reads the failing one. `REPRO_SCRIPT` takes an optional
  `SETUP` variable, runs it with `bash -e -o pipefail` before `setup-ok`, and
  on failure prints `setup-failed setup`. `Sandbox.run` gains `setup: str = ""`
  in every backend (Docker, local, Cloud Run, GitHub Actions).
- **`GitHubActionsSandbox`** (`src/ci_triage/gha_sandbox.py`, `make_sandbox("gha")`):
  - refuses before dispatching, as a setup failure: a target that is not a
    public `https://github.com/` repo (`private-repo`), a patch whose base64
    exceeds 48,000 characters (`patch-too-large`);
  - dispatches `reproduce.yml` on `main` with a fresh `uuid4().hex` id;
  - finds the run whose `display_title` is `reproduce <id>` among the
    workflow's `workflow_dispatch` runs (polls up to 2 minutes, then
    `setup-failed dispatch`);
  - polls the run every 10 s up to 25 minutes, then cancels it and reports a
    timeout;
  - downloads the `result` artifact (redirect followed without the token, as
    `get_logs_zip` does) and builds the `Reproduction` with `_result`; a run
    that ended without the artifact reports `setup-failed runner`.
  - token: `CI_TRIAGE_SANDBOX_TOKEN`, else `GITHUB_TOKEN` (needs Actions write
    on the sandbox repo).
- **After the verdict only**: `TriageOptions` gains `reproduce: bool`. The
  intake sets `reproduce = bool(CI_TRIAGE_SANDBOX)` and
  `sandbox = reproduce and CI_TRIAGE_SANDBOX_TOOL` (default off). The workflow
  runs the reproduce step when `opts.reproduce or opts.sandbox` (the second
  keeps workflows already in flight on their old path).
- **Supervisor**: `CI_TRIAGE_SANDBOX` is allowed when it is `gha` and
  `CI_TRIAGE_SANDBOX_REPO` is set; any other value is still refused.
- **Docs**: ADR 0013, `infra/local/README.md` (sandbox repo setup), a line in
  `sandbox/github/README.md`.

## Done when

1. Unit tests: dispatch inputs, run lookup, polling, artifact parsing, every
   refusal; the workflow's `run` block executed locally against a repository
   built for the test (setup ok, setup failed, command failed, command passed).
2. Live: the PR #4 run on `ci-triage-demo` is re-run with the stack up and
   `CI_TRIAGE_SANDBOX=gha`; its state shows a reproduction that ran the setup
   and failed the test (`reproduced`), and the job is visible in the sandbox
   repo with no secrets and `permissions: {}`.

## Left to the builder

- Whether GitHub's dispatch API returns the run id directly; use it if it does,
  keep the run-name lookup as the fallback.
