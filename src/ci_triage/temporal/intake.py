"""The webhook service, with Temporal behind it instead of a SQLite queue.

The handler does what the old one did up to the queue (check the signature,
keep only failed `workflow_run.completed` events), then starts a workflow whose
id is the run attempt. Starting one that already exists is refused by the
server, so a redelivered webhook changes nothing: the idempotency that was an
`INSERT OR IGNORE` against a unique key is now the workflow id.

This process holds no work. It can be restarted, or run as several replicas,
without touching a triage in flight; the worker can be killed without losing
a delivery.

Delegation adds routing, not state. A completed run on a fix branch, or of the
fix workflow, is signalled to the delegation it belongs to, found by the fix
branch its workflow carries in its memo; a pull request that is pushed to,
closed or reopened is signalled to the delegation on that PR, whose id is the
PR's. A delegation that no longer runs is not found, and the event is ignored.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path

from fastapi import FastAPI, Header, HTTPException, Request
from pydantic import BaseModel, Field, ValidationError
from temporalio.client import Client, WorkflowExecutionStatus, WorkflowUpdateFailedError
from temporalio.common import WorkflowIDReusePolicy
from temporalio.exceptions import WorkflowAlreadyStartedError
from temporalio.service import RPCError

from ci_triage.api import RunLookup, dashboard_router, require_token
from ci_triage.delegate import FIX_BRANCH
from ci_triage.github import GitHubClient, GitHubError
from ci_triage.repos import HookWriter, RepoStore, connect, run_summary, to_catch_up
from ci_triage.service import (
    TRIAGE_CONCLUSIONS,
    ReviewRequest,
    Settings,
    WorkflowRunEvent,
    is_fix_run,
    no_edit,
    verify_signature,
)
from ci_triage.temporal.contracts import (
    TASK_QUEUE,
    DelegationState,
    FixRun,
    ReviewDecision,
    RunRef,
    RunState,
    TriageOptions,
    delegation_workflow_id,
)

#: The fix workflow's run name: `ci-triage fix <branch> attempt <n>`
#: (examples/ci-triage-fix.yml).
FIX_RUN_NAME = re.compile(r"(ci-triage/fix-\d+)(?: attempt (\d+))?")

#: Pull request actions that can close a delegation or supersede its fix.
PULL_ACTIONS = frozenset({"closed", "reopened", "synchronize"})


class _Repo(BaseModel):
    full_name: str


class _Pull(BaseModel):
    number: int


class PullRequestEvent(BaseModel):
    action: str
    pull_request: _Pull
    repository: _Repo


def options(settings: Settings) -> TriageOptions:
    from ci_triage.agent import MODEL

    return TriageOptions(
        model=settings.model or MODEL,
        post_comments=settings.post_comments,
        # The sandbox checks the verdict once it is given; the agent gets it as a
        # tool only when asked, since each of its tries costs model requests.
        reproduce=bool(settings.sandbox),
        sandbox=bool(settings.sandbox) and settings.sandbox_tool,
        delegate=settings.delegate,
        delegate_attempts=settings.delegate_attempts,
        delegate_deadline=settings.delegate_deadline,
        proposal_deadline=settings.proposal_deadline,
    )


# -- runs: the dashboard's review queue ----------------------------------------
#
# The dashboard knows a run by its GitHub run id, as the SQLite engine numbers
# nothing else. Here a run is one triage workflow per attempt, so an id
# resolves to the newest attempt's workflow, and its state is served in the
# SQLite engine's row shape, with Temporal's own view beside it.

TRIAGES = "WorkflowType = 'triage'"


def _run_id_of(workflow_id: str) -> int | None:
    """The GitHub run id in `triage/<owner>/<repo>/<run>/<attempt>`."""
    parts = workflow_id.split("/")
    return int(parts[3]) if len(parts) == 5 and parts[3].isdigit() else None


async def run_state(client: Client, workflow_id: str) -> RunState | None:
    handle = client.get_workflow_handle(workflow_id, result_type=RunState)
    try:
        desc = await handle.describe()
        if desc.status == WorkflowExecutionStatus.COMPLETED:
            return await handle.result()
        if desc.status == WorkflowExecutionStatus.RUNNING:
            return await handle.query("state", result_type=RunState,
                                      rpc_timeout=timedelta(seconds=3))
    except RPCError:
        return None
    return None


def run_record(state: RunState, *, workflow_id: str, started: datetime | None,
               temporal_status: str | None) -> dict:
    """A run as the dashboard's `RunRecord` reads it."""
    def iso(t: datetime | None) -> str | None:
        return t.isoformat() if t is not None else None

    return {
        "id": state.ref.run_id, "repo": state.ref.repo, "run_id": state.ref.run_id,
        "run_attempt": state.ref.run_attempt, "html_url": state.ref.html_url,
        "status": state.status.value, "attempts": 1,
        "received_at": iso(started or state.updated_at), "updated_at": iso(state.updated_at),
        "fixture": state.fixture,
        "verdict": state.verdict.model_dump(mode="json") if state.verdict else None,
        "route": state.route.value if state.route else None, "reason": state.reason,
        "evidence_ok": state.evidence_ok, "comment": state.comment,
        "comment_url": state.comment_url,
        "error": str(state.failure) if state.failure else None,
        "reviewed_by": state.reviewed_by, "reviewed_at": None,
        "review_note": state.review_note, "kind": "triage",
        "review_edit": state.review_edit.model_dump(exclude_none=True) if state.review_edit else None,
        # A delegation is addressed by the failed run it fixes: this one.
        "delegation": state.ref.run_id if state.delegation else None,
        "trail": state.trail,
        "workflow_id": workflow_id, "temporal_status": temporal_status, "step": state.step,
        "delegation_reason": state.delegation_reason,
        # What the run was about, from its capture; None until it is captured.
        "run": run_summary(state.fixture),
    }


