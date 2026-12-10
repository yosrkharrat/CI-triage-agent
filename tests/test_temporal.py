"""The triage workflow against a real Temporal dev server, with stub activities.

The activities are replaced by stubs registered under the real names, so what
is tested is the workflow: its routing, its human gate, its retry policies and
how it records a failure. Skipped when the Temporal CLI is not available (see
`chaos.harness.temporal_cli`), since the dev server is that binary.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path

import pytest

temporalio = pytest.importorskip("temporalio")

from temporalio import activity  # noqa: E402
from temporalio.client import Client, WorkflowUpdateFailedError  # noqa: E402
from temporalio.contrib.pydantic import pydantic_data_converter  # noqa: E402
from temporalio.exceptions import ApplicationError  # noqa: E402
from temporalio.testing import WorkflowEnvironment  # noqa: E402
from temporalio.worker import Replayer, Worker  # noqa: E402

from ci_triage.failures import Failure, FailureKind  # noqa: E402
from ci_triage.github import load_fixture  # noqa: E402
from ci_triage.models import Evidence, Route, Verdict, route  # noqa: E402
from ci_triage.store import Status  # noqa: E402
from ci_triage.temporal.contracts import (  # noqa: E402
    Capture,
    CitationCheck,
    Citations,
    DiagnoseRequest,
    Diagnosis,
    Posted,
    PostRequest,
    ReproduceRequest,
    Reproduction,
    ReviewDecision,
    RunRef,
    RunState,
    TriageOptions,
    VerifyRequest,
)
from ci_triage.temporal.workflow import TriageWorkflow  # noqa: E402

FIXTURE = Path(__file__).resolve().parent.parent / "fixtures" / "sweep__30005725094"
RUN, _, _ = load_fixture(FIXTURE)

EVIDENCE = Evidence(job_name="build", log_path="2_build (ubuntu-22.04).txt", line_start=1,
                    line_end=1, quote="x", why="y")


def verdict(confidence: float = 0.9, fix: str | None = None,
            category: str = "infra") -> Verdict:
    return Verdict(category=category, confidence=confidence, summary="s", reasoning="r",
                   evidence=[EVIDENCE], suggested_fix=fix)


class Stubs:
    """Activities with scripted answers, recording what they were asked."""

    def __init__(self, v: Verdict, *, cites_ok: bool = True, pulls: list[int] | None = None,
                 diagnose_errors: list[Failure] | None = None,
                 reproduce_error: Failure | None = None):
        self.v, self.cites_ok = v, cites_ok
        self.pulls = [7] if pulls is None else pulls
        self.diagnose_errors = list(diagnose_errors or [])
        self.diagnose_calls = 0
        self.reproduce_error = reproduce_error
        self.reproduce_calls = 0
        self.diagnose_sandbox: list[bool] = []
        self.posts: list[PostRequest] = []

    @activity.defn(name="capture")
    async def capture(self, ref: RunRef) -> Capture:
        return Capture(ref=ref, fixture=str(FIXTURE), run=RUN)

    @activity.defn(name="diagnose")
    async def diagnose(self, req: DiagnoseRequest) -> Diagnosis:
        self.diagnose_calls += 1
        self.diagnose_sandbox.append(req.sandbox)
        if self.diagnose_errors:
            f = self.diagnose_errors.pop(0)
            raise ApplicationError(str(f), f, type=f.kind.value, non_retryable=not f.retryable,
                                   next_retry_delay=f.retry_after)
        dest, reason = route(self.v)
        return Diagnosis(verdict=self.v, route=dest, route_reason=reason, trail=["read the logs"])

    @activity.defn(name="verify_citations")
    async def verify_citations(self, req: VerifyRequest) -> Citations:
        return Citations(checks=[CitationCheck(evidence=e, ok=self.cites_ok,
                                               reason="ok" if self.cites_ok else "not in log")
                                 for e in req.verdict.evidence])

    @activity.defn(name="reproduce")
    async def reproduce(self, req: ReproduceRequest) -> Reproduction:
        self.reproduce_calls += 1
        if f := self.reproduce_error:
            raise ApplicationError(str(f), f, type=f.kind.value, non_retryable=True)
        return Reproduction(ran=False)

    @activity.defn(name="find_pulls")
    async def find_pulls(self, capture: Capture) -> list[int]:
        return self.pulls

    @activity.defn(name="post_comment")
    async def post_comment(self, req: PostRequest) -> Posted:
        self.posts.append(req)
        return Posted(urls=[f"https://github.com/x/y/pull/{n}#c" for n in req.pulls])

    def all(self) -> list:
        return [self.capture, self.diagnose, self.verify_citations, self.reproduce,
                self.find_pulls, self.post_comment]


@pytest.fixture(scope="module")
def env() -> AsyncIterator[WorkflowEnvironment]:
    import os
    import shutil

    cli = os.environ.get("TEMPORAL_CLI") or shutil.which("temporal")
    if not cli:
        pytest.skip("no Temporal CLI: install it (https://docs.temporal.io/cli#install) "
                    "or set TEMPORAL_CLI")
    loop = asyncio.new_event_loop()
    e = loop.run_until_complete(WorkflowEnvironment.start_local(
        data_converter=pydantic_data_converter, dev_server_existing_path=str(cli),
        dev_server_extra_args=["--headless", "--log-level", "error"]))
    yield e, loop  # type: ignore[misc]
    loop.run_until_complete(e.shutdown())
    loop.close()


def run_in(env, coro_fn):  # type: ignore[no-untyped-def]
    e, loop = env
    return loop.run_until_complete(coro_fn(e.client))


def ref() -> RunRef:
    n = uuid.uuid4().int % 10**9
    return RunRef(repo="acme/widgets", run_id=n, run_attempt=1, html_url="https://x")


async def start(client: Client, stubs: Stubs, opts: TriageOptions, r: RunRef):  # type: ignore[no-untyped-def]
    queue = f"q-{uuid.uuid4()}"
    worker = Worker(client, task_queue=queue, workflows=[TriageWorkflow], activities=stubs.all())
    handle = await client.start_workflow(TriageWorkflow.run, args=[r, opts], id=r.workflow_id,
                                         task_queue=queue)
    return worker, handle


OPTS = TriageOptions(model="test", post_comments=True)


def test_a_confident_verified_verdict_is_posted(env) -> None:  # type: ignore[no-untyped-def]
    stubs = Stubs(verdict())

    async def go(client: Client) -> RunState:
        worker, handle = await start(client, stubs, OPTS, ref())
        async with worker:
            return await handle.result()

    state = run_in(env, go)
    assert state.status is Status.POSTED
    assert len(stubs.posts) == 1 and stubs.posts[0].pulls == [7]
    assert "<!-- ci-triage run:" in stubs.posts[0].body


def test_a_failed_citation_waits_for_review_and_cannot_be_approved(env) -> None:  # type: ignore[no-untyped-def]
    stubs = Stubs(verdict(), cites_ok=False)

    async def go(client: Client) -> tuple[str, RunState]:
        worker, handle = await start(client, stubs, OPTS, ref())
        async with worker:
            while (await handle.query(TriageWorkflow.state)).status is not Status.AWAITING_REVIEW:
                await asyncio.sleep(0.1)
            with pytest.raises(WorkflowUpdateFailedError) as refused:
                await handle.execute_update(TriageWorkflow.review,
                                            ReviewDecision(approve=True, reviewer="octocat"))
            done = await handle.execute_update(TriageWorkflow.review,
                                               ReviewDecision(approve=False, reviewer="octocat"))
            return str(refused.value.cause), done

    why, state = run_in(env, go)
    assert "rejected, not posted" in why
    assert state.status is Status.REJECTED and state.reviewed_by == "octocat"
    assert stubs.posts == []


def test_an_approval_posts_once_and_a_second_reviewer_is_refused(env) -> None:  # type: ignore[no-untyped-def]
    stubs = Stubs(verdict(confidence=0.4))

    async def go(client: Client) -> tuple[list, RunState]:
        worker, handle = await start(client, stubs, OPTS, ref())
        async with worker:
            while (await handle.query(TriageWorkflow.state)).status is not Status.AWAITING_REVIEW:
                await asyncio.sleep(0.1)
            outcomes = await asyncio.gather(*(
                handle.execute_update(TriageWorkflow.review,
                                      ReviewDecision(approve=True, reviewer=f"r{i}"))
                for i in range(8)), return_exceptions=True)
            return outcomes, await handle.result()

    outcomes, state = run_in(env, go)
    won = [o for o in outcomes if isinstance(o, RunState)]
    assert len(won) == 1 and all(isinstance(o, WorkflowUpdateFailedError)
                                 for o in outcomes if o not in won)
    assert state.status is Status.POSTED and len(stubs.posts) == 1
    assert f"after review by @{state.reviewed_by}" in stubs.posts[0].body


def test_a_request_too_large_is_not_retried(env) -> None:  # type: ignore[no-untyped-def]
    stubs = Stubs(verdict(), diagnose_errors=[Failure(kind=FailureKind.TOO_LARGE, message="413")])

    async def go(client: Client) -> RunState:
        worker, handle = await start(client, stubs, OPTS, ref())
        async with worker:
            return await handle.result()

    state = run_in(env, go)
    assert state.status is Status.FAILED
    assert state.failure is not None and state.failure.kind is FailureKind.TOO_LARGE
    assert stubs.diagnose_calls == 1


def test_a_sandbox_that_fails_does_not_lose_the_diagnosis(env) -> None:  # type: ignore[no-untyped-def]
    denied = Failure(kind=FailureKind.GITHUB_DENIED, message="403 from Cloud Run")
    stubs = Stubs(verdict(category="regression"), reproduce_error=denied)

    async def go(client: Client) -> RunState:
        worker, handle = await start(client, stubs, OPTS.model_copy(update={"sandbox": True}),
                                     ref())
        async with worker:
            return await handle.result()

    state = run_in(env, go)
    assert state.status is Status.POSTED and len(stubs.posts) == 1
    assert state.reproduction is None
    assert state.failure is not None and state.failure.kind is FailureKind.GITHUB_DENIED


def test_reproduces_after_the_verdict_without_giving_the_agent_the_sandbox(env) -> None:  # type: ignore[no-untyped-def]
    stubs = Stubs(verdict(category="regression"))

    async def go(client: Client) -> RunState:
        opts = OPTS.model_copy(update={"reproduce": True, "sandbox": False})
        worker, handle = await start(client, stubs, opts, ref())
        async with worker:
            return await handle.result()

    state = run_in(env, go)
    assert stubs.reproduce_calls == 1
    assert stubs.diagnose_sandbox == [False]
    assert state.reproduction is not None


def test_a_quota_is_waited_out_for_as_long_as_the_provider_said(env) -> None:  # type: ignore[no-untyped-def]
    quota = Failure(kind=FailureKind.QUOTA, message="429", retry_after=timedelta(seconds=1))
    down = Failure(kind=FailureKind.PROVIDER_DOWN, message="connection refused")
    stubs = Stubs(verdict(), diagnose_errors=[quota, down])

    async def go(client: Client) -> RunState:
        worker, handle = await start(client, stubs, OPTS, ref())
        async with worker:
            return await handle.result()

    state = run_in(env, go)
    assert state.status is Status.POSTED
    assert stubs.diagnose_calls == 3


def test_an_unreviewed_verdict_is_closed_when_the_review_times_out(env) -> None:  # type: ignore[no-untyped-def]
    stubs = Stubs(verdict(confidence=0.4))
    opts = OPTS.model_copy(update={"review_timeout": timedelta(seconds=1)})

    async def go(client: Client) -> RunState:
        worker, handle = await start(client, stubs, opts, ref())
        async with worker:
            return await handle.result()

    state = run_in(env, go)
    assert state.status is Status.REJECTED and "no reviewer" in (state.reason or "")


def test_history_replays_without_nondeterminism(env) -> None:  # type: ignore[no-untyped-def]
    """The guard on every change to `workflow.py`: a recorded history must
    replay against the current code. Reordering the steps fails this."""
    stubs = Stubs(verdict(confidence=0.4))

    async def go(client: Client) -> None:
        worker, handle = await start(client, stubs, OPTS, ref())
        async with worker:
            while (await handle.query(TriageWorkflow.state)).status is not Status.AWAITING_REVIEW:
                await asyncio.sleep(0.1)
            await handle.execute_update(TriageWorkflow.review,
                                        ReviewDecision(approve=True, reviewer="octocat"))
            await handle.result()
        history = await handle.fetch_history()
        await Replayer(workflows=[TriageWorkflow],
                       data_converter=pydantic_data_converter).replay_workflow(history)

    run_in(env, go)


def test_route_is_typed_end_to_end() -> None:
    d = Diagnosis(verdict=verdict(), route=Route.AUTO_POST, route_reason="r")
    assert Diagnosis.model_validate_json(d.model_dump_json()) == d


def test_an_approval_can_edit_the_words_but_not_the_evidence(env) -> None:  # type: ignore[no-untyped-def]
    from ci_triage.models import VerdictEdit

    stubs = Stubs(verdict(confidence=0.4, fix="restart the runner"))

    async def go(client: Client) -> tuple[str, RunState]:
        worker, handle = await start(client, stubs, OPTS, ref())
        async with worker:
            while (await handle.query(TriageWorkflow.state)).status is not Status.AWAITING_REVIEW:
                await asyncio.sleep(0.1)
            with pytest.raises(WorkflowUpdateFailedError) as refused:
                await handle.execute_update(TriageWorkflow.review, ReviewDecision(
                    approve=False, reviewer="octocat", edit=VerdictEdit(summary="no")))
            done = await handle.execute_update(TriageWorkflow.review, ReviewDecision(
                approve=True, reviewer="octocat",
                edit=VerdictEdit(suggested_fix="pin the runner image")))
            return str(refused.value.cause), done

    why, state = run_in(env, go)
    assert "an edit goes with an approval" in why
    assert state.status is Status.POSTED
    [post] = stubs.posts
    assert "pin the runner image" in post.body and "restart the runner" not in post.body
    assert "who edited its suggested fix" in post.body
    # The agent's verdict is kept; the edit beside it.
    assert state.verdict is not None and state.verdict.suggested_fix == "restart the runner"
    assert state.review_edit is not None and state.review_edit.suggested_fix == "pin the runner image"
