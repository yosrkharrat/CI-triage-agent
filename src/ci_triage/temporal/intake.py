"""The webhook service, with Temporal behind it instead of a SQLite queue.

The handler does what the old one did up to the queue (check the signature,
keep only failed `workflow_run.completed` events), then starts a workflow whose
id is the run attempt. Starting one that already exists is refused by the
server, so a redelivered webhook changes nothing: the idempotency that was an
`INSERT OR IGNORE` against a unique key is now the workflow id.

This process holds no work. It can be restarted, or run as several replicas,
without touching a triage in flight; the worker can be killed without losing
a delivery.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta

from fastapi import FastAPI, Header, HTTPException, Request
from pydantic import ValidationError
from temporalio.client import Client, WorkflowExecutionStatus, WorkflowUpdateFailedError
from temporalio.common import WorkflowIDReusePolicy
from temporalio.exceptions import WorkflowAlreadyStartedError
from temporalio.service import RPCError

from ci_triage.api import require_token
from ci_triage.delegate import FIX_BRANCH
from ci_triage.service import (
    TRIAGE_CONCLUSIONS,
    ReviewRequest,
    Settings,
    WorkflowRunEvent,
    is_fix_run,
    verify_signature,
)
from ci_triage.temporal.contracts import (
    TASK_QUEUE,
    ReviewDecision,
    RunRef,
    RunState,
    TriageOptions,
)


def options(settings: Settings) -> TriageOptions:
    from ci_triage.agent import MODEL

    return TriageOptions(
        model=settings.model or MODEL,
        post_comments=settings.post_comments,
        # The sandbox checks the verdict once it is given; the agent gets it as a
        # tool only when asked, since each of its tries costs model requests.
        reproduce=bool(settings.sandbox),
        sandbox=bool(settings.sandbox) and settings.sandbox_tool,
    )


def create_app(settings: Settings, client: Client | None = None) -> FastAPI:
    if settings.delegate != "off":
        raise RuntimeError(
            "delegation still runs on the SQLite engine only; unset CI_TRIAGE_DELEGATE "
            "or use `ci-triage serve --engine sqlite`")
    holder: dict[str, Client] = {}

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        from ci_triage.temporal.worker import connect

        holder["client"] = client or await connect()
        yield

    app = FastAPI(title="ci-triage (temporal)", lifespan=lifespan)

    def temporal() -> Client:
        return holder["client"]

    @app.get("/healthz")
    async def healthz() -> dict:
        return {"ok": True, "engine": "temporal", "post_comments": settings.post_comments}

    @app.post("/webhook")
    async def webhook(
        request: Request,
        x_github_event: str = Header(""),
        x_github_delivery: str = Header(""),
        x_hub_signature_256: str | None = Header(None),
    ) -> dict:
        body = await request.body()
        if not verify_signature(settings.webhook_secret, body, x_hub_signature_256):
            raise HTTPException(401, "bad signature")
        if x_github_event == "ping":
            return {"ok": True, "pong": True}
        if x_github_event != "workflow_run":
            return {"ok": True, "ignored": f"event {x_github_event!r}"}
        try:
            event = WorkflowRunEvent.model_validate(json.loads(body))
        except (ValueError, ValidationError) as exc:
            raise HTTPException(422, f"unexpected payload: {exc}") from None
        run = event.workflow_run
        if event.action != "completed":
            return {"ok": True, "ignored": f"action {event.action!r}"}
        if (run.head_branch and FIX_BRANCH.match(run.head_branch)) or is_fix_run(run):
            return {"ok": True, "ignored": "delegation runs are not handled by this engine"}
        if run.conclusion not in TRIAGE_CONCLUSIONS:
            return {"ok": True, "ignored": f"conclusion {run.conclusion!r}"}

        ref = RunRef(
            repo=run.repository.full_name,
            run_id=run.id,
            run_attempt=run.run_attempt,
            html_url=run.html_url,
            installation=event.installation.id if event.installation else None,
            delivery=x_github_delivery or None,
        )
        try:
            await temporal().start_workflow(
                "triage", args=[ref, options(settings)], id=ref.workflow_id,
                task_queue=TASK_QUEUE,
                # A finished run attempt is never triaged again by a redelivery.
                id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE,
            )
        except WorkflowAlreadyStartedError:
            return {"ok": True, "duplicate": True}
        return {"ok": True, "queued": ref.workflow_id}

    async def _state(workflow_id: str) -> RunState | None:
        handle = temporal().get_workflow_handle(workflow_id, result_type=RunState)
        try:
            desc = await handle.describe()
        except RPCError:
            return None
        if desc.status == WorkflowExecutionStatus.COMPLETED:
            return await handle.result()
        if desc.status == WorkflowExecutionStatus.RUNNING:
            try:
                return await handle.query("state", result_type=RunState,
                                          rpc_timeout=timedelta(seconds=3))
            except RPCError:
                return None
        return None

    def reads(authorization: str | None) -> None:
        """Reads need the review token once one is set. Deployed, this service
        is public (GitHub has to reach /webhook), and a verdict carries log
        quotes and repository names. Unset, for local use, they stay open."""
        if settings.review_token:
            require_token(settings, authorization)

    @app.get("/runs")
    async def runs(limit: int = 50, authorization: str | None = Header(None)) -> list[dict]:
        reads(authorization)
        out = []
        async for wf in temporal().list_workflows("WorkflowType = 'triage'",
                                                  limit=min(limit, 500)):
            state = await _state(wf.id)
            row: dict[str, object] = {"workflow_id": wf.id,
                                      "temporal_status": wf.status.name if wf.status else None}
            if state is not None:
                row |= state.model_dump(mode="json", include={"status", "reason", "step"})
                row |= {"repo": state.ref.repo, "run_id": state.ref.run_id,
                        "run_attempt": state.ref.run_attempt, "evidence_ok": state.evidence_ok}
            out.append(row)
        return out

    def _workflow_id(repo_owner: str, repo_name: str, run_id: int, attempt: int) -> str:
        return f"triage/{repo_owner}/{repo_name}/{run_id}/{attempt}"

    @app.get("/runs/{owner}/{name}/{run_id}/{attempt}")
    async def run_detail(owner: str, name: str, run_id: int, attempt: int,
                         authorization: str | None = Header(None)) -> dict:
        reads(authorization)
        state = await _state(_workflow_id(owner, name, run_id, attempt))
        if state is None:
            raise HTTPException(404, "no such run")
        return state.model_dump(mode="json")

    async def _review(owner: str, name: str, run_id: int, attempt: int, approve: bool,
                      review: ReviewRequest, authorization: str | None) -> dict:
        require_token(settings, authorization)
        handle = temporal().get_workflow_handle(_workflow_id(owner, name, run_id, attempt))
        decision = ReviewDecision(approve=approve, reviewer=review.reviewer, note=review.note)
        try:
            state = await handle.execute_update("review", decision, result_type=RunState)
        except WorkflowUpdateFailedError as exc:
            raise HTTPException(409, str(exc.cause or exc)) from None
        except RPCError as exc:
            raise HTTPException(404, f"no such run awaiting review: {exc}") from None
        return state.model_dump(mode="json")

    @app.post("/runs/{owner}/{name}/{run_id}/{attempt}/approve")
    async def approve(owner: str, name: str, run_id: int, attempt: int, review: ReviewRequest,
                      authorization: str | None = Header(None)) -> dict:
        return await _review(owner, name, run_id, attempt, True, review, authorization)

    @app.post("/runs/{owner}/{name}/{run_id}/{attempt}/reject")
    async def reject(owner: str, name: str, run_id: int, attempt: int, review: ReviewRequest,
                     authorization: str | None = Header(None)) -> dict:
        return await _review(owner, name, run_id, attempt, False, review, authorization)

    app.state.settings = settings
    return app