async def find_run(client: Client, run_id: int) -> str | None:
    """The workflow id of the newest attempt at this GitHub run."""
    best: tuple[int, str] | None = None
    async for wf in client.list_workflows(TRIAGES, limit=500):
        if _run_id_of(wf.id) == run_id:
            attempt = int(wf.id.rsplit("/", 1)[1])
            if best is None or attempt > best[0]:
                best = attempt, wf.id
    return best[1] if best else None


async def list_runs(client: Client, limit: int) -> list[dict]:
    """The newest attempt of each run, newest first."""
    out: list[dict] = []
    seen: set[int] = set()
    async for wf in client.list_workflows(TRIAGES, limit=min(limit, 500)):
        run_id = _run_id_of(wf.id)
        if run_id is None or run_id in seen:
            continue
        state = await run_state(client, wf.id)
        if state is None:
            continue
        seen.add(run_id)
        out.append(run_record(state, workflow_id=wf.id, started=wf.start_time,
                              temporal_status=wf.status.name if wf.status else None))
    return out


async def run_page(client: Client, run_id: int) -> dict | None:
    """One run, with the delegation its diagnosis started, as `/runs/{id}` serves it."""
    wf_id = await find_run(client, run_id)
    state = await run_state(client, wf_id) if wf_id else None
    if wf_id is None or state is None:
        return None
    desc = await client.get_workflow_handle(wf_id).describe()
    row = run_record(state, workflow_id=wf_id, started=desc.start_time,
                     temporal_status=desc.status.name if desc.status else None)
    delegations = []
    # Looked up whatever the newest attempt did: a delegation is addressed by
    # the run, and a re-run that started none must not hide the one before it.
    found = await find_delegation(client, run_id)
    if found and (d := await delegation_state(client, *found)) is not None:
        delegations.append(d.model_dump(mode="json"))
    row["delegations"] = delegations
    return row


async def review_run(client: Client, run_id: int, decision: ReviewDecision) -> RunState:
    """Approve or reject the newest attempt. Raises `LookupError` when there is none."""
    wf_id = await find_run(client, run_id)
    if wf_id is None:
        raise LookupError(f"no run {run_id}")
    return await client.get_workflow_handle(wf_id).execute_update(
        "review", decision, result_type=RunState)


def run_verdict_source(client: Client) -> RunLookup:
    """The dashboard router's lookup: a run's capture and verdict."""
    async def lookup(run_id: int) -> tuple[Path, dict] | None:
        wf_id = await find_run(client, run_id)
        state = await run_state(client, wf_id) if wf_id else None
        if state is None or state.verdict is None or state.fixture is None:
            return None
        return Path(state.fixture), state.verdict.model_dump(mode="json")

    return lookup


# -- delegations: found by run, not by id ------------------------------------
#
# Every delegation on a pull request shares the PR's workflow id; each is its
# own run of it. A handle without a run id names the newest, so these carry the
# run id of what they list, or a closed delegation would be read, and approved,
# as the one that replaced it.

