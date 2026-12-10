"""Connecting to Temporal, and the worker process that runs the triage and
delegation workflows."""

from __future__ import annotations

import asyncio
import logging
import os
from concurrent.futures import ThreadPoolExecutor

from temporalio.client import Client
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.worker import Worker

from ci_triage.service import Settings
from ci_triage.temporal.contracts import TASK_QUEUE

log = logging.getLogger("ci_triage.temporal")


async def connect() -> Client:
    """A client for the server named by `TEMPORAL_ADDRESS`.

    `TEMPORAL_API_KEY` switches on TLS and API-key auth, which is what Temporal
    Cloud takes. Without it this is a plain connection to a self-hosted server
    on a private network, or to `temporal server start-dev`.
    """
    api_key = os.environ.get("TEMPORAL_API_KEY") or None
    interceptors = []
    try:
        from temporalio.contrib.opentelemetry import TracingInterceptor

        interceptors.append(TracingInterceptor())
    except ImportError:  # pragma: no cover - opentelemetry is a dependency of logfire
        pass
    return await Client.connect(
        os.environ.get("TEMPORAL_ADDRESS", "localhost:7233"),
        namespace=os.environ.get("TEMPORAL_NAMESPACE", "default"),
        api_key=api_key,
        tls=bool(api_key),
        data_converter=pydantic_data_converter,
        interceptors=interceptors,
    )


def build_worker(client: Client, settings: Settings) -> Worker:
    from ci_triage.temporal.activities import Activities
    from ci_triage.temporal.delegation import DelegationWorkflow
    from ci_triage.temporal.workflow import TriageWorkflow

    activities = Activities(settings)
    return Worker(
        client,
        task_queue=TASK_QUEUE,
        workflows=[TriageWorkflow, DelegationWorkflow],
        activities=activities.all(),
        # The model step blocks a thread for minutes; the cap is how many
        # triages one worker runs at once, and so how hard it leans on a quota
        # every worker shares.
        activity_executor=ThreadPoolExecutor(max_workers=8),
        max_concurrent_activities=int(os.environ.get("CI_TRIAGE_CONCURRENCY") or 4),
    )


async def run_worker(settings: Settings) -> None:
    if settings.trace:
        from ci_triage.agent import enable_tracing

        enable_tracing()
    client = await connect()
    worker = build_worker(client, settings)
    log.info("worker polling %r on %s", TASK_QUEUE, client.service_client.config.target_host)
    await worker.run()


def main(settings: Settings) -> None:
    asyncio.run(run_worker(settings))
