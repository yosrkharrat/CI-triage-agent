# CI triage agent

[![CI](https://github.com/yosrkharrat/CI-triage-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/yosrkharrat/CI-triage-agent/actions/workflows/ci.yml)
![Python 3.12](https://img.shields.io/badge/python-3.12-blue)
![tests](https://img.shields.io/badge/tests-233%20passing-brightgreen)
[![GitHub Action](https://img.shields.io/badge/GitHub%20Action-ci--triage-2088FF?logo=githubactions&logoColor=white)](#add-it-to-your-repo-in-two-minutes)

An agent that reads a failed GitHub Actions run and decides *why* it is red —
`flaky`, `regression`, `infra`, `dependency` or `unknown` — citing the log lines
that prove it. Every citation is checked against the real log, and a verdict
resting on a quote the log does not contain is never posted.

![The GitHub Action diagnosing a failed pull request: CI goes red, the agent names a regression, and both of its log citations are verified before it comments](assets/action-demo.gif)

*A real run, from the [demo repo](https://github.com/yosrkharrat/ci-triage-demo): a PR breaks a test, CI goes red, and the Action comments with the cause. Both log quotes were found at the lines it cites. [See the comment on PR #1](https://github.com/yosrkharrat/ci-triage-demo/pull/1).*

![The dashboard: the connected repos and their failed runs, then a failed Nona pull request opened to what broke, the two log lines that prove it, and the fix waiting for approval](assets/demo.gif)

*And the dashboard, on two real repositories. A run failed on [Nona](https://github.com/yosrkharrat/Nona) PR #184; the agent (gpt-oss-120b) named the cause, a README that `ruff format --check` would reformat, and both lines it quoted were found in the log (`2_Lint and type check.txt`, lines 272 and 284). The suggested fix waits for a person to approve it. [Try the public demo](https://ci-triage.vercel.app).*

## At a glance

| | |
| --- | --- |
| **The question** | Can an LLM agent's diagnosis be trusted, without a human reading every answer? |
| **The answer it is built on** | A model can write a confident, wrong verdict. It cannot fake a quote at line numbers that do not contain it. So every citation is verified mechanically, and that gives a hallucination metric that needs no labels. |
| **Corpus** | 43 real failed runs captured from open-source repos (pandas, pydantic, …): logs, diff and test history, ~370 MB |
| **Result so far** | `gpt-oss-120b`: **92%** of citations verified (44 / 48). `gpt-oss-20b`: **52%** (15 / 29), and 2 of its confident verdicts would have posted an invented quote. The service blocks those. |
| **What runs** | GitHub Action (one workflow file) · CLI + eval harness · FastAPI webhook service for a GitHub App · human review queue · sandbox that reproduces a failure and tests a patch · Next.js dashboard that streams a triage live |
| **Engineering** | Idempotent webhook intake, compare-and-set state changes in SQLite (race-tested with 8 concurrent reviewers), content-addressed verdict cache, 377 tests, ruff + mypy in CI |

```mermaid
flowchart LR
    GH[GitHub Actions<br/>failed run] -->|webhook| SVC[FastAPI service<br/>SQLite queue]
    GH -->|ci-triage fetch| FX[(Captured run<br/>logs · diff · history)]
    SVC --> FX
    FX --> AG[Agent<br/>get_logs · get_diff · test_history]
    AG --> V[Verdict + citations]
    V --> CHK{Every citation<br/>found in the log?}
    CHK -->|yes, confident| POST[Comment on the PR]
    CHK -->|no, or low confidence| REV[Human review queue]
    V --> EV[Eval harness<br/>citation rate · accuracy]
```

### Add it to your repo in two minutes

It brings no model of its own: use a key from a provider you already have.
Groq, Anthropic, OpenAI and Google all work.

1. Add the key as a repo secret (Settings → Secrets and variables → Actions).
2. Save this as `.github/workflows/ci-triage.yml`, with your CI workflow's `name:` in `workflows:`.

```yaml
name: CI triage
on:
  workflow_run:
    workflows: [CI]          # the workflow(s) to watch
    types: [completed]

permissions:
  actions: read              # read the failed run's logs
  contents: read             # read the diff under test
  pull-requests: write       # comment on the PR

jobs:
  triage:
    if: github.event.workflow_run.conclusion == 'failure'
    runs-on: ubuntu-latest
    steps:
      - uses: yosrkharrat/CI-triage-agent@v1
        with:
          # To try it for free: a Groq key, on the model every number in
          # this README was measured with.
          groq-api-key: ${{ secrets.GROQ_API_KEY }}

          # Or the provider your team already uses:
          # model: anthropic:claude-sonnet-5-5
          # anthropic-api-key: ${{ secrets.ANTHROPIC_API_KEY }}
```

Which to pick: the free Groq tier is enough to try it, at roughly ten
triages a day per key, since a triage costs about 19k tokens. A busy repo will
run out, and when the quota is spent the action warns instead of failing. For
real use, a paid key from the provider your team already sends code to avoids
both the cap and a new vendor review. Only `gpt-oss-120b` and `gpt-oss-20b` have
been scored so far ([results](#where-the-numbers-stand)). Any other model works,
but its citation rate has not been measured, so read its first few summaries
with that in mind.

Next time CI goes red, the triage run's **job summary** shows the verdict with
every citation marked verified or not. If the verdict is confident and every
quote was found in the log, it is also **commented on the pull request** (and
edited in place on a re-run, not stacked). A verdict that fails either test is
never posted: it stays in the summary, flagged for a person. A proposed fix is
never posted either. The PR gets the diagnosis, and the fix stays in the summary
for a person to judge.

| input | default | |
| --- | --- | --- |
| `model` | `groq:openai/gpt-oss-120b` | any `provider:model` pydantic-ai knows, e.g. `anthropic:claude-sonnet-5-5` |
| `groq-api-key` · `anthropic-api-key` · `openai-api-key` · `google-api-key` | | the one your `model` needs |
| `post-comment` | `true` | `false` writes the summary only |
| `run-id` | the triggering run | triage any run by id, e.g. from `workflow_dispatch` |
| `fail-on-error` | `false` | by default a spent quota warns instead of adding a second red run |

Outputs: `category`, `confidence`, `summary`, `verified`, `status`
(`posted` · `awaiting_review` · `no_pr` · `dry_run` · `skipped` · `failed`) and
`comment-url`, for chaining into Slack, labels or auto-retry of `flaky` runs.

See it on a real failure in [ci-triage-demo](https://github.com/yosrkharrat/ci-triage-demo/pull/1).

It is safe on pull requests from forks: `workflow_run` runs in your repo's
context, and the action never checks out or executes the PR's code. It only
reads the logs and the diff through the API.

### Try the CLI in two minutes

```bash
uv sync
echo 'GITHUB_TOKEN=...' >> .env.local
echo 'GROQ_API_KEY=...'  >> .env.local    # free tier is enough
uv run ci-triage fetch https://github.com/owner/repo/actions/runs/123456
uv run ci-triage triage repo__123456      # prints the verdict and checks each citation
uv run ci-triage eval --cached-only       # re-score the stored verdicts, at no cost
```

**Contents:** [The idea](#the-idea-it-is-built-around) ·
[Install](#add-it-to-your-repo-in-two-minutes) · [How it works](#how-it-works) · [Scoring it](#scoring-it) ·
[Live runs](#running-it-on-live-runs) · [Data model](#the-data-model) ·
[Dashboard](#the-dashboard) · [Reproducing a failure](#reproducing-a-failure) ·
[Handing a fix to Claude](#handing-a-fix-to-claude) · [At scale](#what-changes-at-scale) · [Not done yet](#not-done-yet)

## Status

**In progress.** Capture, the agent, its evidence checking and the eval
harness work end to end against 43 captured runs, and a webhook service runs the
same agent on live runs, with a review gate for the verdicts it will not post on
its own. The agent can reproduce a failure in a sandbox when asked to, and a
dashboard streams a triage as it happens. The service can also hand a diagnosed
regression to Claude and follow the fix through CI until a mechanical check
says it is fixed. It has run end to end on three deliberately broken pull
requests: one [fixed](reports/delegation-e2e-2026-11-25.md), two honestly
given up.

**What is not measured yet.** Category accuracy has no score so far. Three of the 43
fixtures carry a human label (two `regression`, one `infra`), and no sweep has
reached them before the daily quota ran out. No fixture is labelled `flaky`, and
at most two in the corpus could be ([why](#what-this-corpus-can-and-cannot-teach)),
so that class will not get an accuracy number worth reading from this corpus.
Every figure below is citation verification. It needs no labels and covers every
fixture a model has answered.

### Rebuild in progress: Temporal, typed failures, a regression gate, GCP

The service is being rebuilt on production tooling, with each change measured
against a baseline taken first:

- **Failure tests** ([`chaos/`](chaos/), [`reports/chaos/`](reports/chaos/)):
  the real service against a fake GitHub and a fake model, then killed,
  flooded and cut off. The baseline found three ways to lose or stall a run:
  a delivery during a restart is lost, a model that is unreachable for 30 s
  fails the run for good, and a 429 parks it for 30 minutes whatever
  `retry-after` says.
- **Typed failures** ([`failures.py`](src/ci_triage/failures.py)): one
  `classify()` turns any exception into a `FailureKind`, and retry decisions
  read only that. On its own it closed two of the three: an unreachable model
  is now waited out, and a 429 is retried 0.5 s after the quota returns
  instead of 30 minutes later.
- **Temporal** ([TEMPORAL.md](TEMPORAL.md)): one workflow per failed run
  (capture → diagnose → verify citations → reproduce → human review → post),
  replacing the SQLite queue. All eight failure scenarios hold: a delivery
  during a restart is kept, a model outage ends 11–23 s after the provider
  recovers instead of ~4.5 minutes, 30 runs at once finish in 10.5 s instead
  of 33. Crash detection got slower (33 s against 10 s). What it gained, and
  what determinism cost.
- **Design** ([docs/system-design.md](docs/system-design.md),
  [ADRs](docs/adr/README.md), [failure log](docs/failure-log.md)).
- **Regression gate** ([`gate.py`](src/ci_triage/gate.py)): CI scores the
  corpus and fails when the citation rate drops by more than noise can
  explain. Traces go to Langfuse or any OTLP backend.
- **Deployment** ([infra/](infra/README.md)): Terraform for GCP in two
  shapes. The default fits GCP's free tier (~$3–5 a month): Temporal and the
  worker on one e2-micro VM, the webhook intake on Cloud Run. The managed shape
  (~$85) adds Cloud SQL and a Cloud Run worker. Both have Secret Manager, a
  sandbox Cloud Run Job with its own locked-down identity, budget alerts, and
  keyless deploys from GitHub Actions over OIDC.

## The idea it is built around

A model can write a fluent, confident, wrong verdict. It cannot fake a quote at
coordinates that do not contain it.

So every citation carries a log path, a line range and the quoted text, and
every one is looked up in the source log after the run. That turns "is this
reasoning any good?" into a mechanical question, and it gives a second quality
axis — the share of citations that survive verification — next to category
accuracy.

It catches real failures. Running `sweep__30005314760` on `gpt-oss-20b`:

```
category:   regression  (confidence 0.95)   <- agrees with the human label
evidence:
  [BAD ] 3_build (macos-latest...).txt:978-990
          quote does not appear within the cited lines
```

The right answer, resting on a citation the model invented.

## How it works

```
ci-triage hunt <owner/repo>   find failed runs worth capturing
ci-triage fetch <run-url>     capture run, jobs, logs, diff and history
ci-triage inspect <fixture>   show exactly what the agent will be shown
ci-triage triage <fixture>    run the agent, print and check its verdict
ci-triage plan <fixture>      plan the fix for that verdict, and check the plan
ci-triage label <fixture>     record human ground truth for the eval set
ci-triage eval                score the agent over the whole corpus
ci-triage serve               triage live runs as GitHub reports them
ci-triage review              approve or reject what the service would not post
ci-triage reproduce <fixture> rerun the failure in a sandbox, and try a patch on it
ci-triage action              triage the run a GitHub Actions event points at (action.yml)
```

A captured run is the unit of work. The agent's three tools — `get_logs`,
`get_diff`, `test_history` — read that capture and nothing else, so a triage run
is offline, costs no GitHub API calls, and produces the same prompt next month
as today. An eval score that moves means the agent moved.

Some decisions worth naming:

- **Routing is code, not a model field.** The model reports a category and a
  confidence; `route()` decides whether that may be auto-posted. The threshold
  can be swept in an eval without touching the prompt.
- **One definition of each category.** `CATEGORY_GUIDE` is handed to the model
  as part of the output schema *and* is the guide a human follows when
  labelling. If those two drifted, eval scores would stop meaning anything.
- **Matrix failures are collapsed.** One run here has 37 failed jobs saying the
  same thing 37 ways. They are fingerprinted on masked failure lines and shown
  as one representative — and the count is reported, because "37 jobs failing
  identically" is evidence of one cause rather than of a broken environment.
- **Verdicts are cached, routing is not.** Only the model's answer is stored,
  keyed on a hash of everything the model was shown — the prompt, and the
  reduced logs, diff and history under it. Editing the anchors or the failure
  fingerprint invalidates the cache as surely as editing the prompt does, so a
  score can never come from answers to a question no longer being asked.
  Tightening the evidence check or raising the confidence threshold re-scores
  every run already paid for, for free.

## Scoring it

```bash
uv run ci-triage eval                # every captured run
uv run ci-triage eval --labelled     # only the ones carrying ground truth
uv run ci-triage eval --cached-only  # re-score what is already answered, free
```

Two metrics, and only one of them needs a human:

| metric | needs labels? | covers |
| --- | --- | --- |
| citation verification rate | no | all 43 fixtures |
| category accuracy | yes | the labelled subset |

That asymmetry is why the harness was not gated on labelling. Whether a quoted
line is really at the coordinates the model gave is a question `verify_evidence`
answers against the log, with no human in it anywhere — so the citation number
covered the whole corpus from the first sweep, while accuracy waited on hand
labelling and grows as it arrives.

It is also the more particular of the two. Category accuracy is table stakes for
anything that classifies. A number for how often a model invents the evidence
under a verdict, produced by a harness that proves it line by line, is not.

Reported beside them, and needing no labels either, is the number that is a
liability rather than a metric: **auto-posted verdicts carrying a citation that
fails verification**. Those are the comments that would have landed on someone's
pull request quoting a line that is not in the log.

Sweeps are resumable and re-scoring is free. Only the model's answer is cached,
keyed on a hash of the prompt, so a sweep stopped by a daily quota — the normal
way a free-tier sweep ends — resumes for the price of what it never reached, and
tightening the evidence check or moving the confidence threshold re-scores every
verdict already paid for without spending anything. The threshold sweep in the
report is re-derived from stored verdicts for exactly that reason.

### Where the numbers stand

Four free-tier sweeps so far, each stopped by Groq's daily token cap and
resumed from the verdict cache. Citation verification needs no labels, so it
already covers every fixture that has been answered:

| model | fixtures answered | citations verified | verdicts with every citation sound | auto-posts resting on an invented quote |
| --- | --- | --- | --- | --- |
| `gpt-oss-120b` | 28 | 44 / 48 (92%) | 25 / 28 | 0 |
| `gpt-oss-20b`  | 20 | 15 / 29 (52%) | 9 / 20  | 2 |

There is no accuracy column because none of these answered fixtures carries a
label. None of the three labelled fixtures has a cached verdict from either
model (`pydantic__35411255497`, for one, hit the daily 429 on the 120b sweep).

The smaller model invents evidence for close to half of what it cites, and two
of its confident verdicts would have gone onto a pull request quoting lines that
are not in the log. The service holds that at zero by refusing them.

The larger model auto-posted one verdict of 28, and not for lack of confidence:
it attaches a `suggested_fix` to nearly every verdict, and a proposed code
change always routes to a human. That is the policy working as written, but it
means almost all of its verdicts land in the review queue, which is why the
queue now has a way out.

Six 20b fixtures fail with a 413: its free tier allows 8k tokens a minute, and
a multi-turn triage of a large log outgrows that before it outgrows the daily
cap.

### What this corpus can and cannot teach

`flaky` is defined here as one commit producing both outcomes, which puts a hard
floor under how many flaky fixtures can exist: a run only qualifies if its
history records a pass *and* a fail on the same SHA. Across the 43 captured
runs, two do — `pandas__35496694897` and `pandas__35499323117`. Six more have a
second run on that commit and none of them passed: four were `action_required`,
one was `cancelled`, one failed again.

So the flaky class stays small however long the labelling runs. Its accuracy
would be read off two fixtures at most, which is an anecdote, not a rate. That is a fact about how CI reruns get
recorded, not about the labelling, and the honest response is to report the
per-class counts beside the accuracy rather than to hunt for flakes until the
class looks balanced.

## Running it

Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```bash
uv sync
echo 'GITHUB_TOKEN=...' >> .env.local
echo 'GROQ_API_KEY=...'  >> .env.local

uv run ci-triage fetch https://github.com/owner/repo/actions/runs/123456
uv run ci-triage triage repo__123456
```

The default model is `groq:openai/gpt-oss-120b`, on Groq's free tier. Pass
`--model` for any provider pydantic-ai supports — `anthropic:claude-opus-5`,
`google:gemini-3.8-flash`, `ollama:qwen2.5:14b`. Running below the frontier
is deliberate: a weaker model is what makes the citation check measure anything.

Captured runs land in `fixtures/`. The logs are gitignored — roughly 370 MB
across 43 runs, all re-fetchable from their run URLs. Each fixture's `meta.json`
is not: a run URL regenerates its logs, and nothing regenerates a human reading
them and deciding what broke.

## Running it on live runs

*Deployed for now on the owner's Mac, fed by real webhooks through smee.io: see [`infra/local/README.md`](infra/local/README.md) and [ADR 0012](docs/adr/0012-run-on-the-mac-until-a-cloud-is-available.md).*

`ci-triage serve` is a small FastAPI service for a GitHub App's webhook. It
takes failed `workflow_run` deliveries, captures each run to disk exactly as
`fetch` would, triages the capture, and decides what to do with the verdict:

| outcome | when |
| --- | --- |
| `posted` | auto-post route **and** every citation verified; comment on the PR |
| `dry_run` | the same, while posting is switched off (the default) |
| `awaiting_review` | low confidence, `unknown`, a proposed fix, or any citation that failed |
| `no_pr` | postable, but the commit has no open pull request |
| `rejected` | a reviewer closed it without posting |

The rule that matters is the second half of the first row. The eval reports
auto-posts carrying a failed citation as a liability; the service does not
count them, it refuses them. A comment is posted only when every quote in it
was found where it claims to be, and it edits its own earlier comment on a
re-run rather than stacking another.

The handler only checks the signature and queues the run in SQLite, keyed on
`(repo, run, attempt)`, so a redelivered webhook changes nothing. A run
interrupted by a restart is picked up again on the next start. A run that hits
the model's quota waits and retries instead of failing, and so does one that
hits a GitHub rate limit: it is deferred to the time GitHub says the limit
resets. Every verdict, posted
or not, is at `GET /runs` along with the comment it would have posted.

A verdict in `awaiting_review` is moved on by a person:

```bash
uv run ci-triage review                                   # the queue
uv run ci-triage review 12                                # one verdict, and the comment it would post
uv run ci-triage review 12 --approve --as octocat         # post it, naming you in the footer
uv run ci-triage review 12 --reject --as octocat --note "wrong job"
```

Behind those are `POST /runs/{id}/approve` and `/reject`, which need
`CI_TRIAGE_REVIEW_TOKEN` as a bearer token and are switched off until it is set.
A reviewer stands in for the routing policy and nothing else. Approval can post
a low-confidence verdict or a proposed fix, which then appears in the comment,
but it cannot post a verdict whose citations failed verification: a person can
vouch for a judgement, not for a quote the log does not contain. Those can only
be rejected. Approval still respects the dry-run switch and still needs an open
pull request, and a run is decided once, so two reviewers acting at the same
moment cannot both post it. An approval whose post was cut short (the process
died, or GitHub rate-limited it) stays `approved` and is posted again, at the
next start or when the limit resets; the comment's marker makes that an edit,
not a second comment — what makes that true, and the test that races it,
are under [the data model](#the-data-model).

```bash
echo 'GITHUB_WEBHOOK_SECRET=...' >> .env.local     # required; unsigned requests get 401
echo 'GITHUB_APP_ID=...' >> .env.local             # or rely on GITHUB_TOKEN
echo 'GITHUB_APP_PRIVATE_KEY_FILE=app.pem' >> .env.local
echo 'CI_TRIAGE_REVIEW_TOKEN=...' >> .env.local    # enables approve / reject
uv run ci-triage serve                             # dry run; add CI_TRIAGE_POST_COMMENTS=1 to post
```

The App needs **Actions: read**, **Contents: read** and **Pull requests:
write**, and a subscription to the **Workflow run** event. The service binds to
localhost; expose it with a tunnel (`cloudflared`, `ngrok`) rather than a
public interface, since `/runs` has no authentication.

## Handing a fix to Claude

With `CI_TRIAGE_DELEGATE=review` (or `auto`), a diagnosis that is good enough
to act on is handed to [claude-code-action](https://github.com/anthropics/claude-code-action),
and the service follows the fix through CI. It is off by default: it gives an
agent write access to a branch of the repository.

**What is handed over.** A `regression` or a `dependency` whose citations all verified, with
confidence at or above the posting threshold (0.70), on an open pull request
from the repository itself. A fork's code is never handed to an agent holding
write access to the base repository. One delegation is open per pull request at
a time. In `review` mode it waits as `proposed` until a person approves it;
approving it also approves the diagnosis, so the PR gets the comment and the
fix together from one decision. In `auto` mode the diagnosis is posted with the
delegation, its footer saying it was handed to Claude automatically. The PR
comment carries the trail of how the diagnosis was reached and its reasoning,
both collapsed.

**The plan.** Before the delegation is stored, a second agent, the planner
([`planner.py`](src/ci_triage/planner.py)), reads the code at the failing commit
(contents and trees APIs, read-only) and writes the fix as ordered steps: the
file, the change, the evidence it answers, and the tests that must pass after.
The plan is checked like a citation, mechanically and before it is used: every
file a step edits exists at the commit, no step touches a path the diff guard
forbids (the same `forbidden()` rule), and every `path::test` it names is a test
that is there. A failing plan is sent back with the reasons, up to twice, then
dropped; the delegation then goes ahead with the plain brief, so a weak plan
never blocks a fix. The planner can also answer that no code fix is possible
within the rules (a secret, a permission, a `.github/` change, a contradiction
only a person can settle). The delegation then closes as `gave_up` at once,
with what a person must do on the PR, and no Claude run is spent. In `review`
mode the person approving sees the plan first. The triage agent is unchanged:
its prompt is part of the verdict cache key.

**What Claude is told.** A brief built from the verified diagnosis: how it was
diagnosed (one line per tool call the triage agent made), the log quotes with
their coordinates, the failing command, the files the commit changed, the
reasoning, the checked plan (or, without one, the suggested fix marked as an
unverified hint), and the rules below. Claude is told to follow the plan, or to
say in its final message which step it changed and why. The quotes are fenced and labelled as data, not instructions, since
test output can carry whatever its author printed. It goes out as a
`repository_dispatch` to [`examples/ci-triage-fix.yml`](examples/ci-triage-fix.yml),
which cuts `ci-triage/fix-<id>` from the PR head and runs Claude there.

**What "fixed" means.** Not a green checkmark. A run of the same workflow, on
the fix branch's latest commit, in which every job that failed before concludes
`success` (skipped does not count), no other job fails, and a diff guard passes.
The guard ([`guard.py`](src/ci_triage/guard.py)) refuses the ways to turn a red
test green without fixing it:

- a deleted test file, or a test function deleted or renamed out of collection
  (`test_x` → `_test_x`, `it(` → `xit(`), counted per file;
- an added skip, xfail, `.only`, `t.Skip`, `# type: ignore` or `noqa` in any
  test file;
- any change under `.github/`, or to test, lint or CI configuration
  (`pytest.ini`, `addopts`, `--deselect`, conftest collection hooks, jest's
  ignore patterns, the `test` script). One exception, for a `dependency` fix
  only: in a file under `.github/workflows/`, the ref after `@` on a `uses:`
  line may change to a full commit SHA or an exact version tag (`v1.2.3`), for
  the same action. Every changed line must be such a pin; a new step, an
  edited `run:`, a `continue-on-error` or a floating ref like `v2` or `main`
  fails. The planner and the brief are told the same rule, for that category
  alone;
- a diff GitHub did not show in full (a file without a patch, or the 300-file
  limit): the guard fails closed;
- assertions removed from a test file the log cited are flagged for the
  reviewer rather than failed, since sometimes the test was what was wrong.

With `CI_TRIAGE_SANDBOX` set, a fix must also reproduce the failure at the
original commit and pass with the fix applied before it is reported fixed.

**Following it.** Once Claude pushes, the service opens a draft PR from the fix
branch into the author's branch, which is what starts their `pull_request` CI
on it. A CI run on the fix branch is checked against its delegation and never
triaged as a run of its own. A failed attempt is diagnosed again, and the next
brief carries what went wrong: the new verdict, or the guard's violations. After
the last attempt (two by default) it gives up and says so on the PR. One comment
on the PR follows the whole thing, edited at each step. The fix workflow's own run counts
too: if it fails, or ends without Claude pushing anything (which is what Claude
is told to do when it cannot fix the failure within the rules), that is a
failed attempt at once, rather than when the deadline passes. The workflow's
`run-name` carries the fix branch so the service can tell which delegation a
run belongs to.

```mermaid
stateDiagram-v2
    [*] --> proposed: eligible, review mode
    [*] --> approved: eligible, auto mode
    proposed --> gave_up: the plan finds no code fix
    approved --> gave_up: the plan finds no code fix
    proposed --> approved: a person approves
    proposed --> rejected: a person rejects
    approved --> dispatched: repository_dispatch sent
    dispatched --> fixed: failed jobs pass, nothing else fails, guard passes
    dispatched --> retry: not fixed, attempts left
    retry --> dispatched: sent again, with what went wrong
    dispatched --> gave_up: not fixed, last attempt
    dispatched --> stale: no CI run before the deadline (2 h)
    dispatched --> superseded: the author pushed to the PR
    dispatched --> closed: the PR was closed
```

Every move is a compare-and-set against a fixed transition table, so a
redelivered webhook, the worker's poll and a reviewer cannot move the same
delegation twice. A run on an older fix-branch commit, a re-run of a commit
already judged, and another workflow's run on the fix branch are all ignored.

**Setting it up.** The App additionally needs **Contents: write** (for the
dispatch) and **Pull requests: write**, and subscriptions to **Push** and
**Pull request** so housekeeping wakes when Claude pushes. In the repository:

- copy `examples/ci-triage-fix.yml` to the default branch, with an
  `ANTHROPIC_API_KEY` secret;
- install the [Claude GitHub App](https://github.com/apps/claude), so Claude's
  push uses its token. A push made with the workflow's `GITHUB_TOKEN` starts no
  CI run, and the fix would never be checked;
- let CI run on a pull request into a non-default branch: a `pull_request:`
  trigger without a `branches: [main]` filter;
- for a `dependency` fix that pins an action, the token Claude pushes with
  must be allowed to change workflow files (GitHub's **Workflows: write**
  permission). Without it GitHub refuses the push, and the attempt ends as a
  failed one. This has not been tried on ci-triage-demo yet.

```bash
echo 'CI_TRIAGE_DELEGATE=review' >> .env.local   # or auto; off by default
uv run ci-triage serve
```

Both engines run it. On the Temporal engine (`scripts/local_up.py`) each
delegation is a workflow of its own; subscribe the webhook to **Pull requests**
as well as **Workflow runs**, so a delegation hears at once that its PR was
closed or pushed to (TEMPORAL.md → Delegation).

Proposed delegations show on the dashboard's review queue, drawn on the run
page as one line from the failed run to the outcome, and are at
`GET /delegations`; `POST /delegations/{id}/approve` and `/reject` take the
review token. To try it without a public URL for the webhook,
`scripts/relay_runs.py` polls a repository's runs and delivers them to a local
service.

**What it has been tried on.** Three pull requests on ci-triage-demo, each
broken on purpose ([the report](reports/delegation-e2e-2026-11-25.md)). A
refactor that dropped a quantity was fixed in one attempt with a one-line diff,
and reported fixed once CI and the guard passed. A test contradicting another,
and a test needing a plugin CI does not install, were both given up: Claude
pushed nothing and said why, naming the shortcuts it would not take, and the
service posted that on the PR. Four bugs the run found are fixed. Three cases
show the chain works; how often it fixes real regressions is not measured.

## The data model

The service keeps one table for runs, and a second for
[delegations](#handing-a-fix-to-claude) when that is switched on. Every webhook it accepts becomes one row, and that
row carries the run through triage, review and posting:

```sql
CREATE TABLE runs (
    id            INTEGER PRIMARY KEY,
    -- what the run is: the idempotency key, straight from GitHub
    repo          TEXT    NOT NULL,      -- owner/name
    run_id        INTEGER NOT NULL,
    run_attempt   INTEGER NOT NULL,
    installation  INTEGER,               -- which App installation token to use
    delivery      TEXT,                  -- X-GitHub-Delivery, kept for tracing only
    html_url      TEXT    NOT NULL,
    -- where it is in the queue
    status        TEXT    NOT NULL,      -- see the state machine below
    attempts      INTEGER NOT NULL DEFAULT 0,
    not_before    TEXT,                  -- set when a model quota defers it
    received_at   TEXT    NOT NULL,
    updated_at    TEXT    NOT NULL,
    -- what the agent concluded
    fixture       TEXT,                  -- path of the capture it was shown
    verdict       TEXT,                  -- the Verdict, as JSON
    route         TEXT,                  -- auto_post | human_review
    reason        TEXT,
    evidence_ok   INTEGER,               -- did every citation verify?
    comment       TEXT,                  -- the comment it posted, or would have
    comment_url   TEXT,
    error         TEXT,
    -- who decided it, when a person did
    reviewed_by   TEXT,
    reviewed_at   TEXT,
    review_note   TEXT,
    UNIQUE (repo, run_id, run_attempt)
);
CREATE INDEX runs_status ON runs (status, received_at);
```

The table is denormalised on purpose. A verdict belongs to exactly one run
attempt, is written once, is read whole and is never queried by its fields. A
separate `verdicts` table would add a join and a foreign key and serve no query
the service makes. The verdict *cache* is the one thing kept outside the
database. It is keyed on the model's inputs rather than on a run, and the CLI,
the eval and the dashboard all share it without any of them having a database.

**Indexes, and the queries they exist for**

| index | serves | why this shape |
| --- | --- | --- |
| `UNIQUE (repo, run_id, run_attempt)` | intake, `INSERT OR IGNORE` | The idempotency key. It names the fact a delivery reports, not the delivery itself, so one run attempt is one row however many envelopes it arrives in. `run_attempt` is part of it because a re-run is a new question with new logs. |
| `runs_status (status, received_at)` | the worker's next run; the review queue | Equality on `status` first, then ordering on `received_at`. Both queries read rows off the index already sorted, with no sort step (`EXPLAIN QUERY PLAN`: `SEARCH runs USING INDEX runs_status (status=?)`). `not_before` is left out because it only filters among queued rows, which are few. |
| `id` (rowid) | `GET /runs/{id}`, every update | Free in SQLite. |

Nothing else is indexed. The unfiltered `GET /runs` scans the table and sorts
it, which costs nothing at this size. An index on `received_at` alone is the
fix once it does.

**What "a run is decided once" rests on**

Two mechanisms make two different guarantees, and neither is a lock held in
Python:

- **Intake is idempotent by constraint.** `enqueue` is an
  `INSERT OR IGNORE` against the unique key. A redelivered webhook gets back
  "already known", so it can't queue a second triage or post a second comment.
- **Every claim is a compare-and-set.** `claim_next` and `claim_review` are
  each a single conditional `UPDATE … WHERE id = ? AND status = ? RETURNING *`.
  The `WHERE` holds the expected state, and a returned row means the caller won.
  This is atomic because SQLite runs every statement in a transaction and allows
  one writer at a time: a write statement takes the database's `RESERVED` lock
  before it reads anything. So a second reviewer's `UPDATE` waits for the first
  to commit, then finds the status already moved and matches nothing. That is
  optimistic concurrency control. Nobody holds a lock while deciding, and the
  loser learns at the moment of the write.

The test makes this hold across connections, not only threads.
`test_two_reviewers_approving_at_the_same_moment_post_once` gives each reviewer
their own `Store`, and so their own connection and their own Python lock. Both
start from the same stale read of the run, so both pass `approve`'s own status
check. Exactly one comment is posted, and the other reviewer gets a 409 saying
someone else got there first. Two sibling tests do the same with eight
simultaneous reviewers on each of 25 runs, and with eight workers draining a
50-run queue: no run is claimed twice and none is missed. Each test was checked
against the bug it targets. With the `status` guard dropped from
`claim_review`, two comments are posted. With `claim_next` split into a read
followed by a write, 50 runs were claimed 197 times.

### A run's lifecycle

```mermaid
stateDiagram-v2
    [*] --> queued: webhook (INSERT OR IGNORE)
    queued --> running: claim_next (CAS)
    running --> queued: model quota (429), retried in 30 min<br/>GitHub rate limit, at its reset<br/>or process restart
    running --> posted: auto-post, every citation verified
    running --> dry_run: same, posting switched off
    running --> no_pr: postable, no open PR
    running --> awaiting_review: low confidence, unknown,<br/>proposed fix, failed citation
    running --> failed
    awaiting_review --> approved: claim_review (CAS)
    awaiting_review --> rejected: claim_review (CAS)
    approved --> approved: post cut short<br/>retried at start or at the reset
    approved --> posted
    approved --> dry_run
    approved --> no_pr
    approved --> failed
    posted --> [*]
    dry_run --> [*]
    no_pr --> [*]
    rejected --> [*]
    failed --> [*]
```

There are two CAS transitions, and they are the only places two actors can
compete. Each one enters a state with a single owner: a row in `running`
belongs to the worker that claimed it, and a row in `approved` to the reviewer
who did. So the transitions out of those states (`finish`, `settle`) can be
plain updates by `id`. A re-run on GitHub is not a transition at all. It
arrives as a new `run_attempt`, and so as a new row.

### The patterns, by name

- **Idempotent receiver.** GitHub delivers at least once, so the receiver makes
  a duplicate harmless rather than trying to prevent one. The idempotency key is
  the natural key `(repo, run_id, run_attempt)`, not the delivery GUID, so two
  different envelopes about the same run attempt also collapse into one row.
- **Queue-based load levelling.** GitHub gives up on a delivery after ten
  seconds, and a triage takes minutes. The handler checks the signature, writes
  the row and returns. The worker drains the queue at whatever rate the model
  quota allows.
- **Optimistic concurrency (compare-and-set).** Every state change that two
  actors could race is a conditional update, as described above.
- **Idempotent side effect.** The GitHub comment carries a hidden marker keyed
  on the run. Posting means "find the comment with this marker and edit it, or
  create it". So retrying a post, or re-running the job, edits the one comment
  rather than stacking another.
- **Content-addressed cache.** A verdict is stored under a hash of everything
  the model was shown. Nothing needs invalidating: change an input and the key
  changes with it.

## The dashboard

*The recording at the top of this README shows it on two real repositories; a public version that replays recorded triages runs at [ci-triage.vercel.app](https://ci-triage.vercel.app).*

`dashboard/` is a Next.js app on the Vercel AI SDK. Its setup is in
[dashboard/README.md](dashboard/README.md).

- **Watch a triage.** A run's page streams the agent as it works: its
  reasoning, each tool call as it is made and filled in when it returns, and
  a verdict card that marks every citation *verified* or *not in log*. It is
  the same agent the eval scores, streamed in the AI SDK's UI message protocol
  by pydantic-ai's own adapter, and its answer lands in the same verdict
  cache.
- **Ask about the incident.** Next to it is a second agent, in TypeScript,
  for questions like "would this fail again?". Its tools are typed with Zod on
  the TypeScript side and served by the Python agent's own Pydantic-typed tools
  on the other, so the two agents read exactly the same evidence.
- **Decide the queue.** The review queue lists what the service would not
  post. A run's page re-checks each citation against the capture, so a
  reviewer sees *which* quote failed, and it will not offer to approve one that
  did.
- **See a fix chain.** The public demo replays two recorded delegation chains
  from ci-triage-demo, from the failed run to the outcome: one fixed in a
  single attempt, one the planner handed to a person without a Claude run.

The review token stays on the Next.js server; the browser only talks to the
app.

## Reproducing a failure

A verdict says why a run is red; a reproduction checks it. `ci-triage
reproduce` fetches exactly the run's commit into a throwaway container, runs a
command there, and with `--patch` runs it again with the patch applied:

```bash
uv run ci-triage reproduce pandas__35496694897 \
    -c "pip install -e . && pytest pandas/tests/io/test_x.py" --patch fix.diff
# reproduced, and the patch fixes it
```

Without `-c` it replays the script of the step that failed, read out of the
job's log. That is only a starting point, since the container has the
repository and none of the job's setup steps, and a failing `uses:` step has no
script to replay.

The same thing is a fourth tool for the agent, `reproduce`, behind
`triage --sandbox docker` or `CI_TRIAGE_SANDBOX=docker` for the service. It is
off by default and never used by the eval. A reproduction reaches the network
and a live repository, and the eval's premise is a triage that is offline and
asks the same question next month. Sandboxed verdicts are cached under their own
key, so they never mix with offline ones. A reproduction also cannot be cited:
evidence still has to be a quote from the captured log, so the citation check
means what it did.

The container runs as a non-root user with every capability dropped, no
privilege escalation, a read-only root filesystem, and caps on memory, CPU and
process count. It has network, because fetching the commit and installing
dependencies need it. The inputs reach the script as environment variables and
the patch on stdin, never spliced into its text. `--backend local` runs the same
script unisolated, for testing it without Docker; do not point it at code you
did not write.

## What changes at scale

Today this is one process, with one worker and one SQLite file. That is
deliberate, and it is also the first thing to change. What follows is what
breaks first and what replaces it.

### The bottlenecks, in order

**1. Model token quota, by three orders of magnitude.** One triage costs about
19k tokens over several requests, and Groq's free tier allows a model roughly
ten of those a day. GitHub allows a token or App installation 5,000 API
requests an hour, and capturing and commenting on a run takes about ten. That
is around 500 runs an hour against about ten a day. Adding workers, instances
or hardware does nothing for a service bounded like this. The quota is per
account, so every worker draws from the same bucket. N workers without
coordination just produce N times the 429s.

The 413s from `gpt-oss-20b` are the worked example, because they are a
different failure from a 429 and need different handling:

| | 429 | 413 |
| --- | --- | --- |
| means | the bucket is empty right now | this one request is bigger than the bucket ever holds (8k tokens a minute on the 20b free tier) |
| waiting fixes it | yes | never |
| what the service does | defer the run 30 minutes, up to 6 attempts (`store.defer`) | start the conversation again from scratch, once (`RUN_ATTEMPTS`) |
| why that response | the quota resets | request size depends on how long the agent's loop runs: `core__35505915015` answered in 4.1k tokens once and was refused at 9.0k another time |

The lesson for scaling is that a quota has two dimensions: total tokens over a
window, and the size of a single request. More capacity buys the first. Only a
smaller context buys the second, through tighter log excerpts or capping how
much of the conversation is resent each turn. At volume, the fix for both is a
shared token-bucket limiter in front of the provider, which workers ask before
calling. Otherwise each worker discovers the limit by hitting it.

**2. GitHub API rate limits.** These are second, and per installation, so they
shard naturally across the organisations that install the App. Capture is the
only API-heavy step. One gap: a 403 rate-limit response currently fails the run
rather than deferring it. The response carries `x-ratelimit-reset`, so it
should defer to that time, as a model 429 already does.

**3. SQLite's single writer.** This is last, and not soon: a triage makes a
handful of writes over several minutes. The single-writer lock is what
currently makes the compare-and-sets atomic. It becomes a bottleneck only long
after the model quota has, and it is a hard limit only once a second host needs
the file.

### The sketch

```
GitHub ──webhook──▶ load balancer ──▶ api × N     verify signature, INSERT … ON CONFLICT DO NOTHING
                                          │
                                      Postgres     runs table, same schema
                                          │
                                     worker × M     claim: … FOR UPDATE SKIP LOCKED
                                      │   │   │
              captures (immutable) ◀──┘   │   └──▶ verdict cache (content-addressed)
                                          ▼
                             shared token bucket ──▶ model provider
                                          │
                                          ▼
                         GitHub comment, upsert by marker, one poster per run
```

- **The API tier is already stateless.** Deduplication lives in the database,
  so any instance can take any delivery, including a redelivery of one another
  instance handled. N instances behind a load balancer need no sticky sessions.
- **SQLite becomes Postgres, and the schema moves as it is.** `claim_review`
  ports unchanged. Its expected status sits in the outer `WHERE`, and Postgres
  re-checks that clause against a row it had to wait for. `claim_next` now has
  the same outer guard (added with the concurrency tests). It would also want
  `FOR UPDATE SKIP LOCKED` in its subquery, so that workers skip rows another
  worker holds instead of queueing behind them. `INSERT OR IGNORE` becomes
  `ON CONFLICT DO NOTHING`.
- **Workers need a lease, not a restart sweep.** `requeue_interrupted` treats
  every `running` row at startup as abandoned. That is right for one process
  and wrong for many, where it would steal work a live worker is in the middle
  of. A `claimed_at` column with an expiry, renewed while the worker is alive,
  is the replacement.
- **Captures must be keyed on the attempt and never overwritten.** Today they
  land in `fixtures/<repo>__<run_id>/`. With one worker that is harmless. With
  several, two attempts of one run could overwrite a capture another worker is
  still triaging. Keyed on `(repo, run_id, run_attempt)` in object storage, a
  capture becomes immutable, which the citation check depends on (see below).
- **The verdict cache is what makes the triage step safe to parallelise.** The
  key is a SHA-256 of every input the model sees. So two workers holding the
  same key are answering the same question, and two workers holding different
  keys cannot touch each other's entries. Writes are a rename into place (also
  added with the concurrency tests), so a reader never sees half a file. If two
  workers race to fill one key, the last rename wins with an equivalent answer.
  The worst case is paying for the same answer twice, never getting a wrong
  one. Moving the cache from a local directory to an object store changes
  nothing about this.
- **Posting needs one poster per run.** `upsert_comment` finds the comment and
  then writes it, and nothing on GitHub's side makes that pair atomic. If two
  attempts of the same run were triaged at once, both could find no comment and
  both post one. One worker makes that impossible today. At scale, posting
  should take a per-run lock (`pg_advisory_xact_lock` on a hash of
  `(repo, run_id)`), or the queue should route all attempts of a run to the same
  worker.

### Consistency: what can lag and what cannot

The service has three kinds of state, and they need different guarantees. The
**verdict cache** can be as eventually consistent as anyone likes. A replica
that lags, an entry not yet written, a file another worker is mid-way through
writing: each is a miss, and a miss costs one model call, never a wrong answer.
The key covers every input, so an entry can be absent but never stale. The
**citation check** cannot lag at all. It decides whether a comment may be
posted, so it runs synchronously, on every triage including a cache hit, in the
same process, against the same capture bytes the model was shown. Its result is
never cached. It is only as strong as the capture is immutable, which is why
captures have to be keyed on the attempt before workers multiply. **Run status**
needs per-row linearisability: a transition either happened or it didn't, and
only one actor makes it happen. That is the compare-and-set, and it is the one
place the service relies on the database for correctness rather than for
storage. The outward effect, the comment on GitHub, is at-least-once by nature.
The marker makes it effectively once.

## Built with

Python 3.12 · [Pydantic AI](https://ai.pydantic.dev) for the agent loop and tool
definitions · FastAPI and SQLite for the webhook service · Pydantic v2 at every
boundary · [Logfire](https://logfire.dev) for tracing · httpx · Typer · pytest ·
uv.

## Not done yet

- Labelling the rest of the corpus. This is the slow part and only a human can
  do it, which is why the harness reports what it can without one.
- Delegation on real regressions, not hand-made ones: three demo cases show
  the chain works, not how often it fixes things.
- `dependency` delegation is tested against a scripted GitHub only. Whether
  the Claude GitHub App's token may push a workflow change has not been tried
  on ci-triage-demo.
