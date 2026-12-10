"""The delegation workflow against a real Temporal dev server, with stub activities.

The triage workflow starts it, as in production; GitHub, Claude and the model
are stubs registered under the activities' real names. So what is tested is
the two workflows: who starts what, the one-approval rule, the attempts and
their history, the deadlines, and the one-per-PR guarantee. Skipped when the
Temporal CLI is not available.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Callable
from datetime import timedelta
from pathlib import Path

import pytest

temporalio = pytest.importorskip("temporalio")

from temporalio import activity  # noqa: E402
from temporalio.client import Client, WorkflowHandle  # noqa: E402
from temporalio.contrib.pydantic import pydantic_data_converter  # noqa: E402
from temporalio.exceptions import ApplicationError  # noqa: E402
from temporalio.testing import WorkflowEnvironment  # noqa: E402
from temporalio.worker import Worker  # noqa: E402

from ci_triage.github import load_fixture  # noqa: E402
from ci_triage.models import Evidence, FixPlan, Verdict, route  # noqa: E402
from ci_triage.service import AUTO_REVIEWER  # noqa: E402
from ci_triage.store import DelegationStatus, Status  # noqa: E402
from ci_triage.temporal.contracts import (  # noqa: E402
    Capture,
    CitationCheck,
    Citations,
    DelegationRequest,
    DelegationState,
    DiagnoseRequest,
    Diagnosis,
    DispatchRequest,
    FixPrRequest,
    FixRun,
    FixWorkflowDone,
    FixWorkflowRequest,
    Judgement,
    JudgeRequest,
    NoteRequest,
    PlanOutcome,
    Posted,
    PostRequest,
    PullRef,
    PullState,
    PullStateRequest,
    ReproduceRequest,
    Reproduction,
    ReviewDecision,
    RunRef,
    RunState,
    Target,
    TargetRequest,
    TriageOptions,
    VerifyRequest,
    delegation_workflow_id,
)
from ci_triage.temporal.delegation import DelegationWorkflow  # noqa: E402
from ci_triage.temporal.workflow import TriageWorkflow  # noqa: E402

FIXTURE = Path(__file__).resolve().parent.parent / "fixtures" / "sweep__30005725094"
RUN, _, _ = load_fixture(FIXTURE)
HEAD = RUN.head_sha
EVIDENCE = Evidence(job_name="build", log_path="2_build (ubuntu-22.04).txt", line_start=1,
                    line_end=1, quote="x", why="y")
#: A regression with a fix to propose: its comment waits for review, as is
#: usual for a delegated run.
VERDICT = Verdict(category="regression", confidence=0.9, summary="s", reasoning="r",
                  evidence=[EVIDENCE], suggested_fix="change the thing")


def judgement(kind: str, reason: str = "", *, sha: str = "f1x", conclusion: str = "success",
              ci_passed: bool = False) -> Judgement:
    run = RUN.model_copy(update={"head_sha": sha, "conclusion": conclusion})
    return Judgement(kind=kind, reason=reason or kind, ci_passed=ci_passed, run=run)


class Stubs:
    """Every activity both workflows call, with scripted answers."""

    def __init__(self, *, plan: FixPlan | None = None, eligible: bool = True,
                 judgements: list[Judgement | Exception] | None = None, pushed: bool = True,
                 pull_state: str = "open", dispatch_error: Exception | None = None) -> None:
        self.plan, self.eligible, self.pushed = plan, eligible, pushed
        self.judgements = list(judgements or [])
        self.dispatch_error = dispatch_error
        self.pull_state_ = pull_state
        self.posts: list[PostRequest] = []
        self.dispatches: list[DispatchRequest] = []
        self.notes: list[NoteRequest] = []
        self.fix_prs: list[FixPrRequest] = []
        self.judged: list[JudgeRequest] = []

    # -- the triage's own steps --------------------------------------------

    @activity.defn(name="capture")
    async def capture(self, ref: RunRef) -> Capture:
        # The run as captured carries the id it was asked for, so two triages
        # start two delegations with distinct origins.
        return Capture(ref=ref, fixture=str(FIXTURE), run=RUN.model_copy(update={"id": ref.run_id}))

    @activity.defn(name="diagnose")
    async def diagnose(self, req: DiagnoseRequest) -> Diagnosis:
        dest, reason = route(VERDICT)
        return Diagnosis(verdict=VERDICT, route=dest, route_reason=reason, trail=["read"])

    @activity.defn(name="verify_citations")
    async def verify_citations(self, req: VerifyRequest) -> Citations:
        return Citations(checks=[CitationCheck(evidence=e, ok=True, reason="ok")
                                 for e in req.verdict.evidence])

    @activity.defn(name="reproduce")
    async def reproduce(self, req: ReproduceRequest) -> Reproduction:
        return Reproduction(ran=False)

    @activity.defn(name="find_pulls")
    async def find_pulls(self, capture: Capture) -> list[int]:
        return [7]

    @activity.defn(name="post_comment")
    async def post_comment(self, req: PostRequest) -> Posted:
        self.posts.append(req)
        return Posted(urls=["https://github.com/x/y/pull/7#c"])

    # -- delegation --------------------------------------------------------

    @activity.defn(name="delegation_target")
    async def delegation_target(self, req: TargetRequest) -> Target:
        if not self.eligible:
            return Target(ok=False, reason="pull request #7 comes from a fork")
        return Target(ok=True, reason="eligible", failed_jobs=["build"], command="make test",
                      setup="pip install -e .",
                      pull=PullRef(number=7, head_ref="feature", head_sha=HEAD, base_ref="main"))

    @activity.defn(name="plan_fix")
    async def plan_fix(self, req: DelegationRequest) -> PlanOutcome:
        return PlanOutcome(plan=self.plan)

    @activity.defn(name="pull_state")
    async def pull_state(self, req: PullStateRequest) -> PullState:
        return PullState(state=self.pull_state_, head_sha=HEAD, fix_head="f1x")

    @activity.defn(name="dispatch_fix")
    async def dispatch_fix(self, req: DispatchRequest) -> None:
        if self.dispatch_error is not None:
            raise self.dispatch_error
        self.dispatches.append(req)

    @activity.defn(name="post_note")
    async def post_note(self, req: NoteRequest) -> str:
        self.notes.append(req)
        return "https://github.com/x/y/pull/7#note"

    @activity.defn(name="open_fix_pr")
    async def open_fix_pr(self, req: FixPrRequest) -> int:
        self.fix_prs.append(req)
        return 99

    @activity.defn(name="fix_workflow_outcome")
    async def fix_workflow_outcome(self, req: FixWorkflowRequest) -> FixWorkflowDone:
        if self.pushed:
            return FixWorkflowDone(pushed=True, head="f1x")
        return FixWorkflowDone(pushed=False, entry={
            "attempt": req.attempt, "outcome": "Claude finished without pushing a fix",
            "run_id": req.run_id, "html_url": "https://x"})

    @activity.defn(name="judge_fix_run")
    async def judge_fix_run(self, req: JudgeRequest) -> Judgement:
        self.judged.append(req)
        out = self.judgements.pop(0)
        if isinstance(out, Exception):
            raise out
        return out

    def all(self) -> list:
        return [self.capture, self.diagnose, self.verify_citations, self.reproduce,
                self.find_pulls, self.post_comment, self.delegation_target, self.plan_fix,
                self.pull_state, self.dispatch_fix, self.post_note, self.open_fix_pr,
                self.fix_workflow_outcome, self.judge_fix_run]

    def headlines(self) -> list[str]:
        return [n.body.splitlines()[1] for n in self.notes]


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
    """Run one test's scenario, failing rather than hanging when a workflow
    waits for something the test never sends."""
    e, loop = env
    return loop.run_until_complete(asyncio.wait_for(coro_fn(e.client), timeout=30))


def opts(mode: str, **kw) -> TriageOptions:  # type: ignore[no-untyped-def]
    return TriageOptions(model="test", post_comments=True, delegate=mode, **kw)


class Rig:
    """One test's worker, triage run and the delegation it starts."""

    def __init__(self, client: Client, stubs: Stubs) -> None:
        self.client, self.stubs = client, stubs
        self.queue = f"q-{uuid.uuid4()}"
        # A repository of its own, so its delegation's id (one per PR) is too.
        self.repo = f"acme/w{uuid.uuid4().hex[:10]}"
        self.worker = Worker(client, task_queue=self.queue,
                             workflows=[TriageWorkflow, DelegationWorkflow],
                             activities=stubs.all())

    def ref(self, run_id: int | None = None) -> RunRef:
        return RunRef(repo=self.repo, run_id=run_id or uuid.uuid4().int % 10**9, run_attempt=1,
                      html_url="https://x")

    async def triage(self, o: TriageOptions, run_id: int | None = None) -> WorkflowHandle:
        r = self.ref(run_id)
        return await self.client.start_workflow(TriageWorkflow.run, args=[r, o],
                                                id=r.workflow_id, task_queue=self.queue)

    @property
    def delegation(self) -> WorkflowHandle:
        return self.client.get_workflow_handle(delegation_workflow_id(self.repo, 7),
                                               result_type=DelegationState)

    async def until(self, ready: Callable[[DelegationState], bool]) -> DelegationState:
        """Wait for the delegation to exist and reach a state."""
        for _ in range(200):
            try:
                s = await self.delegation.query(DelegationWorkflow.state)
                if ready(s):
                    return s
            except Exception:  # not started yet
                pass
            await asyncio.sleep(0.05)
        raise AssertionError("the delegation never got there")

    async def triage_until(self, h: WorkflowHandle, status: Status) -> RunState:
        for _ in range(200):
            s = await h.query(TriageWorkflow.state)
            if s.status is status:
                return s
            await asyncio.sleep(0.05)
        raise AssertionError(f"the triage never reached {status}")


