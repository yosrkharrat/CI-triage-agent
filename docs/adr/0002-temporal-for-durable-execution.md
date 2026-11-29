# 0002. Temporal replaces the SQLite queue

Date: 2026-11-29 · Status: accepted

## Context

v1 runs its own durable execution: a `runs` table, a worker thread that
claims rows with a compare-and-set `UPDATE … RETURNING`, a `not_before`
column for retries, a sweep at startup that requeues anything left
`running`, and a second state machine for delegations. It is correct (it is
race-tested) and it is a lot of code that is not about CI triage. It also
has limits the baseline (0001) measured: intake and work share a process, a
crash re-runs the whole triage, and scaling past one process needs leases
that do not exist yet.

## Decision

One Temporal workflow per failed run attempt, id `triage/<repo>/<run>/<attempt>`:
capture → diagnose → verify citations → reproduce (optional) → decide →
wait for review (when needed) → post. Each step is an activity with its own
timeout and retry policy. The webhook intake only starts workflows; a
separate worker process runs them.

What carries over unchanged: the agent, the citation check, the routing rule
(`decide()` is imported into the workflow), the comment marker that makes a
re-post an edit, the verdict cache.

## Alternatives

- **Keep the queue, move it to Postgres** with `FOR UPDATE SKIP LOCKED` and
  worker leases. The README sketched this for scale. It keeps every
  hand-written mechanism and adds leases; durable timers for the review
  deadline and for delegations would still be hand-written.
- **A task queue (Celery, RQ, Cloud Tasks).** Retries and a queue, but no
  memory of which steps finished, no durable timers, no human-in-the-loop
  primitive. A crash still re-runs the task from the top.
- **Temporal Cloud instead of self-hosting.** Same code; see 0006.

## Consequences

Gained, measured against the SQLite service with typed failures
([TEMPORAL.md](../../TEMPORAL.md)): a delivery during a worker restart is
kept (was lost); recovery from a model outage takes 11–23 s instead of
243–273 s; 30 simultaneous runs finish in 10.5 s instead of 33.4 s; a crashed
step resumes without redoing the steps before it; the review deadline is a
durable timer.

Paid:

- **Determinism.** Workflow code is replayed from history, so it may not read
  the clock, the disk or the network, and changing the routing rule or the
  step order breaks every run in flight unless guarded by `workflow.patched`.
  A replay test (`tests/test_temporal_replay.py`) guards the step order.
- **Schema evolution.** Activity results are stored as JSON in histories; a
  new required field breaks the replay of older runs.
- **Operations.** A Temporal server (and its database) to run, and three
  processes where there was one.
- **Slower crash detection**: 33.2 s from kill to comment, against 9.9 s.
  v1 requeued everything at restart because it knew it was the only worker;
  Temporal waits for the 20 s heartbeat timeout. Every activity must
  heartbeat, or a crash is noticed only at its start-to-close timeout (the
  post step took 122.5 s until it did).
- **A crash still pays for one model request twice**: the agent's
  conversation is a single activity, so a retry restarts it. Splitting the
  agent loop into one activity per model turn would fix that, at the cost of
  the conversation crossing the history.
- **Delegation has not moved yet.** It still runs on the SQLite engine; the
  Temporal intake refuses to start with it enabled rather than drop it.
