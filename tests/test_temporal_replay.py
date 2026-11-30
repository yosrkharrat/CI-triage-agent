"""The triage workflow under Temporal's sandbox, with no server at all.

`Replayer` runs workflow code against a recorded history, in process. A history
holding only the start of a run is enough to prove three things a server-backed
test would otherwise be needed for: the workflow module imports cleanly inside
Temporal's determinism sandbox, its inputs survive the pydantic data converter,
and its first step is the capture activity. The full behaviour is in
`test_temporal.py`, which needs the Temporal CLI's dev server.
"""

from __future__ import annotations

import asyncio
import base64
import json

import pytest

pytest.importorskip("temporalio")

from temporalio.client import WorkflowHistory
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.worker import Replayer

from ci_triage.temporal.contracts import TASK_QUEUE, RunRef, TriageOptions
from ci_triage.temporal.workflow import TriageWorkflow

REF = RunRef(repo="acme/widgets", run_id=42, run_attempt=1, html_url="https://x")


def _payload(model: object) -> dict:
    p = pydantic_data_converter.payload_converter.to_payloads([model])[0]
    return {
        "metadata": {k: base64.b64encode(v).decode() for k, v in p.metadata.items()},
        "data": base64.b64encode(p.data).decode(),
    }


def _history(*events: dict) -> WorkflowHistory:
    t = "2026-11-29T12:00:00Z"
    started = {
        "eventId": "1", "eventTime": t,
        "eventType": "EVENT_TYPE_WORKFLOW_EXECUTION_STARTED",
        "workflowExecutionStartedEventAttributes": {
            "workflowType": {"name": "triage"},
            "taskQueue": {"name": TASK_QUEUE, "kind": "TASK_QUEUE_KIND_NORMAL"},
            "input": {"payloads": [_payload(REF), _payload(TriageOptions(model="m"))]},
            "workflowTaskTimeout": "10s",
            "originalExecutionRunId": "run-1",
            "firstExecutionRunId": "run-1",
            "attempt": 1,
        },
    }
    scheduled = {
        "eventId": "2", "eventTime": t, "eventType": "EVENT_TYPE_WORKFLOW_TASK_SCHEDULED",
        "workflowTaskScheduledEventAttributes": {
            "taskQueue": {"name": TASK_QUEUE}, "startToCloseTimeout": "10s", "attempt": 1},
    }
    task_started = {
        "eventId": "3", "eventTime": t, "eventType": "EVENT_TYPE_WORKFLOW_TASK_STARTED",
        "workflowTaskStartedEventAttributes": {"scheduledEventId": "2", "identity": "test",
                                               "requestId": "r"},
    }
    body = {"events": [started, scheduled, task_started, *events]}
    return WorkflowHistory.from_json(REF.workflow_id, json.dumps(body))


def replay(history: WorkflowHistory) -> None:
    replayer = Replayer(workflows=[TriageWorkflow], data_converter=pydantic_data_converter)
    asyncio.run(replayer.replay_workflow(history))


def test_the_workflow_starts_inside_the_sandbox() -> None:
    replay(_history())


def test_its_first_step_is_the_capture() -> None:
    """A history recorded by a worker whose first step was the capture must
    replay against this code. Scheduling anything else first is the kind of
    change that breaks every run in flight, and this is what catches it."""
    t = "2026-11-29T12:00:01Z"
    completed = {
        "eventId": "4", "eventTime": t, "eventType": "EVENT_TYPE_WORKFLOW_TASK_COMPLETED",
        "workflowTaskCompletedEventAttributes": {"scheduledEventId": "2", "startedEventId": "3",
                                                 "identity": "test"},
    }
    capture = {
        "eventId": "5", "eventTime": t, "eventType": "EVENT_TYPE_ACTIVITY_TASK_SCHEDULED",
        "activityTaskScheduledEventAttributes": {
            "activityId": "1", "activityType": {"name": "capture"},
            "taskQueue": {"name": TASK_QUEUE}, "input": {"payloads": [_payload(REF)]},
            "scheduleToCloseTimeout": "0s", "scheduleToStartTimeout": "0s",
            "startToCloseTimeout": "600s", "heartbeatTimeout": "20s",
            "workflowTaskCompletedEventId": "4",
        },
    }
    replay(_history(completed, capture))


def test_a_different_first_step_is_caught_as_nondeterminism() -> None:
    from temporalio.workflow import NondeterminismError

    t = "2026-11-29T12:00:01Z"
    completed = {
        "eventId": "4", "eventTime": t, "eventType": "EVENT_TYPE_WORKFLOW_TASK_COMPLETED",
        "workflowTaskCompletedEventAttributes": {"scheduledEventId": "2", "startedEventId": "3",
                                                 "identity": "test"},
    }
    diagnose_first = {
        "eventId": "5", "eventTime": t, "eventType": "EVENT_TYPE_ACTIVITY_TASK_SCHEDULED",
        "activityTaskScheduledEventAttributes": {
            "activityId": "1", "activityType": {"name": "diagnose"},
            "taskQueue": {"name": TASK_QUEUE}, "input": {"payloads": [_payload(REF)]},
            "startToCloseTimeout": "600s", "workflowTaskCompletedEventId": "4",
        },
    }
    with pytest.raises(NondeterminismError):
        replay(_history(completed, diagnose_first))
