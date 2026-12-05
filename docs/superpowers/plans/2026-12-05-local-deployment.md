# Local Deployment Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** One command runs the Temporal service on the owner's Mac, fed by real GitHub webhooks through smee.io, and catches up on webhooks missed while the laptop was closed.

**Architecture:** A Python supervisor (`scripts/local_up.py`) starts four long-running processes (Temporal dev server, intake, worker, smee client) and one one-shot step (`ci-triage catch-up`), and stops everything when one dies or on Ctrl-C. The catch-up reads the repo webhook's recent deliveries from GitHub and replays each `workflow_run.completed` payload to the local intake, signed with the webhook secret; intake's `REJECT_DUPLICATE` workflow id makes a replay of an already-triaged run a no-op.

**Tech Stack:** Python 3.12, typer, httpx, Temporal CLI dev server, `smee-client@5.0.0` via `npx`, pytest.

**Spec:** `docs/superpowers/specs/2026-12-05-local-deployment-design.md`

## Global Constraints

- Everything binds to `127.0.0.1`: Temporal `7233`, intake `8000`. Nothing listens on a public interface.
- Secrets come only from the existing `.env.local` (loaded by `load_dotenv`); no new copies, never printed, never on a command line.
- `CI_TRIAGE_SANDBOX` and `CI_TRIAGE_POST_COMMENTS` stay unset; `CI_TRIAGE_CONCURRENCY=1`.
- Temporal: `temporal server start-dev --headless --ip 127.0.0.1 --port 7233 --db-filename .ci-triage/temporal.db --log-level warn`.
- Logs in `.ci-triage/logs/<name>.log` (gitignored via `.ci-triage/`).
- New env vars, read from `.env.local`: `CI_TRIAGE_SMEE_URL` (the channel), `CI_TRIAGE_WATCH_REPO` (`owner/name`, e.g. `yosrkharrat/ci-triage-demo`).
- **Deviation from the spec, recorded in ADR 0012:** the catch-up replays stored payloads to the local intake instead of asking GitHub to redeliver. GitHub saw smee.io answer 200 while the laptop was off, so its delivery status cannot tell what was missed; a local replay needs only *Webhooks: read*, not write, and does not depend on smee being up. The spec's "asks GitHub to redeliver" is superseded by this.
- Commits carry no Co-Authored-By line.

## Review Focus

1. **A port is already taken** (a stack left running from yesterday): the supervisor refuses before starting anything and names the port. → Task 3, `test_refuses_when_a_port_is_taken`.
2. **One process dies at startup** (e.g. the worker without a model key): every other process is stopped, the supervisor exits non-zero, and names the process and its log. → Task 3, `test_one_process_exiting_stops_the_rest`.
3. **`CI_TRIAGE_SMEE_URL` or `CI_TRIAGE_WATCH_REPO` unset**: the supervisor refuses before starting anything. → Task 3, `test_refuses_without_smee_url_or_repo`.
4. **The token cannot read hooks** (403/404): catch-up exits 1 with a message naming the permission (*Webhooks: read*), and the stack keeps running. → Task 2, `test_catch_up_names_the_missing_permission`; Task 3, `test_a_failed_one_shot_step_does_not_stop_the_stack`.
5. **Deliveries that must not be replayed**: other events, other actions, deliveries older than the cutoff, and a redelivery sharing a guid with one already replayed. → Task 2, `test_replays_only_recent_completed_workflow_runs_once`.

---

### Task 1: GitHub client reads a repo hook's deliveries

**Files:**
- Modify: `src/ci_triage/github.py` (add three methods to `GitHubClient`, after `pulls_for_branch`)
- Test: `tests/test_github_hooks.py`

**Interfaces:**
- Produces:
  - `GitHubClient.find_hook(owner: str, repo: str, url: str) -> int | None` — id of the hook whose `config.url == url`.
  - `GitHubClient.list_deliveries(owner: str, repo: str, hook_id: int, since: datetime) -> list[dict]` — newest first, following `Link: rel="next"` pages (`per_page=100`), stopping at the first item with `delivered_at < since`. Items are GitHub's summary dicts (`id`, `guid`, `event`, `action`, `delivered_at`, `redelivery`, `status_code`).
  - `GitHubClient.get_delivery(owner: str, repo: str, hook_id: int, delivery_id: int) -> dict` — the full delivery; the payload is at `["request"]["payload"]`.

