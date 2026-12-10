# Rebuilding the service on Temporal

The webhook service ran its own queue: a SQLite `runs` table, one worker
thread, compare-and-set claims, a restart sweep, and a `not_before` column for
deferred retries. This is the same pipeline rebuilt as one Temporal workflow per
failed run, with every step's input and output typed, and what each change
bought measured by a failure harness that runs unchanged against both.

Status: running locally against the Temporal dev server, and measured. All
eight failure scenarios hold on Temporal; three of them broke or stalled on
the SQLite service. Not deployed yet (see [infra/](infra/README.md)).

## What moved where

| | SQLite service (`service.py`) | Temporal (`temporal/`) |
| --- | --- | --- |
| a run | a row in `runs` | a workflow, id `triage/<repo>/<run>/<attempt>` |
| duplicate delivery | `INSERT OR IGNORE` on `(repo, run_id, run_attempt)` | start refused: the workflow id exists (`REJECT_DUPLICATE`) |
| the queue | `claim_next`: a compare-and-set `UPDATE … RETURNING` | a task queue; the server hands each task to one worker |
| crash recovery | `requeue_interrupted` at startup: every `running` row goes back | heartbeats stop; the step is retried on any worker after 20 s |
| what a crash re-runs | the whole triage, capture included | the step that was running; earlier results are in the history |
| retries | `store.defer` with a fixed wait per kind, polled every 60 s | a retry policy per step; `retry-after` becomes `next_retry_delay` |
| never retried | anything `_wait_out` did not recognise | `non_retryable_error_types`: every `FailureKind` that waiting cannot fix |
| the human gate | `claim_review`: CAS from `awaiting_review` | a workflow update with a validator; updates run one at a time |
| review timeout | none | a durable timer (7 days) |
| intake vs work | one process | two: the intake holds no work, the worker holds no webhooks |
| read model | `GET /runs` reads the table | `GET /runs` lists workflows; each answers a `state` query |

Unchanged: the agent, the citation check, the routing rule (`decide()` is
imported into the workflow as is), the comment marker that makes a re-post an
edit, and the verdict cache.

## Typed contracts

Every activity takes one pydantic model and returns one (`temporal/contracts.py`),
through Temporal's pydantic data converter. So every step's input and output is
validated on both sides and stored in the history as JSON that can be read
months later.

Failures are typed too (`failures.py`). `classify()` is now the one place a
raised exception becomes a `Failure` with a `FailureKind`, and the activity
wrapper raises it as an `ApplicationError` whose `type` is that kind. The retry
policies name the kinds that are never retried, and the SQLite service uses
the same `classify()`. Before this, failures were recognised by poking at
whatever was raised, in three places, and anything unrecognised was permanent.
That is how the first baseline bug below happened.

## The failure tests

`python -m chaos --sut <sqlite-service|temporal>` runs each scenario against a
fresh system: real processes, real database, a fake GitHub and a fake
OpenAI-compatible model on localhost (`chaos/fakes.py`). Every verdict is read
off the fakes, not the service: comments that landed on each PR, model
requests that were billed. The model triages in two turns (read logs, answer).

| scenario | baseline (SQLite) | + typed failures (SQLite) | Temporal |
| --- | --- | --- | --- |
| 25 deliveries of one run, at once | 1 comment, 2 requests | same | 1 comment, 2 requests |
| worker killed mid-triage | held; **1 request paid twice**; 9.9 s kill to comment | same | held; capture not redone, **still 1 request paid twice**; **33.2 s** kill to comment |
| killed after GitHub stored the comment | 1 comment, edited in place on retry | same | 1 comment, edited in place; 22.2 s until the run knows (**122.5 s** before the post step heartbeated)² |
| delivery while the worker restarts | **lost** (intake was down too) | **lost** | held: accepted (200), triaged once the worker is back |
| model unreachable for 30 s | **failed for good** | held, 273 s after recovery | held, **10.8 s** after recovery |
| 429, quota back after 90 s | **parked 30 min**¹ | held, 0.5 s after the quota is back | held, 0.9 s after |
| 60 s of 503s | held, 243 s after recovery (3 refused requests) | held, 243 s | held, **22.8 s** after recovery (12 refused requests) |
| 30 runs at once, 0.5 s per model turn | p50 17.2 s, p95 30.9 s, makespan 33.4 s | same | p50 **9.3 s**, p95 9.6 s, makespan **10.5 s** |