def dispatched(attempt: int) -> Callable[[DelegationState], bool]:
    return lambda s: s.status is DelegationStatus.DISPATCHED and s.attempt == attempt


def test_auto_hands_over_posts_the_diagnosis_and_reports_a_fix(env) -> None:  # type: ignore[no-untyped-def]
    stubs = Stubs(judgements=[judgement("fixed", "build passes now", ci_passed=True)])

    async def go(client: Client) -> tuple[RunState, DelegationState]:
        rig = Rig(client, stubs)
        async with rig.worker:
            triage = await rig.triage(opts("auto"))
            triaged = await triage.result()
            await rig.until(dispatched(1))
            await rig.delegation.signal(DelegationWorkflow.fix_run, FixRun(
                run_id=1, fix_workflow=True, attempt=1))
            await rig.until(lambda s: s.fix_pr == 99)
            await rig.delegation.signal(DelegationWorkflow.fix_run, FixRun(run_id=2))
            return triaged, await rig.delegation.result()

    triaged, d = run_in(env, go)
    # Nobody reviews an automatic delegation, so the diagnosis is posted for it.
    assert triaged.status is Status.POSTED and triaged.reviewed_by == AUTO_REVIEWER
    assert triaged.delegation is not None and triaged.delegation.endswith("/7")
    assert d.status is DelegationStatus.FIXED and d.closed_reason == "build passes now"
    assert d.reviewed_by == AUTO_REVIEWER and d.fix_pr == 99
    # The patch trial replays what the failing job installed first.
    assert stubs.judged[0].setup == "pip install -e ."
    [sent] = stubs.dispatches
    assert sent.payload["attempt"] == 1 and sent.payload["fix_branch"] == d.fix_branch
    assert "make test" in sent.payload["brief"]
    assert stubs.headlines() == ["### ci-triage fix: handed to Claude, attempt 1 of 2",
                                 "### ci-triage fix: fix ready"]
    # The triage finished long before the fix: the child outlived its parent.
    assert d.updated_at > triaged.updated_at  # type: ignore[operator]


