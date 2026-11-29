# 0003. One `classify()` turns every exception into a typed failure

Date: 2026-11-29 · Status: accepted

## Context

v1 decided whether to retry by inspecting whatever was raised, in three
places: `status_code == 429` for quota, `status_code in {500, 502, 503, 504,
529}` for outages, `isinstance(exc, RateLimited)` for GitHub. Anything else
was permanent. pydantic-ai raises a connection failure as a plain
`ModelAPIError` with no status code, so 30 seconds of network trouble failed a
run for good. The baseline (0001) caught it.

## Decision

`ci_triage.failures.classify(exc) -> Failure` is the only place an exception
is interpreted. A `Failure` is a pydantic model: a `FailureKind` (quota,
provider down, too large, bad output, over budget, model refused, GitHub rate
limited, GitHub down, GitHub denied, bug), a message, and the wait the source
asked for (`retry-after`, GitHub's reset time). Retry decisions read
`kind` and `retry_after` only.

- In the SQLite service, `_wait_out` defers retryable kinds by `retry_after`,
  or a per-kind default when there is none.
- In Temporal, every activity raises `ApplicationError(type=kind,
  non_retryable=not retryable, next_retry_delay=retry_after)`, and the retry
  policies list the kinds that are never retried.

## Alternatives

- **Patch the one missing case** (treat `ModelAPIError` as an outage). Fixes
  the bug that was found and leaves the shape that produced it.
- **Let Temporal retry everything.** Retries a 413, a bad API key and a bug
  until the schedule-to-close timeout, spending quota on each.

## Consequences

- On the SQLite service alone, before any Temporal: an unreachable model is
  waited out (was: failed for good), and a 429 is retried 0.5 s after the
  quota is back (was: 30 minutes)
  ([report](../../reports/chaos/typed-failures-sqlite-service-2026-11-29.md)).
- A `Failure` crosses process boundaries intact: stored on a run, carried in
  an `ApplicationError`'s details, asserted on in tests.
- A new provider's error shape needs one new branch in `classify`, and a test
  in `tests/test_failures.py`.
