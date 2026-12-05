# GitHub Actions Sandbox Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `CI_TRIAGE_SANDBOX=gha` runs the Temporal workflow's post-verdict reproduction as a `workflow_dispatch` job in a public, keyless sandbox repo, with the failing job's earlier `run:` steps replayed as setup.

**Architecture:** `REPRO_SCRIPT` gains an optional `SETUP` phase, and every `Sandbox.run` gains `setup=""`. A new `GitHubActionsSandbox` dispatches `reproduce.yml` (kept in `sandbox/github/`), finds the run by `run-name`, polls it, and reads a `result.json` artifact. The intake sets a new `TriageOptions.reproduce` from the sandbox setting and keeps the agent's sandbox tool off unless `CI_TRIAGE_SANDBOX_TOOL=1`.

**Tech Stack:** Python 3.12, httpx, GitHub REST (Actions), GitHub Actions workflow YAML, pytest.

**Spec:** `docs/superpowers/specs/2026-12-05-gha-sandbox-design.md`

## Global Constraints

- Sandbox repo: public, no secrets; workflow `permissions: {}`, `run-name: reproduce ${{ inputs.id }}`, `timeout-minutes: 20`, `ubuntu-latest`, `actions/setup-python@v5` with `3.12`, `actions/upload-artifact@v4` named `result`, `retention-days: 1`, `if: always()`.
- Inputs reach the step as `env:` only, never interpolated into `run:` text.
- Script limit in the job: 840 s. Worker limits: find the run within 120 s, wait up to 25 min, then cancel and report a timeout.
- Refusals before dispatch, as `setup_failed`: `private-repo` (target not a public `https://github.com/` repo), `patch-too-large` (base64 over 48,000 chars). After dispatch: `dispatch` (run never found), `runner` (run ended without the artifact).
- Token: `CI_TRIAGE_SANDBOX_TOKEN`, else `GITHUB_TOKEN`. Sandbox repo: `CI_TRIAGE_SANDBOX_REPO` (`owner/name`).
- Agent tool off on the Temporal engine unless `CI_TRIAGE_SANDBOX_TOOL` is `1/true/yes`.
- Commits carry no Co-Authored-By line.

## Review Focus

1. **Setup that fails** (an install that errors): reported `setup failed at setup`, never "reproduced". → Task 1, `test_a_failing_setup_is_a_setup_failure_not_a_reproduction`; Task 2, `test_workflow_reports_a_failing_setup`.
2. **A run that never appears** (dispatch accepted, Actions disabled or queued forever): the worker gives up after `find_timeout` with `setup failed at dispatch`, not a hang. → Task 3, `test_a_run_that_never_appears_is_a_dispatch_failure`.
3. **A run that never finishes**: cancelled after `timeout`, reported as timed out. → Task 3, `test_a_run_that_never_finishes_is_cancelled_and_timed_out`.
4. **Another reproduction running at the same time** (two runs in the list): the worker picks the run whose title carries its own id. → Task 3, `test_picks_its_own_run_among_others`.
5. **A command that tries to inject through an input** (`$(…)`, quotes): runs as data in the env, the workflow's own steps unchanged. → Task 2, `test_workflow_inputs_are_data_not_script`.

---

### Task 1: Replay the failing job's earlier `run:` steps as setup

**Files:**
- Modify: `src/ci_triage/sandbox.py` (`REPRO_SCRIPT`, `Sandbox`, `DockerSandbox`, `LocalSandbox`, new `setup_steps`)
- Modify: `src/ci_triage/cloudrun_sandbox.py` (`run` gains `setup`)
- Modify: `src/ci_triage/tools.py` (new `TriageContext.failing_setup`)
- Modify: `src/ci_triage/temporal/activities.py` (`reproduce` passes `setup`)
- Test: `tests/test_sandbox.py`, `tests/test_cloudrun_sandbox.py`

**Interfaces:**
- Produces:
  - `REPRO_SCRIPT` runs `bash -e -o pipefail -c "$SETUP"` after checkout/patch and before `echo setup-ok` when `SETUP` is non-empty; on failure `fail setup`.
  - `Sandbox.run(self, repo_url: str, sha: str, command: str, patch: str | None = None, setup: str = "") -> Reproduction` in every backend; Docker passes `-e SETUP=…`, Local and Cloud Run put `SETUP` in the env.
  - `setup_steps(raw_log: str) -> list[str]` — scripts of the `run:` groups (cyan lines) before the group that raised the first `##[error]`, in order; `uses:` groups skipped.
  - `TriageContext.failing_setup(self) -> str` — `"\n".join(setup_steps(log))` for the same job `failing_command` uses; `""` when none.