def test_approving_the_delegation_also_posts_the_diagnosis(env) -> None:  # type: ignore[no-untyped-def]
    stubs = Stubs(judgements=[judgement("fixed", ci_passed=True)])

    async def go(client: Client) -> tuple[DelegationState, RunState, DelegationState]:
        rig = Rig(client, stubs)
        async with rig.worker:
            triage = await rig.triage(opts("review"))
            await rig.triage_until(triage, Status.AWAITING_REVIEW)
            proposed = await rig.until(lambda s: s.status is DelegationStatus.PROPOSED
                                       and s.step == "review")
            await rig.delegation.execute_update(
                DelegationWorkflow.review, ReviewDecision(approve=True, reviewer="octocat"))
            triaged = await triage.result()
            return proposed, triaged, await rig.until(dispatched(1))

    proposed, triaged, d = run_in(env, go)
    assert proposed.attempt == 0 and stubs.dispatches[:1] and d.reviewed_by == "octocat"
    assert triaged.status is Status.POSTED and triaged.reviewed_by == "octocat"
    assert "after review by @octocat" in stubs.posts[0].body


def test_rejecting_the_delegation_leaves_the_diagnosis_in_review(env) -> None:  # type: ignore[no-untyped-def]
    stubs = Stubs()

    async def go(client: Client) -> tuple[DelegationState, RunState]:
        rig = Rig(client, stubs)
        async with rig.worker:
            triage = await rig.triage(opts("review"))
            await rig.until(lambda s: s.step == "review")
            await rig.delegation.execute_update(
                DelegationWorkflow.review,
                ReviewDecision(approve=False, reviewer="octocat", note="not this one"))
            d = await rig.delegation.result()
            await asyncio.sleep(0.3)
            return d, await triage.query(TriageWorkflow.state)

    d, triaged = run_in(env, go)
    assert d.status is DelegationStatus.REJECTED and d.closed_reason == "not this one"
    assert triaged.status is Status.AWAITING_REVIEW and not stubs.dispatches


