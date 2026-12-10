"""The triage workflow's side effects, one activity per step.

Activities are where everything non-deterministic lives: GitHub, the model,
the clock, the disk. Each one takes and returns a model from `contracts`, and
none of them raises anything but a typed `ApplicationError` whose `type` is a
`FailureKind`. The retry policies in `workflow.py` decide on that type alone,
so "is this worth retrying" has one answer, in `failures.classify`.
"""

from __future__ import annotations

import asyncio
import functools
import logging
from collections.abc import Awaitable, Callable
from pathlib import Path

from temporalio import activity
from temporalio.exceptions import ApplicationError

from ci_triage.failures import classify
from ci_triage.github import load_fixture, save_fixture
from ci_triage.service import GitHubPipeline, Settings
from ci_triage.temporal.contracts import (
    Capture,
    CitationCheck,
    Citations,
    DelegationRequest,
    DiagnoseRequest,
    Diagnosis,
    DispatchRequest,
    FixPrRequest,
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
    RunRef,
    Target,
    TargetRequest,
    VerifyRequest,
)

log = logging.getLogger("ci_triage.temporal")

#: How often a long activity tells the server it is alive. The workflow's
#: heartbeat timeout is a few times this: a worker killed mid-triage is noticed
#: after that long, not after the whole start-to-close budget.
HEARTBEAT_EVERY = 5.0
#: Every activity heartbeats, short ones included. Without it a worker that dies
#: mid-post is noticed only when the step's start-to-close timeout runs out:
#: the chaos harness measured 122 s for a comment GitHub already had.


def typed[**P, R](fn: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R]]:
    """Turn whatever an activity raises into one typed, classified failure."""

    @functools.wraps(fn)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        try:
            return await fn(*args, **kwargs)
        except ApplicationError:
            raise
        except Exception as exc:
            f = classify(exc)
            log.warning("%s failed: %s", fn.__name__, f)
            raise ApplicationError(
                str(f),
                f,
                type=f.kind.value,
                non_retryable=not f.retryable,
                next_retry_delay=f.retry_after,
            ) from exc

    return wrapper


async def _with_heartbeat[R](fn: Callable[[], R]) -> R:
    """Run blocking work on a thread, heartbeating while it runs."""
    task = asyncio.ensure_future(asyncio.to_thread(fn))
    while True:
        done, _ = await asyncio.wait({task}, timeout=HEARTBEAT_EVERY)
        if done:
            return task.result()
        activity.heartbeat()