- [ ] **Step 1: Write the failing tests** in `tests/test_sandbox.py` (use the `repo` fixture)
  - `test_setup_runs_before_the_command(repo)`: `LocalSandbox().run(url, sha, "test -f made", setup="touch made")` → `r.passed`.
  - `test_a_failing_setup_is_a_setup_failure_not_a_reproduction(repo)`: `setup="exit 3"` → `r.setup_failed == "setup"`, `not r.ran`.
  - `test_setup_steps_are_the_run_steps_before_the_failing_one`: a log with `Run actions/checkout@v4` (no cyan), `Run pip install pytest` (cyan `pip install pytest`), `Run pytest -v` (cyan, then `##[error]`) → `setup_steps(log) == ["pip install pytest"]`.
  - `test_the_container_gets_the_setup`: `DockerSandbox().argv(...)` (extend the call with the setup) contains `"SETUP=pip install pytest"` after a `-e`.
  - In `tests/test_cloudrun_sandbox.py`, the existing env assertion includes `SETUP`.
- [ ] **Step 2: Run** `uv run pytest tests/test_sandbox.py tests/test_cloudrun_sandbox.py -q` → the new tests FAIL.
- [ ] **Step 3: Implement** as in Interfaces. `DockerSandbox.argv` gains a `setup: str` parameter. In `activities.reproduce`, pass `setup=ctx.failing_setup()` when it uses the context's failing command (not for an explicit `req.command`).
- [ ] **Step 4: Run** `uv run pytest -q && uv run mypy && uv run ruff check src tests scripts` → all pass.
- [ ] **Step 5: Commit** `git commit -m "Replay the failing job's earlier steps before reproducing it"`

---

### Task 2: The sandbox workflow

**Files:**
- Create: `sandbox/github/reproduce.yml`, `sandbox/github/README.md`
- Test: `tests/test_gha_workflow.py`

**Interfaces:**
- Produces: the workflow, dispatched with inputs `id`, `repo_url`, `sha`, `setup`, `command`, `patch_b64`, `script` (all `type: string`, `required: false` except `id`, `repo_url`, `sha`, `command`, `script`); job `reproduce`; steps `actions/setup-python@v5`, `Reproduce` (an inline `python3 - <<'PY'` program), `actions/upload-artifact@v4`. `Reproduce` reads its env (`REPO_URL`, `SHA`, `SETUP`, `CI_COMMAND`, `PATCH_B64`, `CI_TRIAGE_SCRIPT`), runs `bash -c "$CI_TRIAGE_SCRIPT"` with env `{PATH, HOME=$RUNNER_TEMP or tmp, WORK=<tmp>/work, REPO_URL, SHA, CI_COMMAND, SETUP, HAS_PATCH}`, patch on stdin, timeout 840, and writes `result.json` = `{"exit_code": int|null, "timed_out": bool, "output": str}` in the working directory, output clipped like `sandbox/entry.py`'s `clip` (60,000 chars, markers kept).

The test loads the YAML with `yaml.safe_load` (`uv run --with pyyaml` is not available inside pytest: add `pyyaml` to the dev dependency group), takes the `Reproduce` step's `run` text, and executes it with `bash -c` in `tmp_path`, env from the step's `env` keys filled with test values plus `PATH` and `RUNNER_TEMP`.

- [ ] **Step 1: Write the failing tests**
  - `test_workflow_is_keyless_and_bound_to_its_id`: `permissions == {}`, `run-name == "reproduce ${{ inputs.id }}"`, job `timeout-minutes == 20`, upload step has `if: always()`, `name: result`, `retention-days: 1`, and no step `run` text contains `${{`.
  - `test_workflow_reproduces_a_failure(repo)`: `CI_COMMAND="bash check.sh"`, `CI_TRIAGE_SCRIPT=REPRO_SCRIPT` → `result.json` has `exit_code == 1`, `timed_out is False`, `SETUP_OK in output`.
  - `test_workflow_reports_a_failing_setup(repo)`: `SETUP="exit 3"` → output contains `::ci-triage::setup-failed setup`.
  - `test_workflow_applies_a_patch(repo)`: `PATCH_B64` of a diff turning `exit 1` into `exit 0` → `exit_code == 0`.
  - `test_workflow_inputs_are_data_not_script(repo)`: `CI_COMMAND='echo "$(echo injected)" > /dev/null; exit 1'` → `exit_code == 1` and the step text is unchanged (the env value never reaches the `run` text).
  (`repo` fixture: import from `tests/test_sandbox.py` or move it to `tests/conftest.py`.)
