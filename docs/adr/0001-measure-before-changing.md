# 0001. Measure v1's failure behaviour before changing it

Date: 2026-11-29 · Status: accepted

## Context

v2 replaces the hand-built queue with Temporal. The claim worth making about
that is not "it uses Temporal" but "here is what it changed". v1 had
race tests for its compare-and-set claims, but nobody had killed its worker
mid-run, sent it a webhook while it restarted, or cut its model off. Without
those numbers there is nothing for v2 to be compared against, and the
comparison would be written from expectation.

## Decision

Before touching the service, build a failure harness (`chaos/`) and run it
against v1 as it stood. The harness:

- starts the system under test as real processes with a real database;
- replaces only what it talks to: a fake GitHub and a fake OpenAI-compatible
  model, both on localhost, both scriptable mid-run (slow, 429, 503, port
  closed);
- reads every verdict off the fakes (comments that landed on each PR, model
  requests that were billed), never from the service's own account of itself;
- runs the same scenarios unchanged against each system under test.

## Alternatives

- **Unit tests with mocks.** Already existed. They test the code paths someone
  thought of; a SIGKILL tests the ones nobody did.
- **Test against the deployed stack only** (the design doc's first plan).
  Kept as the second step, but a cloud run is slow, costs money and cannot be
  repeated on every change. The local harness found all three v1 breaks in
  half an hour.

## Consequences

- The baseline found three ways v1 loses or stalls a run, none known before:
  a delivery during a restart is lost, an unreachable model fails a run for
  good, and a 429 parks a run for 30 minutes whatever `retry-after` says
  ([report](../../reports/chaos/baseline-sqlite-service-2026-11-29.md)).
- Each later change gets its own column, so the effect of typed failures
  (0003) is separated from the effect of Temporal (0002).
- The fakes are a model of GitHub and of a provider. A behaviour they do not
  model (GitHub's own retry of a 5xx delivery, a provider's partial response)
  is not tested.
