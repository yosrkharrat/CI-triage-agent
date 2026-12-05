# Failure log

Every failure caused on purpose, what happened, and what changed because of
it. Newest first. The scenarios and their raw numbers are in
[`reports/chaos/`](../reports/chaos/); how they are run is in
[ADR 0001](adr/0001-measure-before-changing.md). The chaos runs are local
(real processes, fake GitHub and model). Since 5 Dec the service also runs live
on the owner's Mac against real webhooks from `ci-triage-demo`
([ADR 0012](adr/0012-run-on-the-mac-until-a-cloud-is-available.md)).

| date | system | failure caused | what happened | outcome |
| --- | --- | --- | --- | --- |
| 2026-12-05 | Temporal, on the Mac, reproductions on GitHub Actions (first live run) | PR #4's failed run (round-discounts-down) re-run with `CI_TRIAGE_SANDBOX=gha`; the webhook arrived while the stack was stopped, so the public Action had Groq to itself | catch-up replayed attempt 3. Verdict: `regression` at 0.99, both citations verified. Only then a `reproduce` job was dispatched to the keyless `ci-triage-sandbox` repo. Its log shows `pip install pytest` (the setup replayed from the failed job), `::ci-triage::setup-ok`, then the same test failing: `1 failed, 4 passed`. The state showed `ran: true, reproduced: true`, about 30 s after dispatch | held. The false "reproduced" a missing setup would have given (exit 127, `pytest: command not found`) is now `setup failed: command-not-found` ([ADR 0013](adr/0013-reproductions-as-github-actions-jobs.md)) |
| 2026-12-05 | Temporal, on the Mac (first local deploy) | a failed run's webhook delivered while the stack was stopped | smee answered GitHub 200, so GitHub recorded it as delivered. On the next start, `ci-triage catch-up` read the hook's deliveries: replayed 1, already triaged 1, ignored 2. The replayed run was triaged: `regression` at 0.96, both citations verified, held for review because it proposes a fix | held, by the catch-up (replay locally, not a redelivery: GitHub cannot tell what smee dropped) |
| 2026-12-05 | Temporal, on the Mac | a live triage while the public Action triaged the same run on the same Groq key (8k tokens a minute) | 33 rate-limit answers, waited out by the SDK, and three 400 `tool_use_failed`; the in-run retries used up the 12-request budget and the run ended `failed` at `diagnose`, `over_budget`. The Action, on the same run, answered | **open**: an in-run tool-call retry counts against the request budget, and a run that fails this way is never retried (its workflow id is taken). Accepted for now; the free tier is the constraint |
| 2026-12-05 | supervisor | terminal closed (SIGHUP) under the local stack; a process group whose leader died | before the fix, every child survived the supervisor, holding the ports and the model key | **fixed** before the first deploy: SIGHUP is handled, and every group is signalled, even one whose leader has exited (found in review, reproduced in a test) |
| 2026-11-29 | Temporal | worker killed after GitHub stored the comment, before the reply | one comment, edited in place on retry; the run recorded it after 122.5 s | **fixed**: the post step had no heartbeat, so the dead worker was noticed only at its 2-minute timeout. Every activity now heartbeats: 22.2 s |
| 2026-11-29 | Temporal | worker killed mid-diagnosis | resumed on the restarted worker after the 20 s heartbeat timeout; capture not redone; 1 model request paid twice | accepted: the agent conversation is one activity. Detection is slower than v1 (33.2 s against 9.9 s), the price of not assuming a single worker |
| 2026-11-29 | Temporal | all eight scenarios | held | [report](../reports/chaos/temporal-2026-11-29.md) |
| 2026-11-29 | SQLite + typed failures | model unreachable 30 s; 429 with `retry-after` | both now held: 273 s and 0.5 s after recovery | [report](../reports/chaos/typed-failures-sqlite-service-2026-11-29.md) |
| 2026-11-29 | SQLite (v1) | 429 from the model, quota back after 20 s | run parked for 30 minutes regardless of the provider's `retry-after` | **fixed** by typed failures ([ADR 0003](adr/0003-typed-failures.md)) |
| 2026-11-29 | SQLite (v1) | model host unreachable (connection refused) for 30 s | run failed permanently: a connection error has no status code, so it was not recognised as an outage | **fixed** by typed failures |
| 2026-11-29 | SQLite (v1) | webhook delivered while the service restarted | connection refused; GitHub does not redeliver on its own, so the run was lost | **fixed** by splitting intake from the worker ([ADR 0002](adr/0002-temporal-for-durable-execution.md)) |
| 2026-11-29 | SQLite (v1) | 25 deliveries of one run at once; worker killed mid-triage; killed after the comment was stored; 60 s of 503s; 30 runs at once | all held: one comment each, one triage each | [report](../reports/chaos/baseline-sqlite-service-2026-11-29.md) |

Not run yet, from the design doc: the review timer expiring on the deployed
stack (covered locally by `tests/test_temporal.py`), a sandbox escape attempt,
a workflow change shipped without `patched()` (covered by
`tests/test_temporal_replay.py`), and a k6 load test of 200 webhooks in a
minute.