¹ The baseline ran this scenario with a 20 s window and no `retry-after`
header; the window was lengthened to 90 s (with the header) before the typed
run, because the OpenAI SDK sleeps through any `retry-after` of 60 s or less on
its own, which would measure the SDK rather than the service. The baseline code
ignored the header and deferred every 429 by a fixed 30 minutes, so its result
does not depend on either change.

² The first Temporal run found this. The post step had no heartbeat, so a
worker killed while GitHub was storing the comment was noticed only when the
step's 2-minute start-to-close timeout ran out. Every activity now heartbeats;
both measurements are in [`reports/chaos/`](reports/chaos/).

What typing alone bought: two of the three breaks closed with no new
infrastructure. What it did not: the run lost during a restart (the intake and
the worker are one process), the request paid twice after a crash, and the
fixed 5-minute wait after an outage (243–273 s of dead time once the provider
is back). Those are what the Temporal column had to move.

Reports: [`reports/chaos/`](reports/chaos/).

## What Temporal gained

Measured, against the SQLite service *after* typed failures, so what is left
is Temporal's own effect:

- **No lost deliveries during a worker restart.** The intake holds no work,
  so killing the worker no longer takes the webhook endpoint down with it.
  This one is architecture more than Temporal: a SQLite service split into two
  processes would get it too, but the split is natural only once the queue
  lives outside the process.
- **Outages end when the provider comes back, not when a timer does.** 10.8 s
  and 22.8 s from recovery to comment, where the service's fixed 5-minute
  deferral cost 243–273 s. The price is more requests to a provider that is
  down (12 refused against 3 over a minute of 503s): a backoff that starts at
  5 s and doubles to 2 min asks more often than one 5-minute wait.
- **Concurrency for free.** 30 simultaneous runs finished in 10.5 s instead of
  33.4 s, because a worker runs 4 triages at once where the SQLite service ran
  one. That concurrency was always possible in the old design; it was not
  safe without leases, and Temporal's task queue is the lease.
- **A crash resumes at the step, not the run.** The capture is not redone.

What it did not gain, or made worse:

- **Slower crash detection.** 33.2 s from kill to comment, against 9.9 s. The
  SQLite service requeued every `running` row the moment it restarted, which
  is only correct because it knew it was the only worker. Temporal cannot know
  that, so it waits for the heartbeat timeout (20 s) before giving the step to
  another worker. A shorter timeout trades this against heartbeat traffic.
- **The model request is still paid twice after a crash.** The whole agent
  conversation is one activity. Making each model turn its own activity would
  fix it, and would put the conversation in the workflow history.
- **A gap only a test found.** The first Temporal run took 122.5 s to record a
  comment GitHub already had, because the post step did not heartbeat. Fixed,
  then measured again at 22.2 s. The SQLite service had no equivalent: its
  restart sweep did not depend on per-step timeouts at all.

## What determinism cost

These are costs paid while writing `workflow.py`, not general warnings.

1. **The routing rule became versioned code.** `decide()` runs inside the
   workflow, so it is replayed. Raising the confidence threshold changes what a
   replayed run does after its verdict: a run that was waiting for review
   would now take the post branch, and its history says it waited. That is a
   `NondeterminismError` on every run in flight. A policy change now needs a
   `workflow.patched("threshold-0.8")` branch, kept until no run started
   before it is still open (up to the 7-day review timeout). In the SQLite
   service it was a constant.
2. **Step order is frozen for runs in flight.** Moving `verify_citations`
   before `diagnose`, or adding a step in the middle, is the same error.
   `tests/test_temporal_replay.py` replays a recorded start and fails if the
   first step is not `capture`; it is the guard for this, and it caught a
   mismatch on purpose: "Activity type of scheduled event 'diagnose' does not
   match activity type of activity command 'capture'".
3. **Activity results became a schema with old readers.** A history stores
   `Diagnosis` as JSON. Adding a required field to it means a run started
   before the change cannot deserialise its own past. Every field added since
   has to be optional, forever, or the old runs have to finish first.
4. **No clock, no disk, no imports with side effects in workflow code.**
   `updated_at` is `workflow.now()`, the citation check is an activity even
   though it is pure (it reads the capture from disk), and the workflow
   imports the service's modules through `imports_passed_through()`, which
   is a promise, not a check, that they are deterministic.
