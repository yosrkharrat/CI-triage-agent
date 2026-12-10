# 0015. Delegation is a detached child workflow, one per pull request

Date: 2026-12-10 · Status: accepted · Supersedes the "delegation has not moved"
consequence of 0002

## Context

Delegation hands an eligible fix to Claude and follows the fix branch's CI
until it is fixed, given up, or out of time. It ran only on the SQLite engine,
as a state machine over a `delegations` table. Two things moved it: a webhook
handler that queued follow-up runs, and a housekeeping loop that polled for
approvals, Claude's push, closed pull requests and deadlines. The Temporal
intake refused to start with `CI_TRIAGE_DELEGATE` set, so on the engine the
service actually runs on (0012), delegation was off.

It waits hours for events from outside, with deadlines: what Temporal is for.

## Decision

- **A workflow of its own, `delegation`, started by the triage workflow as a
  child with `ParentClosePolicy.ABANDON`.** The diagnosis is final in minutes;
  the fix takes hours. The triage run records the child's id, or why there is
  none, and finishes without waiting for it.
- **Its id is `delegation/<repo>/<pr>`.** The server refuses to start a second
  while one runs, which is the SQLite engine's "one open delegation per PR"
  unique index, held by Temporal instead of by a check that could race.
- **Events are signals; nothing polls.** The intake signals `fix_run` for a
  completed run on the fix branch or of the fix workflow, and `pull_changed`
  for a pull request that is pushed to, closed or reopened. A deadline is a
  durable timer. A fix-branch run carries no PR number, so the intake finds
  its delegation by listing the running ones and matching the fix branch kept
  in each one's memo; at most one runs per PR, so the list stays short.
- **The rules are shared, not ported.** The judgement of a fix-branch run and
  of the fix workflow's run were lifted out of the SQLite engine's
  `follow_up` into `service.judge_fix_run` and `service.fix_workflow_outcome`;
  both engines call them, as both call `delegate.eligible` and the planner.
- **One approval, as before.** Approving a proposed delegation also approves
  the diagnosis it rests on, by a `vouch` signal to the triage workflow. In
  `auto` mode the triage workflow approves its own diagnosis once the
  delegation has started. Rejecting the diagnosis rejects a delegation still
  waiting on it, by a `diagnosis_rejected` signal the other way.
- **A run that cannot be judged is skipped, not fatal.** When GitHub or a
  sandbox trial fails past its retries on one run, the error is recorded and
  the delegation keeps waiting for the next run or its deadline, as the SQLite
  engine fails that one follow-up and keeps the delegation. Only a step it
  cannot go on without (the dispatch) closes it, with a note on the PR.
- **The state reads as the SQLite row.** `DelegationState` has the
  `Delegation` row's field names, so `GET /delegations` serves the dashboard
  from either engine. A delegation is addressed by the failed run it fixes;
  the routes resolve that to a workflow id *and run id*, since every
  delegation on a PR shares the id.

## Alternatives

- **The triage workflow runs the delegation itself, waiting for the fix.** One
  workflow instead of two, but the triage run would stay open for hours with
  its comment long posted. Its id is the run attempt, so it could not hold the
  per-PR guarantee.
- **A delegation id per failed run (`delegation/<repo>/<run>`).** The intake
  could signal by id without listing. Two workflows failing on the same commit
  would then start two delegations on one PR, and two Claude runs.
- **Custom search attributes** to find a delegation by fix branch. They must
  be registered on every server, the dev server included; the memo needs
  nothing.
- **Keep polling, in a scheduled workflow.** It reproduces the housekeeping
  loop's delay and API calls for events GitHub already sends.

## Consequences

- Delegation works on the Temporal engine. The SQLite engine keeps its own,
  unchanged in behaviour; both are tested.
- The GitHub App's webhook should send **Pull requests** as well as **Workflow
  runs**. Without it a closed PR's delegation stays open until its next CI run
  or its deadline.
- A dispatch is not idempotent: each one GitHub accepts starts a Claude run.
  It is retried at most three times, where the SQLite engine retried on every
  poll; a lost answer to an accepted dispatch can still start a second run.
- A run of the fix workflow from an earlier attempt is ignored by its attempt
  number, read from the run name; a redelivered run is judged once.
- Run end to end on ci-triage-demo on 10 Dec 2026: one regression, fixed on
  the first attempt (`reports/temporal-delegation-e2e-2026-12-10.md`). The
  workflows are also tested on a dev server with stub activities, the
  activities against the SQLite engine's fake GitHub, and a recorded history
  replays.
