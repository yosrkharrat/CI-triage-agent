# Delegation on the Temporal engine, end to end on ci-triage-demo (10 Dec 2026)

The first live run of delegation as a Temporal workflow (ADR 0015), on one pull
request broken on purpose. The stack ran on the owner's Mac
(`scripts/local_up.py`: Temporal dev server, intake, worker, smee relay) with
`CI_TRIAGE_DELEGATE=auto`, `CI_TRIAGE_MODEL=google:gemini-3.5-flash` and
`CI_TRIAGE_POST_COMMENTS=true`. Claude ran in the demo repository's fix
workflow on a Claude subscription. The webhook was subscribed to **Pull
requests** as well as **Workflow runs** for this run.

One hand-made case. It shows the Temporal chain works end to end and how it
rode out a provider outage, not how often delegation fixes real regressions.

## Outcome

| PR | what was broken | diagnosis | outcome | attempts |
| --- | --- | --- | --- | --- |
| [#11](https://github.com/yosrkharrat/ci-triage-demo/pull/11) | merging a repeated SKU into its line replaces the line's quantity instead of adding to it | regression, 1.00, one citation, verified | **fixed**: draft [#12](https://github.com/yosrkharrat/ci-triage-demo/pull/12), CI green, guard clean | 1 |

Claude's commit, `claude[bot]`, the change the diagnosis suggested:

```diff
             if item.sku == sku:
-                self.items[n] = Item(sku, item.unit_price, quantity)
+                self.items[n] = Item(sku, item.unit_price, item.quantity + quantity)
                 return
```

## Timeline (UTC)

| time | what |
| --- | --- |
| 19:34:09 | PR #11 opened |
| 19:34:47 | CI's failure reached the intake through smee; triage workflow started |
| 19:35–19:41 | diagnose: Gemini answered 503 "high demand" twice; each was a typed `provider_down`, retried with backoff |
| 19:41:03 | verdict verified; sandbox reproduction (GitHub Actions) reproduced the failure, exit code 1 |
| 19:41:33 | delegation workflow `delegation/yosrkharrat/ci-triage-demo/11` started; diagnosis posted, approved by `ci-triage[auto]` |
| 19:41:52 | planner hit the same 503; delegated without a plan, as designed |
| 19:41:55 | brief dispatched to the fix workflow |
| 19:42:48 | the fix workflow's run was signalled; Claude had pushed; draft PR #12 opened |
| 19:43:33 | CI on the fix branch signalled and judged: fixed |

Nine and a half minutes from the PR to the verdict, six of them waiting out
Gemini. Nothing polled: every step after the dispatch was a webhook turned
into a signal.

## What the run found

1. **The patch trial runs without the job's setup.** After CI passed, the
   sandbox tried the patch and reported "could not reproduce: setup failed at
   command-not-found". The trial (`sandbox.try_patch`) runs the failing
   command without replaying the job's earlier steps, so `pytest`, installed
   by `pip install pytest` in CI, was missing. The reproduction during triage
   replays those steps (`TriageContext.failing_setup`) and reproduced the
   failure. An inconclusive trial is only flagged to the reviewer, so it did
   not change the outcome. It is shared code, so the SQLite engine had the same
   gap. Fixed alongside this report: the delegation carries the failing job's
   setup, and `try_patch` replays it before both runs, on both engines and in
   `ci-triage try`.
2. **The demo's own triage Action and the service share a comment.** The
   repository's `ci-triage` Action (Groq) posted its diagnosis first, at
   19:35:59; the service's diagnosis, posted later, carries the same run
   marker, so it edited that comment rather than adding a second. One comment
   per run held, with the service's text under `github-actions[bot]`'s name.

Also seen, working as designed: the delegation's one PR comment moved from
"handed to Claude" to "fix ready" by editing, and the provider outage cost
time, not the run.

## Second run, after the patch trial was fixed

The same stack, restarted on `main` once the setup replay had merged, on
[#13](https://github.com/yosrkharrat/ci-triage-demo/pull/13): a PR that caps
discounts at half the subtotal with `max` where it means `min`, so every total
takes the full cap. Two existing tests and the new one fail.

| PR | diagnosis | outcome | attempts |
| --- | --- | --- | --- |
| [#13](https://github.com/yosrkharrat/ci-triage-demo/pull/13) | regression, posted automatically; the sandbox reproduced the failure | **fixed**: draft [#14](https://github.com/yosrkharrat/ci-triage-demo/pull/14), CI green, guard clean, and the sandbox confirmed the patch | 1 |

Claude's commit, `claude[bot]`:

```diff
-        discount = max(discount, MAX_DISCOUNT)
+        discount = min(discount, MAX_DISCOUNT)
```

| time (UTC) | what |
| --- | --- |
| 20:12:30 | PR #13 opened |
| 20:12:53 | CI's failure reached the intake; capture, then diagnose |
| 20:14:53 | verdict verified; the sandbox reproduced the failure |
| 20:15:09 | delegation started; diagnosis posted, approved by `ci-triage[auto]` |
| 20:15:59 | planner hit a Gemini 503; delegated without a plan |
| 20:16:09 | brief dispatched |
| 20:16:54 | Claude had pushed; draft PR #14 opened |
| 20:18:09 | CI on the fix branch judged: fixed |

Five and a half minutes from the PR to the verdict.

**The patch trial now runs.** The "fix ready" note says *"sandbox: reproduced,
and the patch fixes it"*: the sandbox replayed `pip install pytest`, saw the
failure at the PR's commit, and saw it pass with Claude's patch. That is a
check independent of the repository's CI, and nothing was left for a reviewer
to look at.

**Found and fixed:** a planner failure lost its reason on the Temporal engine.
The SQLite engine records "the planner failed: …" in `plan_checks`, which the
dashboard shows; the Temporal activity returned the reason without the checks,
so the delegation recorded neither. It now returns them in the SQLite shape.