def test_a_failed_attempt_is_retried_with_its_history_then_given_up(env) -> None:  # type: ignore[no-untyped-def]
    stubs = Stubs(judgements=[
        judgement("not_fixed", "build still fails", sha="a1", conclusion="success"),
        judgement("not_fixed", "CI passed, but the diff guard failed", sha="a2",
                  ci_passed=True),
    ])

    async def go(client: Client) -> DelegationState:
        rig = Rig(client, stubs)
        async with rig.worker:
            await rig.triage(opts("auto"))
            await rig.until(dispatched(1))
            await rig.delegation.signal(DelegationWorkflow.fix_run, FixRun(run_id=11))
            await rig.until(dispatched(2))
            # A redelivery of a run already judged changes nothing.
            await rig.delegation.signal(DelegationWorkflow.fix_run, FixRun(run_id=11))
            await rig.delegation.signal(DelegationWorkflow.fix_run, FixRun(run_id=12))
            return await rig.delegation.result()

    d = run_in(env, go)
    assert d.status is DelegationStatus.GAVE_UP and d.attempt == 2
    assert [h["outcome"] for h in d.history] == ["build still fails",
                                                 "CI passed, but the diff guard failed"]
    assert [h["sha"] for h in d.history] == ["a1", "a2"]
    assert [x.payload["attempt"] for x in stubs.dispatches] == [1, 2]
    # The second brief carries what the first attempt did.
    assert "build still fails" in stubs.dispatches[1].payload["brief"]
    assert stubs.judged[1].judged == ["a1"] and len(stubs.judged) == 2
    assert stubs.headlines()[-1] == "### ci-triage fix: gave up, over to you"


def test_claude_pushing_nothing_is_a_failed_attempt(env) -> None:  # type: ignore[no-untyped-def]
    stubs = Stubs(pushed=False)

    async def go(client: Client) -> DelegationState:
        rig = Rig(client, stubs)
        async with rig.worker:
            await rig.triage(opts("auto", delegate_attempts=1))
            await rig.until(dispatched(1))
            await rig.delegation.signal(DelegationWorkflow.fix_run,
                                        FixRun(run_id=5, fix_workflow=True, attempt=1))
            return await rig.delegation.result()

    d = run_in(env, go)
    assert d.status is DelegationStatus.GAVE_UP
    assert d.closed_reason == "Claude finished without pushing a fix" and not stubs.fix_prs