DELEGATIONS = "WorkflowType = 'delegation'"


async def delegation_state(client: Client, workflow_id: str,
                           run_id: str | None = None) -> DelegationState | None:
    handle = client.get_workflow_handle(workflow_id, run_id=run_id,
                                        result_type=DelegationState)
    try:
        desc = await handle.describe()
        if desc.status == WorkflowExecutionStatus.COMPLETED:
            return await handle.result()
        if desc.status == WorkflowExecutionStatus.RUNNING:
            return await handle.query("state", result_type=DelegationState,
                                      rpc_timeout=timedelta(seconds=3))
    except RPCError:
        return None
    return None


async def find_delegation(client: Client, origin_run: int) -> tuple[str, str] | None:
    """`(workflow id, run id)` of the delegation that fixes this failed run: the
    id the dashboard knows a delegation by."""
    async for wf in client.list_workflows(DELEGATIONS, limit=500):
        if (await wf.memo()).get("origin_run") == origin_run:
            return wf.id, wf.run_id
    return None


async def list_delegations(client: Client, limit: int) -> list[DelegationState]:
    out = []
    async for wf in client.list_workflows(DELEGATIONS, limit=min(limit, 500)):
        state = await delegation_state(client, wf.id, wf.run_id)
        if state is not None:
            out.append(state)
    return out


class ConnectRequest(BaseModel):
    repo: str


class CatchUpRequest(BaseModel):
    hours: int = Field(24, ge=1, le=24 * 7)
    #: Each triage spends model quota (about 19k tokens), so a few at a time.
    limit: int = Field(5, ge=1, le=20)


