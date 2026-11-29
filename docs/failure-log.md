# Failure log

Every failure caused on purpose, what happened, and what changed because of
it. Newest first. The scenarios and their raw numbers are in
[`reports/chaos/`](../reports/chaos/); how they are run is in
[ADR 0001](adr/0001-measure-before-changing.md). So far all runs are local
(real processes, fake GitHub and model); runs against the deployed dev stack
start once it is applied.

| date | system | failure caused | what happened | outcome |
| --- | --- | --- | --- | --- |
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