Tests mock HTTP the way `tests/test_planner.py:200-216` does: `client._client = httpx.Client(base_url="https://api.github.com", transport=httpx.MockTransport(handler))`.

- [ ] **Step 1: Write the failing tests**
  - `test_find_hook_matches_on_config_url`: two hooks, returns the id of the one whose `config.url` equals the argument; `None` when none match.
  - `test_list_deliveries_follows_pages_and_stops_at_the_cutoff`: page 1 (two items, `Link` to page 2), page 2 (one item newer than `since`, one older); returns exactly the three newer items, and page 3 is never requested.
  - `test_get_delivery_returns_the_payload`: `get_delivery(...)["request"]["payload"]["action"] == "completed"`.
- [ ] **Step 2: Run** `uv run pytest tests/test_github_hooks.py -v` → FAIL (`AttributeError`).
- [ ] **Step 3: Implement** the three methods on `_get` (so reads keep `_with_retry`, 404 and rate-limit handling). Parse `delivered_at` with `datetime.fromisoformat`; follow pages with `r.links.get("next", {}).get("url")`.
- [ ] **Step 4: Run** `uv run pytest tests/test_github_hooks.py -v && uv run mypy && uv run ruff check src tests` → all pass.
- [ ] **Step 5: Commit** `git commit -m "Read a repo webhook's recent deliveries"`

---

### Task 2: `ci-triage catch-up`

**Files:**
- Create: `src/ci_triage/catchup.py`
- Modify: `src/ci_triage/cli.py` (new command after `worker`)
- Test: `tests/test_catchup.py`

**Interfaces:**
- Consumes: Task 1's three methods; `ci_triage.service.verify_signature` (in tests, to check what was signed).
- Produces:
  - `@dataclass CatchUpReport: replayed: list[str]; duplicate: list[str]; ignored: list[str]; failed: list[str]` (each a delivery guid).
  - `sign(secret: str, body: bytes) -> str` → `"sha256=" + hmac-sha256 hexdigest`.
  - `catch_up(gh: GitHubClient, repo: str, hook_url: str, secret: str, since: datetime, post: Callable[[bytes, dict[str, str]], httpx.Response]) -> CatchUpReport`.
  - CLI: `ci-triage catch-up [--repo OWNER/NAME] [--hook-url URL] [--hours 24] [--target http://127.0.0.1:8000/webhook]`; `--repo` defaults to `CI_TRIAGE_WATCH_REPO`, `--hook-url` to `CI_TRIAGE_SMEE_URL`. Exit 0 when nothing failed, 1 otherwise.

Behaviour of `catch_up`: find the hook by `hook_url` (none → raise `GitHubError("no webhook on {repo} points at {hook_url}")`); list deliveries since `since`; keep `event == "workflow_run"` and `action == "completed"`; skip a guid already seen in this call; fetch each kept delivery's payload; POST `json.dumps(payload).encode()` with headers `X-GitHub-Event: workflow_run`, `X-GitHub-Delivery: <guid>`, `X-Hub-Signature-256: sign(secret, body)`, `Content-Type: application/json`. Sort the response into the report: JSON `queued` → replayed, `duplicate` → duplicate, `ignored` → ignored, non-2xx or transport error → failed. The CLI prints one line per bucket with counts, never payload contents.

- [ ] **Step 1: Write the failing tests** (a fake `gh` object with the three methods; `post` records calls and answers from a dict keyed by guid)
  - `test_replays_only_recent_completed_workflow_runs_once`: deliveries = one `workflow_run/completed` (guid A), its redelivery (guid A again), one `workflow_run/requested` (B), one `push` (C); `post` called exactly once, for A; `report.replayed == ["A"]`.
  - `test_replayed_body_is_signed_with_the_secret`: `verify_signature("s3cret", body, headers["X-Hub-Signature-256"])` is `True` for the recorded call, and `X-GitHub-Delivery == "A"`.
  - `test_sorts_intake_answers_into_the_report`: three guids answered `{"ok": True, "queued": "..."}`, `{"ok": True, "duplicate": True}`, HTTP 401 → `replayed`, `duplicate`, `failed` respectively.
  - `test_no_matching_hook_raises`: `find_hook` returns `None` → `GitHubError` whose message contains the hook URL.
  - `test_catch_up_names_the_missing_permission`: CLI via `typer.testing.CliRunner` with a `gh` whose `find_hook` raises `GitHubError("not found: ...")`; exit code 1 and output contains `Webhooks: read`.