def create_app(settings: Settings, client: Client | None = None,
               github: Callable[[], HookWriter] | None = None) -> FastAPI:
    holder: dict[str, Client] = {}
    store = RepoStore(settings.capture_root.parent / "repos.json")

    def gh() -> HookWriter:
        if github is not None:
            return github()
        if not settings.github_token:
            raise HTTPException(503, "connecting a repo needs GITHUB_TOKEN (repo scope)")
        return GitHubClient(settings.github_token)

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
        if x_github_event == "pull_request":
            return await _pull_request(body)
        if x_github_event != "workflow_run":
            return {"ok": True, "ignored": f"event {x_github_event!r}"}
        try:
            event = WorkflowRunEvent.model_validate(json.loads(body))
        except (ValueError, ValidationError) as exc:
            raise HTTPException(422, f"unexpected payload: {exc}") from None
        run = event.workflow_run
        if event.action != "completed":
            return {"ok": True, "ignored": f"action {event.action!r}"}
        # A run on a fix branch is judged against its delegation, whatever its
        # conclusion, and never triaged as a run of its own.
        if run.head_branch and FIX_BRANCH.match(run.head_branch):
            found = await _delegation_for(run.repository.full_name, run.head_branch)
            if found is None:
                return {"ok": True, "ignored": "fix branch with no open delegation"}
            wf_id, memo = found
            if memo.get("workflow_id") not in (None, run.workflow_id):
                return {"ok": True, "ignored": "not the workflow the delegation follows"}
            await _signal_run(wf_id, FixRun(run_id=run.id, run_attempt=run.run_attempt,
                                            html_url=run.html_url))
            return {"ok": True, "follow_up": wf_id}
        if is_fix_run(run):
            m = FIX_RUN_NAME.search(run.display_title or run.name or "")
            found = await _delegation_for(run.repository.full_name, m.group(1)) if m else None
            if found is None:
                return {"ok": True, "ignored": "the fix workflow itself"}
            await _signal_run(found[0], FixRun(
                run_id=run.id, run_attempt=run.run_attempt, html_url=run.html_url,
                fix_workflow=True, attempt=int(m.group(2)) if m and m.group(2) else None))
            return {"ok": True, "fix_workflow": found[0]}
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

    async def _pull_request(body: bytes) -> dict:
        try:
            event = PullRequestEvent.model_validate(json.loads(body))
        except (ValueError, ValidationError) as exc:
            raise HTTPException(422, f"unexpected payload: {exc}") from None
        if event.action not in PULL_ACTIONS:
            return {"ok": True, "ignored": f"action {event.action!r}"}
        wf_id = delegation_workflow_id(event.repository.full_name, event.pull_request.number)
        try:
            await temporal().get_workflow_handle(wf_id).signal("pull_changed")
        except RPCError:
            return {"ok": True, "ignored": "no delegation on this pull request"}
        return {"ok": True, "signalled": wf_id}

    async def _delegation_for(repo: str, branch: str) -> tuple[str, dict] | None:
        """The running delegation whose fix branch this is, with its memo.

        Found by listing, not by id: the id is the PR's, which a run on the fix
        branch does not carry. At most one delegation runs per pull request, so
        the list is short.
        """
        query = "WorkflowType = 'delegation' AND ExecutionStatus = 'Running'"
        async for wf in temporal().list_workflows(query, limit=500):
            memo = await wf.memo()
            if memo.get("repo") == repo and memo.get("fix_branch") == branch:
                return wf.id, dict(memo)
        return None

    async def _signal_run(wf_id: str, run: FixRun) -> None:
        try:
            await temporal().get_workflow_handle(wf_id).signal("fix_run", run)
        except RPCError as exc:  # it finished between the listing and the signal
            raise HTTPException(409, f"{wf_id} is no longer running: {exc}") from None

    def reads(authorization: str | None) -> None:
        """Reads need the review token once one is set. Deployed, this service
        is public (GitHub has to reach /webhook), and a verdict carries log
        quotes and repository names. Unset, for local use, they stay open."""
        if settings.review_token:
            require_token(settings, authorization)

    @app.get("/runs")
    async def runs(limit: int = 50, authorization: str | None = Header(None)) -> list[dict]:
        """The review queue, in the dashboard's shape: one row per run, its
        newest attempt."""
        reads(authorization)
        return await list_runs(temporal(), limit)

    @app.get("/runs/{run_id}")
    async def run_by_id(run_id: int, authorization: str | None = Header(None)) -> dict:
        reads(authorization)
        row = await run_page(temporal(), run_id)
        if row is None:
            raise HTTPException(404, "no such run")
        return row

    async def _review_by_id(run_id: int, approve: bool, review: ReviewRequest,
                            authorization: str | None) -> dict:
        require_token(settings, authorization)
        if not approve:
            no_edit(review)
        decision = ReviewDecision(approve=approve, reviewer=review.reviewer, note=review.note,
                                  edit=review.edit)
        try:
            await review_run(temporal(), run_id, decision)
        except LookupError:
            raise HTTPException(404, "no such run") from None
        except WorkflowUpdateFailedError as exc:
            raise HTTPException(409, str(exc.cause or exc)) from None
        except RPCError as exc:
            raise HTTPException(404, f"no such run awaiting review: {exc}") from None
        row = await run_page(temporal(), run_id)
        assert row is not None
        return row

    @app.post("/runs/{run_id}/approve")
    async def approve_by_id(run_id: int, review: ReviewRequest,
                            authorization: str | None = Header(None)) -> dict:
        return await _review_by_id(run_id, True, review, authorization)

    @app.post("/runs/{run_id}/reject")
    async def reject_by_id(run_id: int, review: ReviewRequest,
                           authorization: str | None = Header(None)) -> dict:
        return await _review_by_id(run_id, False, review, authorization)

    def _workflow_id(repo_owner: str, repo_name: str, run_id: int, attempt: int) -> str:
        return f"triage/{repo_owner}/{repo_name}/{run_id}/{attempt}"

    @app.get("/runs/{owner}/{name}/{run_id}/{attempt}")
    async def run_detail(owner: str, name: str, run_id: int, attempt: int,
                         authorization: str | None = Header(None)) -> dict:
        reads(authorization)
        state = await run_state(temporal(), _workflow_id(owner, name, run_id, attempt))
        if state is None:
            raise HTTPException(404, "no such run")
        return state.model_dump(mode="json")

    async def _review(owner: str, name: str, run_id: int, attempt: int, approve: bool,
                      review: ReviewRequest, authorization: str | None) -> dict:
        require_token(settings, authorization)
        if not approve:
            no_edit(review)
        handle = temporal().get_workflow_handle(_workflow_id(owner, name, run_id, attempt))
        decision = ReviewDecision(approve=approve, reviewer=review.reviewer, note=review.note,
                                  edit=review.edit)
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

    # -- delegations: the SQLite engine's routes, and its row's shape ---------

    @app.get("/delegations")
    async def delegations(limit: int = 50, authorization: str | None = Header(None)) -> list[dict]:
        reads(authorization)
        return [d.model_dump(mode="json") for d in await list_delegations(temporal(), limit)]

    @app.get("/delegations/{origin_run}")
    async def delegation_detail(origin_run: int,
                                authorization: str | None = Header(None)) -> dict:
        reads(authorization)
        found = await find_delegation(temporal(), origin_run)
        state = await delegation_state(temporal(), *found) if found else None
        if state is None:
            raise HTTPException(404, "no such delegation")
        return state.model_dump(mode="json")

    async def _review_delegation(origin_run: int, approve: bool, review: ReviewRequest,
                                 authorization: str | None) -> dict:
        require_token(settings, authorization)
        no_edit(review)
        found = await find_delegation(temporal(), origin_run)
        if found is None:
            raise HTTPException(404, "no such delegation")
        decision = ReviewDecision(approve=approve, reviewer=review.reviewer, note=review.note)
        try:
            # Pinned to the run: a closed delegation refuses, rather than
            # passing the approval on to a newer one on the same PR.
            state = await temporal().get_workflow_handle(found[0], run_id=found[1]).execute_update(
                "review", decision, result_type=DelegationState)
        except WorkflowUpdateFailedError as exc:
            raise HTTPException(409, str(exc.cause or exc)) from None
        except RPCError as exc:
            raise HTTPException(404, f"no such delegation awaiting review: {exc}") from None
        return state.model_dump(mode="json")

    @app.post("/delegations/{origin_run}/approve")
    async def approve_delegation(origin_run: int, review: ReviewRequest,
                                 authorization: str | None = Header(None)) -> dict:
        return await _review_delegation(origin_run, True, review, authorization)

    @app.post("/delegations/{origin_run}/reject")
    async def reject_delegation(origin_run: int, review: ReviewRequest,
                                authorization: str | None = Header(None)) -> dict:
        return await _review_delegation(origin_run, False, review, authorization)

    # -- connected repositories ----------------------------------------------

    @app.get("/repos")
    async def repos(authorization: str | None = Header(None)) -> list[dict]:
        reads(authorization)
        return store.list()

    @app.post("/repos")
    async def connect_repo(body: ConnectRequest,
                           authorization: str | None = Header(None)) -> dict:
        """Create the repo's webhook (or find it) and remember the repo."""
        require_token(settings, authorization)
        if not settings.hook_url:
            raise HTTPException(503, "set CI_TRIAGE_SMEE_URL (or CI_TRIAGE_HOOK_URL): "
                                     "the URL GitHub should post failed runs to")
        try:
            return await asyncio.to_thread(connect, gh(), store, body.repo,
                                           hook_url=settings.hook_url,
                                           secret=settings.webhook_secret)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        except GitHubError as exc:
            raise HTTPException(502, f"GitHub refused: {exc}") from None

    @app.post("/repos/{owner}/{name}/catch-up")
    async def catch_up_repo(owner: str, name: str, body: CatchUpRequest,
                            authorization: str | None = Header(None)) -> dict:
        """Triage the repo's recent failed runs, which no webhook reported."""
        require_token(settings, authorization)
        try:
            runs = await asyncio.to_thread(to_catch_up, gh(), f"{owner}/{name}",
                                           hours=body.hours, limit=body.limit)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        except GitHubError as exc:
            raise HTTPException(502, f"GitHub refused: {exc}") from None
        queued: list[str] = []
        duplicate: list[str] = []
        for run in runs:
            ref = RunRef(repo=f"{owner}/{name}", run_id=run.id, run_attempt=run.run_attempt,
                         html_url=run.html_url)
            try:
                await temporal().start_workflow(
                    "triage", args=[ref, options(settings)], id=ref.workflow_id,
                    task_queue=TASK_QUEUE,
                    # Asked for by a person: a run that was cancelled or failed
                    # (stuck on a used-up quota, say) may start again; one that
                    # finished stays refused. Webhooks keep REJECT_DUPLICATE.
                    id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE_FAILED_ONLY,
                )
                queued.append(ref.workflow_id)
            except WorkflowAlreadyStartedError:
                duplicate.append(ref.workflow_id)
        return {"queued": queued, "duplicate": duplicate}

    # The fixture browser, live triage, and a run's citations checked again.
    # The router resolves the client per request: it exists only once the
    # app has started.
    async def verdict_of(run_id: int) -> tuple[Path, dict] | None:
        return await run_verdict_source(temporal())(run_id)

    app.include_router(dashboard_router(settings, runs=verdict_of))

    app.state.settings = settings
    return app