def test_a_plan_with_no_code_fix_spends_no_claude_run(env) -> None:  # type: ignore[no-untyped-def]
    plan = FixPlan(feasible=False, blocker="the token needs rotating", goal="g", steps=[],
                   verify=[])
    stubs = Stubs(plan=plan)

    async def go(client: Client) -> DelegationState:
        rig = Rig(client, stubs)
        async with rig.worker:
            await rig.triage(opts("auto"))
            return await rig.until(lambda s: s.final)

    d = run_in(env, go)
    assert d.status is DelegationStatus.GAVE_UP
    assert d.closed_reason == "planner: the token needs rotating" and not stubs.dispatches
    assert stubs.headlines() == ["### ci-triage fix: no code fix, over to you"]


def test_no_ci_before_the_deadline_closes_it_stale(env) -> None:  # type: ignore[no-untyped-def]
    stubs = Stubs()

    async def go(client: Client) -> DelegationState:
        rig = Rig(client, stubs)
        async with rig.worker:
            await rig.triage(opts("auto", delegate_deadline=timedelta(seconds=1)))
            return await rig.until(lambda s: s.final)

    d = run_in(env, go)
    assert d.status is DelegationStatus.STALE and "within 0:00:01" in (d.closed_reason or "")
    assert stubs.headlines()[-1] == "### ci-triage fix: stale"


def test_a_closed_pull_request_closes_the_delegation(env) -> None:  # type: ignore[no-untyped-def]
    stubs = Stubs()

    async def go(client: Client) -> DelegationState:
        rig = Rig(client, stubs)
        async with rig.worker:
            await rig.triage(opts("auto"))
            await rig.until(dispatched(1))
            stubs.pull_state_ = "closed"
            await rig.delegation.signal(DelegationWorkflow.pull_changed)
            return await rig.delegation.result()

    d = run_in(env, go)
    assert d.status is DelegationStatus.CLOSED and d.closed_reason == "#7 was closed"


def test_one_delegation_per_pull_request(env) -> None:  # type: ignore[no-untyped-def]
    stubs = Stubs()

    async def go(client: Client) -> tuple[RunState, RunState]:
        rig = Rig(client, stubs)
        async with rig.worker:
            first = await (await rig.triage(opts("auto"))).result()
            await rig.until(dispatched(1))
            # Another workflow failed on the same commit of the same PR. Not
            # delegated, its diagnosis waits for a person like any other.
            second = await rig.triage_until(await rig.triage(opts("auto")),
                                            Status.AWAITING_REVIEW)
            return first, second

    first, second = run_in(env, go)
    assert first.delegation is not None and second.delegation is None
    assert second.delegation_reason == "not delegated: a delegation is already open on #7"
    assert len(stubs.dispatches) == 1


def test_an_ineligible_run_says_why_and_starts_nothing(env) -> None:  # type: ignore[no-untyped-def]
    stubs = Stubs(eligible=False)

    async def go(client: Client) -> RunState:
        rig = Rig(client, stubs)
        async with rig.worker:
            h = await rig.triage(opts("auto"))
            return await rig.triage_until(h, Status.AWAITING_REVIEW)

    state = run_in(env, go)
    assert state.delegation is None
    assert state.delegation_reason == "not delegated: pull request #7 comes from a fork"


def test_delegation_off_leaves_the_triage_as_it_was(env) -> None:  # type: ignore[no-untyped-def]
    stubs = Stubs()

    async def go(client: Client) -> RunState:
        rig = Rig(client, stubs)
        async with rig.worker:
            h = await rig.triage(opts("off"))
            return await rig.triage_until(h, Status.AWAITING_REVIEW)

    state = run_in(env, go)
    assert state.delegation is None and state.delegation_reason is None
    assert not stubs.dispatches


def test_the_state_reads_as_the_dashboards_delegation_row() -> None:
    fields = set(DelegationState.model_fields)
    dashboard = {"id", "repo", "pr_number", "origin_run", "workflow_id", "failed_jobs",
                 "head_branch", "head_sha", "base_branch", "fix_branch", "fix_pr", "command",
                 "status", "attempt", "max_attempts", "brief", "history", "last_run_id",
                 "guard_result", "closed_reason", "error", "reviewed_by", "comment_url",
                 "created_at", "updated_at", "deadline", "plan", "plan_checks", "trail",
                 "category"}
    assert dashboard <= fields