- [ ] **Step 2: Run** `uv run pytest tests/test_gha_workflow.py -q` → FAIL (file missing).
- [ ] **Step 3: Write** `sandbox/github/reproduce.yml` and `README.md` (how to create the sandbox repo from it, and why it must stay public and secret-free).
- [ ] **Step 4: Run** `uv run pytest -q && uv run ruff check src tests scripts` → pass.
- [ ] **Step 5: Commit** `git commit -m "Add the sandbox workflow that reproduces one failure per run"`

---

### Task 3: `GitHubActionsSandbox`

**Files:**
- Create: `src/ci_triage/gha_sandbox.py`
- Modify: `src/ci_triage/sandbox.py` (`make_sandbox("gha")`, error message lists it)
- Test: `tests/test_gha_sandbox.py`

**Interfaces:**
- Consumes: `REPRO_SCRIPT`, `_result`, `Reproduction` from `ci_triage.sandbox`; workflow inputs from Task 2.
- Produces:
  - `@dataclass GitHubActionsSandbox: repo: str; token: str; workflow: str = "reproduce.yml"; ref: str = "main"; poll: float = 10.0; find_timeout: float = 120.0; timeout: float = 1500.0; http: httpx.Client | None = None`
  - `describe(self) -> str` → `f"gha:{self.repo}"`
  - `run(self, repo_url: str, sha: str, command: str, patch: str | None = None, setup: str = "") -> Reproduction`
  - `from_env(cls) -> GitHubActionsSandbox` (`CI_TRIAGE_SANDBOX_REPO`; token as in Global Constraints; `RuntimeError` naming the missing variable)
  - `PATCH_B64_LIMIT = 48_000`

Behaviour of `run`: check the target (`https://github.com/<o>/<r>` only; `GET /repos/<o>/<r>` with `private is False`); base64 the patch and check the limit; `POST /repos/{repo}/actions/workflows/{workflow}/dispatches` with `{"ref": ref, "inputs": {...}}` (`script = REPRO_SCRIPT`); poll `GET …/workflows/{workflow}/runs?event=workflow_dispatch&per_page=30` for `display_title == f"reproduce {id}"`; poll `GET /repos/{repo}/actions/runs/{run_id}` until `status == "completed"`; on timeout `POST …/runs/{run_id}/cancel` and return a timed-out `Reproduction`; else `GET …/runs/{run_id}/artifacts`, take `name == "result"`, download `archive_download_url` (follow the redirect with a client that does not send the token), read `result.json` from the zip, `_result(command, sha, patch is not None, d["exit_code"], d["timed_out"], started, d["output"])`.

Tests use `httpx.MockTransport` with a small fake GitHub (a dict of runs, a counter of polls), `poll=0`, short timeouts.

- [ ] **Step 1: Write the failing tests**
  - `test_dispatches_with_the_inputs_and_reads_the_result`: dispatch body has `ref == "main"` and inputs `repo_url`, `sha`, `command`, `setup`, `script == REPRO_SCRIPT`, a 32-hex `id`; the result artifact `{"exit_code": 1, "timed_out": false, "output": "::ci-triage::setup-ok\nFAILED"}` → `r.ran`, `not r.passed`, `r.exit_code == 1`.
  - `test_picks_its_own_run_among_others`: the runs list holds `reproduce <other>` (completed, failure) and, from the third poll, `reproduce <ours>`; the result read is ours.
  - `test_a_run_that_never_appears_is_a_dispatch_failure`: `find_timeout=0.2` → `r.setup_failed == "dispatch"`.
  - `test_a_run_that_never_finishes_is_cancelled_and_timed_out`: `timeout=0.2`, run stays `in_progress` → `r.timed_out`, and a `POST …/cancel` was made.
  - `test_a_run_without_the_artifact_is_a_runner_failure`: completed, no artifacts → `r.setup_failed == "runner"`.
  - `test_refuses_a_private_repo_without_dispatching`: target `private: true` → `setup_failed == "private-repo"`, no dispatch request.
  - `test_refuses_a_patch_too_large_without_dispatching`: a 40,000-char patch → `setup_failed == "patch-too-large"`, no dispatch.
  - `test_the_artifact_download_does_not_carry_the_token`: the request to the redirected blob URL has no `Authorization` header.
  - `test_make_sandbox_gha(monkeypatch)`: env set → `make_sandbox("gha").describe() == "gha:o/sandbox"`; without `CI_TRIAGE_SANDBOX_REPO` → `RuntimeError` mentioning it.