5. **Deploys need an order.** A rolling deploy briefly has old and new workers
   polling one queue, and an old worker replaying a new history (or the
   reverse) fails the task. The deploy updates the worker before the intake,
   which avoids new workflows reaching old code but not old workflows reaching
   new code. The real fix is worker versioning (build ids), not done yet.
6. **Payloads live in the history.** `Capture` carries the run's metadata (a
   few KB) into three activities, so it is stored three times. Logs never
   enter the history (only the capture's path does), which keeps a run far
   from the 2 MB payload limit.
7. **A local dev loop needs a server.** The SQLite service was one process.
   Now running it means the Temporal dev server, the intake and the worker,
   and testing the workflow end to end needs the dev server binary.

## Delegation

Handing a fix to Claude and following it through CI runs here too, as a
second workflow, `delegation` (`src/ci_triage/temporal/delegation.py`, ADR
0015). The triage workflow starts it as a child, detached
(`ParentClosePolicy.ABANDON`), once a verdict is eligible: the diagnosis is
final in minutes, the fix takes hours.

On the SQLite engine it was a state machine over a table, moved by a webhook
handler that queued follow-up runs and a housekeeping loop that polled for
approvals, pushes, closed PRs and deadlines. Here nothing polls:

| SQLite engine | Temporal |
| --- | --- |
| unique index: one open delegation per PR | workflow id `delegation/<repo>/<pr>`: the server refuses a second while one runs |
| follow-up rows queued by the webhook | the intake signals `fix_run` to the delegation, found by the fix branch in its memo |
| housekeeping notices Claude's push | the fix workflow's own run is signalled; a push opens the draft PR then |
| housekeeping notices a closed or pushed PR | a `pull_request` webhook signals `pull_changed` |
| `deadline` column checked on each poll | a durable timer |
| approving the delegation approves its diagnosis | the same, by a `vouch` signal to the triage workflow |
| rejecting the diagnosis rejects a waiting delegation | the same, by a `diagnosis_rejected` signal to the delegation |
| a follow-up that fails leaves the delegation open | a run that cannot be judged is skipped; the next one, or the deadline, decides |

What decides "fixed" did not move, and is not copied: eligibility and the
brief (`delegate.py`), the planner, and the judgement of a fix-branch run and
of the fix workflow (`service.judge_fix_run`, `service.fix_workflow_outcome`)
are the functions the SQLite engine calls.

Two things are weaker than they could be. A missed `pull_request` webhook
leaves a closed PR's delegation open until its next CI run or its deadline
(two hours), where housekeeping would have noticed on its next poll. And a
dispatch GitHub accepted but whose answer was lost is retried, which would
start a second Claude run; it is retried at most three times.

## The dashboard

The dashboard (`dashboard/`) was written against the SQLite engine's API, and
the Temporal intake serves that same contract, so it reads either engine with
no branch of its own:

- `GET /runs`, `GET /runs/{id}` and `POST /runs/{id}/approve|reject`, in the
  SQLite engine's `RunRecord` shape. A run's id is its GitHub run id, and it
  resolves to the newest attempt's workflow. Temporal's own view
  (`workflow_id`, `temporal_status`, `step`) rides along. The per-attempt
  routes, `/runs/{owner}/{repo}/{run}/{attempt}`, stay.
- `GET /delegations` and its routes, in the `Delegation` row's shape (above).
- `/api/...`: the fixture browser, live triage, and a queued verdict with each
  citation checked again, which reads the capture path the triage workflow
  keeps on its state.

A run's page draws the rail-map tracker from the workflow's current `step`
(`dashboard/lib/progress.ts`), and re-renders every three seconds while the
run, or a delegation it started, is still moving, and not while the tab is
hidden. Polling the `state` query, rather than streaming, is plenty at this
volume, and needs nothing from the workflow but the step it already reports.
A run on the SQLite engine, which reports no step, reads as investigating
until it lands.

## Running it

```bash
temporal server start-dev                       # https://docs.temporal.io/cli#install
uv run ci-triage serve --engine temporal        # webhook intake, :8000
uv run ci-triage worker                         # the workflow and its activities
uv run python -m chaos --sut temporal           # the failure tests
```