def test_a_delegation_history_replays_without_nondeterminism(env) -> None:  # type: ignore[no-untyped-def]
    """The guard on every change to `delegation.py`: a recorded history, with
    a failed attempt, a retry and a fix, must replay against the current code."""
    from temporalio.worker import Replayer

    stubs = Stubs(judgements=[judgement("not_fixed", "still red", sha="r1"),
                              judgement("fixed", ci_passed=True, sha="r2")])

    async def go(client: Client) -> None:
        rig = Rig(client, stubs)
        async with rig.worker:
            triage = await rig.triage(opts("auto"))
            await rig.until(dispatched(1))
            await rig.delegation.signal(DelegationWorkflow.fix_run, FixRun(run_id=21))
            await rig.until(dispatched(2))
            await rig.delegation.signal(DelegationWorkflow.fix_run, FixRun(run_id=22))
            await rig.delegation.result()
            await triage.result()
        for handle in (rig.delegation, triage):
            await Replayer(workflows=[TriageWorkflow, DelegationWorkflow],
                           data_converter=pydantic_data_converter).replay_workflow(
                await handle.fetch_history())

    run_in(env, go)


def test_the_intake_can_find_a_running_delegation_by_its_fix_branch(env) -> None:  # type: ignore[no-untyped-def]
    """The intake's lookup, against the real server: the visibility query it
    sends, and the memo the triage workflow leaves on the child."""
    stubs = Stubs()

    async def go(client: Client) -> tuple[dict, str]:
        rig = Rig(client, stubs)
        async with rig.worker:
            await rig.triage(opts("auto"))
            d = await rig.until(dispatched(1))
            query = "WorkflowType = 'delegation' AND ExecutionStatus = 'Running'"
            for _ in range(100):  # visibility trails the start by a moment
                async for wf in client.list_workflows(query, limit=500):
                    memo = await wf.memo()
                    if memo.get("fix_branch") == d.fix_branch:
                        await rig.delegation.terminate("test over")
                        return dict(memo), wf.id
                await asyncio.sleep(0.1)
        raise AssertionError("not listed")

    memo, wf_id = run_in(env, go)
    assert wf_id.endswith("/7") and memo["repo"].startswith("acme/w")
    assert memo["workflow_id"] == RUN.workflow_id
    assert memo["fix_branch"] == f"ci-triage/fix-{memo['origin_run']}"


def _bug(message: str) -> ApplicationError:
    return ApplicationError(message, type="bug", non_retryable=True)


def test_rejecting_the_diagnosis_rejects_the_delegation_waiting_on_it(env) -> None:  # type: ignore[no-untyped-def]
    """As on the SQLite engine: a fix built on a diagnosis a person turned
    down has nothing to stand on."""
    stubs = Stubs()

    async def go(client: Client) -> DelegationState:
        rig = Rig(client, stubs)
        async with rig.worker:
            triage = await rig.triage(opts("review"))
            await rig.triage_until(triage, Status.AWAITING_REVIEW)
            await rig.until(lambda s: s.step == "review")
            await triage.execute_update(TriageWorkflow.review,
                                        ReviewDecision(approve=False, reviewer="octocat"))
            return await rig.delegation.result()

    d = run_in(env, go)
    assert d.status is DelegationStatus.REJECTED
    assert d.closed_reason == "the diagnosis was rejected" and d.reviewed_by == "octocat"
    assert not stubs.dispatches


def test_a_run_that_cannot_be_judged_does_not_end_the_delegation(env) -> None:  # type: ignore[no-untyped-def]
    """One run GitHub or the sandbox could not judge is skipped, as the SQLite
    engine fails that one follow-up and keeps the delegation; a later run
    still decides it."""
    stubs = Stubs(judgements=[_bug("sandbox crashed"), judgement("fixed", ci_passed=True)])

    async def go(client: Client) -> DelegationState:
        rig = Rig(client, stubs)
        async with rig.worker:
            await rig.triage(opts("auto"))
            await rig.until(dispatched(1))
            await rig.delegation.signal(DelegationWorkflow.fix_run, FixRun(run_id=31))
            await rig.until(lambda s: s.error is not None)
            await rig.delegation.signal(DelegationWorkflow.fix_run, FixRun(run_id=32))
            return await rig.delegation.result()

    d = run_in(env, go)
    assert d.status is DelegationStatus.FIXED and "sandbox crashed" in (d.error or "")