- [ ] **Step 2: Run** `uv run pytest tests/test_catchup.py -v` → FAIL (module missing).
- [ ] **Step 3: Implement** `catchup.py` (module docstring: why replay locally rather than redeliver, per Global Constraints) and the CLI command. The CLI loads `.env.local` like `worker` does, builds `GitHubClient(_token())`, and posts with `httpx.post(target, content=body, headers=headers, timeout=30)`. For the permission test, make the client constructor injectable the way the CLI's other commands are tested, or patch `ci_triage.cli.GitHubClient`.
- [ ] **Step 4: Run** `uv run pytest -q && uv run mypy && uv run ruff check src tests` → all pass.
- [ ] **Step 5: Commit** `git commit -m "Replay webhooks missed while the Mac was asleep"`

---

### Task 3: The supervisor

**Files:**
- Create: `scripts/local_up.py`
- Test: `tests/test_local_up.py` (load the script with `importlib.util.spec_from_file_location`, as `tests/test_cloudrun_sandbox.py:73` does for `sandbox/entry.py`)

**Interfaces:**
- Produces:
  - `@dataclass Proc: name: str; argv: list[str]; ready: Callable[[], bool] | None = None; oneshot: bool = False`
  - `plan(env: Mapping[str, str], venv_bin: Path) -> list[Proc]` — in order: `temporal` (ready = TCP connect to 127.0.0.1:7233), `intake` (`ci-triage serve --engine temporal --host 127.0.0.1 --port 8000`; ready = `GET /healthz` 200), `worker` (`ci-triage worker`), `smee` (`npx --yes smee-client@5.0.0 --url $CI_TRIAGE_SMEE_URL --target http://127.0.0.1:8000/webhook`), `catch-up` (oneshot). `ci-triage` is `venv_bin / "ci-triage"`.
  - `preflight(env: Mapping[str, str], ports: Sequence[int] = (7233, 8000)) -> list[str]` — problems, empty when clear to start: each missing env var by name; each port already accepting connections, as `"port 8000 is already in use"`.
  - `run(procs: list[Proc], log_dir: Path, ready_timeout: float = 30.0) -> int` — starts each in order with its stdout/stderr appended to `log_dir/<name>.log` and `start_new_session=True`; waits for `ready` before the next; a oneshot's non-zero exit is printed (`catch-up failed; see .ci-triage/logs/catch-up.log`) and does not stop anything; when any long-running process exits, or on SIGINT/SIGTERM, sends SIGTERM to every running child's process group, waits up to 10 s, then SIGKILL; returns 0 on a signal, 1 when a process died or a `ready` timed out, printing which one and its log path.
  - `main() -> int` — `load_dotenv(".env.local")`, sets `CI_TRIAGE_CONCURRENCY=1` if unset, runs `preflight` (prints each problem and returns 2 if any), then `run(plan(os.environ, Path(sys.executable).parent), Path(".ci-triage/logs"))`. Prints the `/runs` URL once intake is ready.

- [ ] **Step 1: Write the failing tests** (fake processes are `sys.executable -c "..."` one-liners; `log_dir = tmp_path`)
  - `test_refuses_when_a_port_is_taken`: bind a socket on an ephemeral port; `preflight(env_ok, ports=(that_port,))` contains `f"port {that_port} is already in use"`.
  - `test_refuses_without_smee_url_or_repo`: `preflight({}, ports=())` names both `CI_TRIAGE_SMEE_URL` and `CI_TRIAGE_WATCH_REPO`.
  - `test_one_process_exiting_stops_the_rest`: procs `a` (sleeps 60) and `b` (exits 3 after 0.2 s); `run` returns 1 within 15 s, and `a`'s pid no longer exists afterwards (`os.kill(pid, 0)` raises `ProcessLookupError`; expose pids via a `started: dict[str, int]` attribute or a callback — implementer's choice, used only by tests).
  - `test_a_failed_one_shot_step_does_not_stop_the_stack`: procs `a` (sleeps 1.5 s, then exits 0) and oneshot `c` (exits 1 immediately); capsys contains `c failed`, and `a` ran to its own exit (its log holds a line it prints just before exiting).
  - `test_plan_binds_everything_to_localhost`: no argv in `plan(env_ok, Path("/v"))` contains `0.0.0.0`; temporal's argv contains `--db-filename` `.ci-triage/temporal.db` and `--ip` `127.0.0.1`; smee's target is `http://127.0.0.1:8000/webhook`.