class Activities:
    """Bound to one service configuration; registered with the worker as methods."""

    def __init__(self, settings: Settings, pipeline: GitHubPipeline | None = None):
        self.settings = settings
        self.pipeline = pipeline or GitHubPipeline(settings)

    def _capture_dir(self, ref: RunRef) -> Path:
        # Keyed on the attempt: a re-run must never overwrite the capture an
        # earlier attempt's verdict was checked against.
        return self.settings.capture_root / f"attempt-{ref.run_attempt}"

    @activity.defn(name="capture")
    @typed
    async def capture(self, ref: RunRef) -> Capture:
        owner, repo = ref.owner_repo

        def fetch() -> Path:
            with self.pipeline._client(ref) as client:
                return save_fixture(client, owner, repo, ref.run_id, root=self._capture_dir(ref),
                                    overwrite=True)

        fixture = await _with_heartbeat(fetch)
        run, _, _ = load_fixture(fixture)
        return Capture(ref=ref, fixture=str(fixture), run=run)

    @activity.defn(name="diagnose")
    @typed
    async def diagnose(self, req: DiagnoseRequest) -> Diagnosis:
        from ci_triage.agent import triage
        from ci_triage.sandbox import make_sandbox

        s = self.settings
        sandbox = (make_sandbox(s.sandbox, image=s.sandbox_image)
                   if req.sandbox and s.sandbox else None)
        result = await _with_heartbeat(
            lambda: triage(req.capture.fixture, model=req.model, trace=s.trace, sandbox=sandbox)
        )
        u = result.usage
        return Diagnosis(
            verdict=result.verdict,
            route=result.route,
            route_reason=result.route_reason,
            trail=list(result.trail),
            cached=result.cached,
            requests=u.requests if u else None,
            input_tokens=u.input_tokens if u else None,
            output_tokens=u.output_tokens if u else None,
        )

    @activity.defn(name="verify_citations")
    @typed
    async def verify_citations(self, req: VerifyRequest) -> Citations:
        """Look every quote up in the captured log. Never cached, never skipped:
        this is what decides whether a comment may be posted."""
        from ci_triage.agent import check_evidence
        from ci_triage.tools import TriageContext

        checks = check_evidence(TriageContext(Path(req.fixture)), req.verdict)
        return Citations(checks=[CitationCheck(evidence=c.evidence, ok=c.ok, reason=c.reason)
                                 for c in checks])

    @activity.defn(name="reproduce")
    @typed
    async def reproduce(self, req: ReproduceRequest) -> Reproduction:
        """Rerun the failing step at the run's commit, in the sandbox."""
        from ci_triage.sandbox import make_sandbox
        from ci_triage.tools import TriageContext

        s = self.settings
        if not s.sandbox:
            return Reproduction(ran=False, summary="no sandbox configured")
        ctx = TriageContext(Path(req.capture.fixture))
        command = req.command or ctx.failing_command()
        if not command:
            return Reproduction(ran=False, summary="the failing step ran an action, not a script")
        # The failing job's earlier steps, replayed first: they install what
        # the failing command needs. Only for the job's own failing command.
        setup = "" if req.command else ctx.failing_setup()
        sandbox = make_sandbox(s.sandbox, image=s.sandbox_image)
        run = req.capture.run
        r = await _with_heartbeat(lambda: sandbox.run(
            f"https://github.com/{run.repository.full_name}", run.head_sha, command,
            setup=setup))
        return Reproduction(ran=r.ran, reproduced=r.ran and not r.passed, summary=r.outcome())

    @activity.defn(name="find_pulls")
    @typed
    async def find_pulls(self, capture: Capture) -> list[int]:
        return await _with_heartbeat(
            lambda: self.pipeline.pulls(capture.ref, capture.run))  # type: ignore[arg-type]

    @activity.defn(name="post_comment")
    @typed
    async def post_comment(self, req: PostRequest) -> Posted:
        """Upsert the comment on every PR. Safe to retry: the marker turns a
        second attempt into an edit of the comment the first one left."""
        urls: list[str] = []
        for n in req.pulls:
            post = functools.partial(self.pipeline.post, req.ref, n, req.body, req.marker)
            urls.append(await _with_heartbeat(post))
        return Posted(urls=urls)

    # -- delegation --------------------------------------------------------

    @activity.defn(name="delegation_target")
    @typed
    async def delegation_target(self, req: TargetRequest) -> Target:
        """Whether this verdict may be handed to Claude, and on which PR.

        The same rules as the SQLite engine (`delegate.eligible`), less the
        "one open delegation per PR" check: here the server holds that, by
        refusing a second delegation workflow with the PR's id.
        """
        from ci_triage.delegate import eligible, failed_job_names, fix_branch
        from ci_triage.service import _brief_inputs, failing_setup

        run, ref = req.capture.run, req.capture.ref

        def look() -> Target:
            pull = None
            for number in self.pipeline.pulls(ref, run):  # type: ignore[arg-type]
                candidate = self.pipeline.pull(ref, number)
                if candidate.state == "open" and candidate.head_sha == run.head_sha:
                    pull = candidate
                    break
            ok, why = eligible(req, run, pull, mode=req.mode, already_open=False)
            if not ok or pull is None:
                return Target(ok=False, reason=why)
            branch = fix_branch(run.id)
            if self.pipeline.branch_head(ref, branch) is not None:
                return Target(ok=False, reason=f"branch {branch} already exists")
            fixture = Path(req.capture.fixture)
            _, jobs, _ = load_fixture(fixture)
            command, files = _brief_inputs(fixture)
            return Target(
                ok=True, reason="eligible", failed_jobs=failed_job_names(jobs),
                command=command, files=files,
                # Only with the job's own failing command, as for a reproduction.
                setup=failing_setup(fixture) if command else "",
                pull=PullRef(number=pull.number, head_ref=pull.head_ref, head_sha=pull.head_sha,
                             base_ref=pull.base_ref or None),
            )

        return await _with_heartbeat(look)

    @activity.defn(name="plan_fix")
    @typed
    async def plan_fix(self, req: DelegationRequest) -> PlanOutcome:
        """Plan the fix against the code at the failing commit.

        A planner that fails is not a failed delegation: Claude then gets the
        plain brief, as on the SQLite engine (`service._plan_for`).
        """
        def plan() -> PlanOutcome:
            try:
                planned = self.pipeline.plan(req.origin.ref, req.origin.run, req.verdict,
                                             Path(req.origin.fixture))
            except Exception as exc:
                log.warning("%s: the planner failed, delegating without a plan: %s",
                            req.workflow_id, exc)
                from ci_triage.planner import PlanResult

                # Shaped as the SQLite engine records it, so the reason reaches
                # `plan_checks`, which the dashboard shows.
                failed = PlanResult(
                    None, dropped=f"the planner failed: {type(exc).__name__}: {exc}"[:500])
                return PlanOutcome(checks=failed.checks_json(), dropped=failed.dropped)
            return PlanOutcome(plan=planned.plan if planned.usable else None,
                               checks=planned.checks_json(), dropped=planned.dropped)

        return await _with_heartbeat(plan)

    @activity.defn(name="pull_state")
    @typed
    async def pull_state(self, req: PullStateRequest) -> PullState:
        def look() -> PullState:
            pull = self.pipeline.pull(req.on, req.pr)
            head = (self.pipeline.branch_head(req.on, req.fix_branch)
                    if req.fix_branch else None)
            return PullState(state=pull.state, merged=pull.merged, head_sha=pull.head_sha,
                             fix_head=head)

        return await _with_heartbeat(look)

    @activity.defn(name="dispatch_fix")
    @typed
    async def dispatch_fix(self, req: DispatchRequest) -> None:
        """Send the brief to the repository's fix workflow."""
        await _with_heartbeat(lambda: self.pipeline.dispatch(req.on, req.payload))

    @activity.defn(name="post_note")
    @typed
    async def post_note(self, req: NoteRequest) -> str:
        """Upsert the delegation's one PR comment, keyed by its marker."""
        return await _with_heartbeat(
            lambda: self.pipeline.post(req.on, req.pr, req.body, req.marker))

    @activity.defn(name="open_fix_pr")
    @typed
    async def open_fix_pr(self, req: FixPrRequest) -> int:
        """Open the draft PR that gives the repository's `pull_request` CI a
        run to start. Reuses one already open, so a retry opens no second."""
        return await _with_heartbeat(lambda: self.pipeline.open_fix_pr(
            req.on, head=req.head, base=req.base, title=req.title, body=req.body))

    @activity.defn(name="fix_workflow_outcome")
    @typed
    async def fix_workflow_outcome(self, req: FixWorkflowRequest) -> FixWorkflowDone:
        from ci_triage.service import fix_workflow_outcome

        def judge() -> FixWorkflowDone:
            run = self.pipeline.get_run(req.on, req.run_id)
            done = fix_workflow_outcome(self.pipeline, req.on, run, fix_branch=req.fix_branch,
                                        before=req.before, attempt=req.attempt)
            return FixWorkflowDone(pushed=done.pushed, head=done.head, entry=done.entry)

        return await _with_heartbeat(judge)

    @activity.defn(name="judge_fix_run")
    @typed
    async def judge_fix_run(self, req: JudgeRequest) -> Judgement:
        """Whether a CI run on the fix branch fixed it: CI, the diff guard, and
        the sandbox when there is one (`service.judge_fix_run`)."""
        from ci_triage.service import judge_fix_run

        def judge() -> Judgement:
            run = self.pipeline.get_run(req.on, req.run_id)
            j = judge_fix_run(
                self.pipeline, req.on, run, workflow_id=req.workflow_id, judged=set(req.judged),
                fix_branch=req.fix_branch, pr_number=req.pr, head_sha=req.head_sha,
                failed_jobs=req.failed_jobs, cited=req.cited, category=req.category,
                command=req.command, setup=req.setup,
            )
            g = j.guard
            return Judgement(
                kind=j.kind, reason=j.reason, ci_passed=j.ci_passed,
                guard=g.to_json() if g is not None else None,
                violations=list(g.violations) if g is not None else [],
                flags=list(g.flags) if g is not None else [],
                trial_note=j.trial_note, run=run,
            )

        return await _with_heartbeat(judge)

    def all(self) -> list[Callable]:
        return [self.capture, self.diagnose, self.verify_citations, self.reproduce,
                self.find_pulls, self.post_comment, self.delegation_target, self.plan_fix,
                self.pull_state, self.dispatch_fix, self.post_note, self.open_fix_pr,
                self.fix_workflow_outcome, self.judge_fix_run]
