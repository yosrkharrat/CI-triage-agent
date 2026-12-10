# 0004. The human review gate is a workflow update, not a signal

Date: 2026-11-29 · Status: accepted

## Context

A verdict that may not be posted on its own waits for a person. In v1 a
review is a compare-and-set from `awaiting_review` to `approved` or
`rejected`; the loser of two simultaneous reviews gets a 409. The design doc
first planned a Temporal signal for this.

## Decision

`review(decision)` is a workflow **update** with a validator.

- The validator runs before the update is written to history. It refuses a
  run that is not awaiting review, a run already decided, and an approval of
  a verdict whose citations failed (a person can vouch for a judgement, not
  for a quote the log does not contain).
- Updates are handled one at a time, so of two simultaneous approvals the
  second sees the first and is refused. The API turns that into a 409.
- The handler returns once the decision has been acted on, so the reviewer
  learns whether the comment was posted, or why not.

The wait is `workflow.wait_condition` with a timeout (a durable timer); a run
nobody reviews is closed when it fires.

## Alternatives

- **A signal.** Fire-and-forget: the sender gets no result and cannot be
  refused. Two approvals would both be accepted into history, and the
  workflow would have to ignore the second and find a way to tell its sender.
  The 409 that v1 gives would be lost.

## Consequences

- `tests/test_temporal.py` sends 8 approvals at once to one run: exactly one
  wins, 7 are refused, one comment is posted. That replaces v1's race test of
  the compare-and-set.
- An update needs a worker running to be validated; with every worker down a
  review call waits or times out, where v1 would have answered from the
  database.
- The design doc's "edit" decision (approve with a changed summary) was
  built on 2026-12-10, on both engines: an approval may carry a `VerdictEdit`
  of the summary and the suggested fix. The evidence and the category are not
  editable, the agent's verdict is kept as it was with the edit beside it,
  the posted comment names the reviewer who edited it, and the validator
  refuses an edit with a rejection.
