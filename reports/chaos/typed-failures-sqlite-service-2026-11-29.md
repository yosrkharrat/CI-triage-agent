# Failure tests: sqlite-service, after typed failures

| scenario | expected | held? | observed |
| --- | --- | --- | --- |
| `duplicate-webhooks` | 1 comment, 2 model requests | **held** | deliveries=25, accepted_http=25, comments=1, model_requests=2, status=posted |
| `kill-mid-triage` | 1 comment; the run finishes after restart | **held** | comments=1, model_requests=3, wasted_requests=1, seconds_kill_to_comment=9.8, status=posted |
| `kill-after-comment` | 1 comment, edited in place on retry | **held** | comments=1, edits_of_the_one_comment=1, model_requests_after_restart=0, status=posted |
| `webhook-while-down` | the run is still triaged once the service is back | **broke** | delivery_response=ConnectError, comments=0, status=None |
| `model-unreachable` | the run is retried and triaged once the provider is back | **held** | outage_seconds=30.0, comments=1, seconds_from_recovery_to_comment=272.8, status=posted |
| `model-quota-429` | triaged soon after the quota is back | **held** | quota_back_after_seconds=90.0, comments=1, seconds_from_quota_back_to_comment=0.5, status=posted, refused_requests=1 |
| `model-outage-503` | triaged soon after the provider recovers | **held** | outage_seconds=60.0, refused_requests=3, comments=1, seconds_from_recovery_to_comment=242.6, status=posted |
| `burst-30` | 30 comments, none doubled | **held** | runs=30, model_delay_seconds=0.5, commented=30, double_commented=0, model_requests=60, latency_p50=17.4, latency_p95=31.1, latency_max=33.3, makespan_seconds=33.4 |

- `kill-mid-triage`: 1 model request(s) paid twice: the triage starts again from scratch after a crash.
- `webhook-while-down`: GitHub does not retry a failed delivery on its own. The run is lost until a person redelivers it from the App's settings.