- [ ] **Step 2: Run** `uv run pytest tests/test_gha_sandbox.py -q` → FAIL (module missing).
- [ ] **Step 3: Implement** `gha_sandbox.py` (module docstring: why Actions, why public and keyless, what the job can and cannot do) and the `make_sandbox` branch.
- [ ] **Step 4: Run** `uv run pytest -q && uv run mypy && uv run ruff check src tests scripts` → pass.
- [ ] **Step 5: Commit** `git commit -m "Run reproductions as GitHub Actions jobs in a keyless repo"`

---

### Task 4: After the verdict only; the supervisor allows `gha`

**Files:**
- Modify: `src/ci_triage/temporal/contracts.py` (`TriageOptions.reproduce: bool = False`)
- Modify: `src/ci_triage/service.py` (`Settings.sandbox_tool: bool = False` from `CI_TRIAGE_SANDBOX_TOOL`)
- Modify: `src/ci_triage/temporal/intake.py` (`options`)
- Modify: `src/ci_triage/temporal/workflow.py:200` (condition)
- Modify: `scripts/local_up.py` (`preflight`)
- Test: `tests/test_temporal_intake.py`, `tests/test_temporal.py`, `tests/test_local_up.py`

**Interfaces:**
- Consumes: `make_sandbox("gha")` from Task 3.
- Produces: `options(settings)` returns `reproduce=bool(settings.sandbox)`, `sandbox=bool(settings.sandbox) and settings.sandbox_tool`. The workflow runs `reproduce` when `(opts.reproduce or opts.sandbox) and citations.ok and verdict.category in REPRODUCIBLE`.

- [ ] **Step 1: Write the failing tests**
  - `test_a_sandbox_reproduces_after_the_verdict_but_is_no_agent_tool` (intake): settings with `sandbox="gha"` → `options(s).reproduce is True`, `options(s).sandbox is False`; with `sandbox_tool=True` too → `sandbox is True`.
  - In `tests/test_temporal.py`, alongside the existing reproduce-step test: a workflow started with `TriageOptions(reproduce=True, sandbox=False)` on a reproducible verified verdict runs `reproduce` and not the agent tool (the diagnose request's `sandbox` is False). Follow the file's existing fakes.
  - `test_allows_the_actions_sandbox_with_its_repo`: `preflight({**ENV_OK, "CI_TRIAGE_SANDBOX": "gha", "CI_TRIAGE_SANDBOX_REPO": "o/s"}, ports=()) == []`; without the repo → names `CI_TRIAGE_SANDBOX_REPO`; `CI_TRIAGE_SANDBOX=docker` → still refused (the existing `local` test stays).
- [ ] **Step 2: Run** the three files → the new tests FAIL.
- [ ] **Step 3: Implement** as in Interfaces.
- [ ] **Step 4: Run** `uv run pytest -q && uv run mypy && uv run mypy scripts/local_up.py && uv run ruff check src tests scripts` → pass.
- [ ] **Step 5: Commit** `git commit -m "Reproduce after the verdict only, and let the Mac use the Actions sandbox"`

---

### Task 5: Docs, the sandbox repo, and a live reproduction

**Files:**
- Create: `docs/adr/0013-reproductions-as-github-actions-jobs.md`
- Modify: `docs/adr/README.md`, `infra/local/README.md`, `docs/failure-log.md`

- [ ] **Step 1:** ADR 0013 (context: ADR 0012 turned reproductions off; decision: the design's chosen approach, setup replay, after the verdict only; alternatives: the design's table; consequences: public repos only, 1–3 min of runner start per reproduction, Python-only `uses:` replay, public logs). `infra/local/README.md`: a "Reproductions" section (create the repo from `sandbox/github/`, the two env lines, what shows in `/runs`). Index line. Commit `git commit -m "Document reproductions on GitHub Actions"`.
- [ ] **Step 2 (outward):** create `yosrkharrat/ci-triage-sandbox` (public, description "Keyless reproductions for ci-triage. No secrets, ever."), push `reproduce.yml` and the README, confirm it has no secrets (`gh api repos/…/actions/secrets` → `total_count: 0`). Add `CI_TRIAGE_SANDBOX=gha` and `CI_TRIAGE_SANDBOX_REPO=yosrkharrat/ci-triage-sandbox` to `.env.local`.
- [ ] **Step 3: Done when (live):** check no other stack runs; start the stack; re-run the failed jobs of run `45620354346` (PR #4, regression); its state reaches a reproduction with `ran: true, reproduced: true`; the sandbox repo's run log shows `pip install pytest` then the failing test; stop the stack.
- [ ] **Step 4:** failure-log row for the first live reproduction; commit.