- [ ] **Step 2: Run** `uv run pytest tests/test_local_up.py -v` → FAIL (script missing).
- [ ] **Step 3: Implement** `scripts/local_up.py` (module docstring: what it starts, in what order, and that it is the Mac stand-in for `infra/azure`). Poll children with `Popen.poll()` every 0.5 s; install signal handlers that set a flag.
- [ ] **Step 4: Run** `uv run pytest -q && uv run mypy && uv run ruff check src tests scripts` → all pass.
- [ ] **Step 5: Commit** `git commit -m "Run the whole stack on the Mac with one command"`

---

### Task 4: Docs, then the first live run (owner present)

**Files:**
- Create: `infra/local/README.md`, `docs/adr/0012-run-on-the-mac-until-a-cloud-is-available.md`
- Modify: `docs/adr/README.md` (index line), `README.md` (one line under the deployment section pointing at `infra/local/README.md`), `docs/failure-log.md` (one row)

- [ ] **Step 1: Write `infra/local/README.md`**: what runs (diagram: GitHub → smee.io → smee client → intake → Temporal → worker); one-time setup — create a channel at `https://smee.io/new`, add `CI_TRIAGE_SMEE_URL` and `CI_TRIAGE_WATCH_REPO` to `.env.local`, add the repo webhook (Settings → Webhooks: payload URL = channel, content type `application/json`, secret = the value of `GITHUB_WEBHOOK_SECRET`, events: *Workflow runs* only); the token the catch-up needs (*Webhooks: read* on that repo; classic PAT: `read:repo_hook`); daily use (`uv run python scripts/local_up.py`, Ctrl-C to stop); reading verdicts (`/runs` needs `Authorization: Bearer $CI_TRIAGE_REVIEW_TOKEN` when that variable is set — show the `curl` with the token read from the env, not typed); what to check (logs dir, Groq daily quota, the 8k per-request cap that blocks some large runs).
- [ ] **Step 2: Write ADR 0012**: context (no card, credits refused, ADR 0011 blocked); decision (native processes + smee, sandbox off, catch-up by local replay, with the reason from Global Constraints); alternatives (Docker compose, Cloudflare tunnel, a free host with an ephemeral disk); consequences (only while the Mac is awake; smee channel URL is a bearer of public payloads, forged ones fail the signature; Azure Terraform kept on `azure-deploy`, one apply away).
- [ ] **Step 3: Verify** `uv run pytest -q && uv run ruff check src tests scripts && uv run mypy` → all pass. Commit `git commit -m "Document running on the Mac, and why"`.
- [ ] **Step 4 (owner present): one-time setup.** Check no other dev server or stack is running (`ps -axo pid,command | grep -E "next dev|vite|temporal server|ci-triage" | grep -v grep`). Check the token: `uv run ci-triage catch-up --hours 1` after the owner has added the webhook — a `Webhooks: read` error means asking the owner for a fine-grained token on that repo. The owner creates the smee channel and the repo webhook (outward-facing: confirm before any `gh api` that creates a hook).
- [ ] **Step 5 (owner present): Done when** (spec):
  1. Start the stack; push a failing commit to `ci-triage-demo`; the run reaches `dry_run` in `/runs`.
  2. Stop the stack; push a second failing commit; start it; `catch-up.log` shows it replayed, and it reaches `dry_run`.
  3. `curl -X POST "$CI_TRIAGE_SMEE_URL" -H 'X-GitHub-Event: workflow_run' -H 'X-Hub-Signature-256: sha256=00' -d '{}'` → `intake.log` shows a 401.
  4. Add a "first local deploy" row to `docs/failure-log.md` with what happened, and commit.
- [ ] **Step 6:** stop the stack (Ctrl-C) unless the owner wants it left running.
