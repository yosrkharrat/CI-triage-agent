# 0005. The eval gate fails on a significant drop, not a fixed one

Date: 2026-11-29 · Status: accepted

## Context

CI scores the 43 captured runs and should fail a change that makes the agent
quote logs less faithfully. The design doc first set the rule at "a drop of
more than 3 points in citation rate". The baseline is 44 verified of 48
citations (92%). At 48 citations one citation is 2 points, so a 3-point rule
fails on a difference of two quotes, which a re-run of an unchanged prompt
can produce.

## Decision

`ci-triage gate` (`src/ci_triage/gate.py`) compares an eval report with a
committed baseline (`regression/baseline.json`) and fails when:

1. the baseline rate lies above the new rate's 95% Wilson interval. Against
   44/48, a sweep of 48 citations fails at 40 or fewer (83%);
2. any confident verdict that would be auto-posted rests on a quote the log
   does not contain (no tolerance);
3. the sweep stopped early or answered fewer fixtures than the baseline
   requires (a subset proves nothing either way).

The verdict cache is keyed on a hash of every model input and is restored in
CI, so a change that leaves the prompt, the log reduction and the model alone
re-scores for free; one that changes them pays for exactly the fixtures it
changed.

## Alternatives

- **Fixed threshold (3 points).** Simple, and flaky at this sample size.
- **Run the sweep several times and average.** Cuts noise, multiplies cost,
  and the free tier allows about ten triages a day.

## Consequences

- The gate catches a drop of about 9 points, not 3. Smaller regressions need
  a larger corpus to see; the design doc's plan to add captured runs weekly is
  what tightens it.
- The existing 120b report does not pass: that sweep was stopped by the daily
  quota after 28 fixtures. The gate needs a paid model key in CI.
- Category accuracy, latency and cost per run are reported by the eval but
  not gated yet.