def test_a_delegation_that_cannot_go_on_says_so_on_the_pull_request(env) -> None:  # type: ignore[no-untyped-def]
    stubs = Stubs(dispatch_error=_bug("dispatch refused"))

    async def go(client: Client) -> DelegationState:
        rig = Rig(client, stubs)
        async with rig.worker:
            await rig.triage(opts("auto"))
            return await rig.until(lambda s: s.final)

    d = run_in(env, go)
    assert d.status is DelegationStatus.GAVE_UP and "dispatch refused" in (d.closed_reason or "")
    assert stubs.headlines()[-1] == "### ci-triage fix: gave up, over to you"


def test_the_routes_tell_two_delegations_on_one_pull_request_apart(env) -> None:  # type: ignore[no-untyped-def]
    """Every delegation on a PR shares its id; each is its own run."""
    from ci_triage.temporal.intake import find_delegation, list_delegations

    stubs = Stubs()

    async def go(client: Client) -> tuple[set[int], tuple, tuple, DelegationState, int]:
        from ci_triage.temporal.intake import delegation_state

        rig = Rig(client, stubs)
        first_run = 100 + uuid.uuid4().int % 10**6
        async with rig.worker:
            o = opts("auto", delegate_deadline=timedelta(seconds=1))
            await (await rig.triage(o, run_id=first_run)).result()
            await rig.until(lambda s: s.final)  # stale, so the PR is free again
            await (await rig.triage(o, run_id=first_run + 1)).result()
            await rig.until(lambda s: s.origin_run == first_run + 1 and s.final)
            origins: set[int] = set()
            for _ in range(100):  # visibility trails the starts by a moment
                origins = {d.origin_run for d in await list_delegations(client, 500)
                           if d.repo == rig.repo}
                if len(origins) == 2:
                    break
                await asyncio.sleep(0.1)
            a = await find_delegation(client, first_run)
            b = await find_delegation(client, first_run + 1)
            assert a is not None and b is not None
            return origins, a, b, await delegation_state(client, *a), first_run

    origins, a, b, first_state, first_run = run_in(env, go)
    assert origins == {first_run, first_run + 1}
    assert a[0] == b[0] and a[1] != b[1]  # one id, two runs
    assert first_state is not None and first_state.origin_run == first_run


def test_the_review_queue_finds_reads_and_approves_a_run_by_its_github_id(env) -> None:  # type: ignore[no-untyped-def]
    """The dashboard knows a run by its GitHub run id; the intake resolves
    that to the newest attempt's workflow, against the real server."""
    from ci_triage.temporal.intake import find_run, review_run, run_page, run_verdict_source

    stubs = Stubs()

    async def go(client: Client) -> tuple[dict, tuple, RunState]:
        rig = Rig(client, stubs)
        run_id = 100 + uuid.uuid4().int % 10**6
        async with rig.worker:
            h = await rig.triage(opts("off"), run_id=run_id)
            await rig.triage_until(h, Status.AWAITING_REVIEW)
            for _ in range(100):  # visibility trails the start by a moment
                if await find_run(client, run_id) is not None:
                    break
                await asyncio.sleep(0.1)
            row = await run_page(client, run_id)
            found = await run_verdict_source(client)(run_id)
            done = await review_run(client, run_id,
                                    ReviewDecision(approve=True, reviewer="octocat"))
            assert row is not None and found is not None
            return row, found, done

    row, (fixture, verdict), done = run_in(env, go)
    assert row["status"] == "awaiting_review" and row["fixture"] == str(FIXTURE)
    assert row["verdict"]["category"] == "regression" and row["delegations"] == []
    assert fixture == FIXTURE and verdict["category"] == "regression"
    assert done.status is Status.POSTED and done.reviewed_by == "octocat"
