"""One workflow per failed run attempt.

    capture ─▶ diagnose ─▶ verify citations ─▶ reproduce (sandbox, optional)
                                                     │
                     decide (pure, the same rule as the SQLite service)
                        │                      │
                    post comment       wait for a reviewer (update)
                                               │
                                     approve ─▶ post · reject ─▶ done

What the SQLite service built by hand, Temporal provides:

* **The queue and its claim.** There is no `runs` table to poll and no
  compare-and-set to claim a row. A task queue hands each step to one worker.
* **Idempotent intake.** The workflow id is the run attempt
  (`RunRef.workflow_id`), so a duplicate delivery fails to start a second one.
* **Retry with backoff.** Each step has a retry policy, and a failure's type
  (`FailureKind`) decides whether it is retried at all. A 429 waits for exactly
  as long as the provider said.
* **Crash recovery.** A worker killed mid-step is noticed when its heartbeats
  stop. The step is retried on another worker, and the steps before it are
  never run again: their results are in the history.
* **The human gate.** A reviewer's decision is a workflow update, validated
  before it is accepted, so two reviewers cannot both decide the same run.

What it costs is determinism. This code is replayed from its history every
time a worker picks the workflow up. So it may not read the clock, the disk,
the network or a random number, may not iterate over anything unordered, and
may not change the order of the steps it schedules without a `workflow.patched`
guard for runs already in flight. See `TEMPORAL.md`.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError, WorkflowAlreadyStartedError
from temporalio.workflow import ParentClosePolicy

with workflow.unsafe.imports_passed_through():
    from ci_triage.failures import Failure, FailureKind
    from ci_triage.models import FailureCategory, Route
    from ci_triage.service import AUTO_REVIEWER, comment_marker, decide, render_comment
    from ci_triage.store import Status
    from ci_triage.temporal.contracts import (
        Capture,
        CitationCheck,
        Citations,
        DelegationRequest,
        DiagnoseRequest,
        Diagnosis,
        Posted,
        PostRequest,
        ReproduceRequest,
        Reproduction,
        ReviewDecision,
        RunRef,
        RunState,
        Target,
        TargetRequest,
        TriageOptions,
        VerifyRequest,
    )

#: Failure kinds a retry cannot fix. Retrying them only spends quota or time.
NEVER_RETRY = [k.value for k in FailureKind if k not in {
    FailureKind.QUOTA, FailureKind.PROVIDER_DOWN,
    FailureKind.GITHUB_RATE_LIMITED, FailureKind.GITHUB_DOWN,
}]

GITHUB_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=2),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(minutes=5),
    maximum_attempts=10,
    non_retryable_error_types=NEVER_RETRY,
)

#: The model step retries until its schedule-to-close budget runs out: a quota
#: that resets tomorrow is still worth waiting for, and each attempt that hits
#: it costs nothing. A 429's `retry-after` overrides the backoff interval.
MODEL_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=5),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(minutes=2),
    maximum_attempts=0,
    non_retryable_error_types=NEVER_RETRY,
)

LOCAL_RETRY = RetryPolicy(maximum_attempts=3, non_retryable_error_types=NEVER_RETRY)

#: A worker that stops heartbeating for this long is presumed dead, and the
#: step it held is given to another worker.
HEARTBEAT_TIMEOUT = timedelta(seconds=20)


def _failure(err: ActivityError) -> Failure:
    """The typed failure an activity raised, or a BUG when it carried none."""
    cause = err.cause
    details = cause.details if isinstance(cause, ApplicationError) else ()
    try:
        return Failure.model_validate(details[0])
    except (IndexError, ValueError):
        return Failure(kind=FailureKind.BUG, message=str(cause or err)[:2000])


@dataclass(frozen=True)
class _Judged:
    """What `decide` reads off a verdict, assembled from the typed step results."""

    evidence_ok: bool
    checks: list[CitationCheck]
    route: Route
    route_reason: str


#: Categories worth a reproduction: the ones a rerun can confirm or refute.
REPRODUCIBLE = frozenset({FailureCategory.REGRESSION, FailureCategory.FLAKY})


@workflow.defn(name="triage")
class TriageWorkflow:
    def __init__(self) -> None:
        self._state: RunState | None = None
        self._decision: ReviewDecision | None = None

    # -- what the outside world sees ---------------------------------------

    @workflow.query
    def state(self) -> RunState:
        assert self._state is not None
        return self._state

    @workflow.update
    async def review(self, decision: ReviewDecision) -> RunState:
        """A person's approval or rejection. Returns once it has been acted on,
        so the reviewer learns whether the comment was posted."""
        self._decision = decision
        await workflow.wait_condition(lambda: self._state is not None and self._state.final)
        assert self._state is not None
        return self._state

    @review.validator
    def _check_review(self, decision: ReviewDecision) -> None:
        # Runs before the update is written to history: a rejected update
        # leaves no trace and changes nothing. Updates are handled one at a
        # time, so the second of two simultaneous approvals sees the first.
        s = self._state
        if s is None or s.status is not Status.AWAITING_REVIEW or self._decision is not None:
            status = s.status.value if s else "starting"
            raise ApplicationError(f"run is {status}, not awaiting review", type="conflict")
        if decision.approve and not s.evidence_ok:
            raise ApplicationError(
                "a citation failed verification; it can be rejected, not posted", type="conflict")
        if decision.edit is not None and not decision.approve:
            raise ApplicationError("an edit goes with an approval, not a rejection",
                                   type="conflict")

    @workflow.signal
    def vouch(self, decision: ReviewDecision) -> None:
        """The delegation this run started was approved: that approves the
        diagnosis too, when it still waits for review. One approval, not two."""
        s = self._state
        if s is not None and not s.final and self._decision is None and s.evidence_ok:
            self._decision = decision

    # -- the run -----------------------------------------------------------

    def _move(self, **changes: object) -> None:
        assert self._state is not None
        self._state = self._state.model_copy(update={**changes, "updated_at": workflow.now()})

    @workflow.run
    async def run(self, ref: RunRef, opts: TriageOptions) -> RunState:
        self._state = RunState(ref=ref, status=Status.QUEUED, updated_at=workflow.now())
        try:
            return await self._triage(ref, opts)
        except ActivityError as err:
            failure = _failure(err)
            assert self._state is not None
            self._move(status=Status.FAILED, reason=f"{self._state.step}: {failure}",
                       failure=failure)
            return self._state

    async def _triage(self, ref: RunRef, opts: TriageOptions) -> RunState:
        self._move(status=Status.RUNNING, step="capture")
        capture: Capture = await workflow.execute_activity(
            "capture", ref, result_type=Capture,
            start_to_close_timeout=timedelta(minutes=10), heartbeat_timeout=HEARTBEAT_TIMEOUT,
            retry_policy=GITHUB_RETRY,
        )

        self._move(step="diagnose", fixture=capture.fixture)
        diagnosis: Diagnosis = await workflow.execute_activity(
            "diagnose", DiagnoseRequest(capture=capture, model=opts.model, sandbox=opts.sandbox),
            result_type=Diagnosis,
            # Room for MAX_REPRODUCTIONS sandbox runs of up to ~17 min each, plus
            # the model. A dead worker is still noticed by its heartbeat.
            start_to_close_timeout=timedelta(minutes=60), heartbeat_timeout=HEARTBEAT_TIMEOUT,
            schedule_to_close_timeout=timedelta(hours=24), retry_policy=MODEL_RETRY,
        )
        verdict = diagnosis.verdict
        self._move(step="verify", verdict=verdict, route=diagnosis.route, trail=diagnosis.trail)

        citations: Citations = await workflow.execute_activity(
            "verify_citations", VerifyRequest(fixture=capture.fixture, verdict=verdict),
            result_type=Citations,
            start_to_close_timeout=timedelta(minutes=1), retry_policy=LOCAL_RETRY,
        )
        self._move(evidence_ok=citations.ok, checks=citations.checks)

        # `opts.sandbox` alone is how workflows started before `reproduce`
        # existed asked for this step; they keep it.
        if (opts.reproduce or opts.sandbox) and citations.ok and verdict.category in REPRODUCIBLE:
            self._move(step="reproduce")
            # Optional, and nothing below reads it: a sandbox that fails leaves
            # its failure on the state, and the verified diagnosis carries on.
            try:
                repro: Reproduction = await workflow.execute_activity(
                    "reproduce", ReproduceRequest(capture=capture), result_type=Reproduction,
                    start_to_close_timeout=timedelta(minutes=30),
                    heartbeat_timeout=HEARTBEAT_TIMEOUT, retry_policy=LOCAL_RETRY,
                )
                self._move(reproduction=repro)
            except ActivityError as err:
                self._move(failure=_failure(err))

        judged = _Judged(citations.ok, citations.checks, diagnosis.route, diagnosis.route_reason)
        pulls: list[int] = []
        if citations.ok and diagnosis.route is Route.AUTO_POST:
            pulls = await self._pulls(capture)
        status, reason = decide(judged, pulls=pulls, post_comments=opts.post_comments)  # type: ignore[arg-type]
        body = render_comment(capture.run, verdict, trail=diagnosis.trail)
        self._move(comment=body, reason=reason)

        # The default `delegate="off"` keeps runs started before delegation
        # moved here off this path, so their histories replay unchanged.
        if opts.delegate != "off" and citations.ok:
            started = await self._delegate(capture, diagnosis, opts)
            if started and opts.delegate == "auto" and status is Status.AWAITING_REVIEW:
                # Nobody reviews an automatic delegation, so without this the
                # PR would hear Claude is fixing something it was never told.
                self._decision = ReviewDecision.model_construct(
                    approve=True, reviewer=AUTO_REVIEWER,
                    note="posted with an automatic delegation")

        if status is Status.AWAITING_REVIEW:
            status, reason, body = await self._review(capture, opts)
            if status is Status.REJECTED:
                self._move(status=status, reason=reason, step="done")
                await self._reject_delegation()
                return self._state  # type: ignore[return-value]
            pulls = await self._pulls(capture)
            if not pulls:
                status, reason = Status.NO_PR, f"{reason}; no open pull request for this commit"
            elif not opts.post_comments:
                status, reason = Status.DRY_RUN, f"{reason}; CI_TRIAGE_POST_COMMENTS is off"
            else:
                status = Status.POSTED

        url = None
        if status is Status.POSTED:
            self._move(step="post")
            posted: Posted = await workflow.execute_activity(
                "post_comment",
                PostRequest(ref=ref, pulls=pulls, body=body, marker=comment_marker(ref.run_id)),
                result_type=Posted,
                start_to_close_timeout=timedelta(minutes=2), heartbeat_timeout=HEARTBEAT_TIMEOUT,
                retry_policy=GITHUB_RETRY,
            )
            url = " ".join(posted.urls)
        self._move(status=status, reason=reason, comment=body, comment_url=url, step="done")
        return self._state  # type: ignore[return-value]

    async def _delegate(self, capture: Capture, diagnosis: Diagnosis, opts: TriageOptions) -> bool:
        """Hand the fix to Claude in a workflow of its own, when it is eligible.

        Never fails the run: the diagnosis stands on its own, and a delegation
        that cannot be set up leaves its reason on the state.
        """
        self._move(step="delegate")
        try:
            target: Target = await workflow.execute_activity(
                "delegation_target",
                TargetRequest(capture=capture, verdict=diagnosis.verdict, evidence_ok=True,
                              mode=opts.delegate),
                result_type=Target,
                start_to_close_timeout=timedelta(minutes=2), heartbeat_timeout=HEARTBEAT_TIMEOUT,
                retry_policy=GITHUB_RETRY,
            )
        except ActivityError as err:
            self._move(delegation_reason=f"not delegated: {_failure(err)}")
            return False
        if not target.ok or target.pull is None:
            self._move(delegation_reason=f"not delegated: {target.reason}")
            return False
        req = DelegationRequest(
            origin=capture, verdict=diagnosis.verdict, trail=diagnosis.trail, pull=target.pull,
            failed_jobs=target.failed_jobs, command=target.command, setup=target.setup,
            files=target.files,
            mode=opts.delegate, model=opts.model, post_comments=opts.post_comments,
            max_attempts=opts.delegate_attempts, deadline=opts.delegate_deadline,
            proposal_deadline=opts.proposal_deadline,
        )
        try:
            await workflow.start_child_workflow(
                "delegation", req, id=req.workflow_id, task_queue=workflow.info().task_queue,
                # The fix outlives the diagnosis by hours; this run must not
                # take it down when it finishes.
                parent_close_policy=ParentClosePolicy.ABANDON,
                # How the intake finds the delegation a fix-branch run is for.
                memo={"repo": capture.ref.repo, "fix_branch": f"ci-triage/fix-{capture.run.id}",
                      "origin_run": capture.run.id, "workflow_id": capture.run.workflow_id},
            )
        except WorkflowAlreadyStartedError:
            self._move(delegation_reason=(
                f"not delegated: a delegation is already open on #{target.pull.number}"))
            return False
        self._move(delegation=req.workflow_id, delegation_reason=f"delegated on #{req.pull.number}")
        return True

    async def _reject_delegation(self) -> None:
        """A delegation still waiting on this diagnosis is rejected with it, as
        on the SQLite engine: a fix built on a diagnosis a person turned down
        has nothing to stand on. One that already went ahead is left alone."""
        assert self._state is not None
        if self._state.delegation is None:
            return
        try:
            await workflow.get_external_workflow_handle(self._state.delegation).signal(
                "diagnosis_rejected", self._state.reviewed_by or "")
        except Exception as exc:  # it already finished
            workflow.logger.info("could not tell %s: %s", self._state.delegation, exc)

    async def _pulls(self, capture: Capture) -> list[int]:
        return await workflow.execute_activity(
            "find_pulls", capture, result_type=list[int],
            start_to_close_timeout=timedelta(minutes=1), heartbeat_timeout=HEARTBEAT_TIMEOUT,
            retry_policy=GITHUB_RETRY,
        )

    async def _review(self, capture: Capture, opts: TriageOptions) -> tuple[Status, str, str]:
        """Wait for a person. A durable timer: it survives every restart, and
        costs nothing while it waits."""
        self._move(status=Status.AWAITING_REVIEW, step="review")
        try:
            await workflow.wait_condition(lambda: self._decision is not None,
                                          timeout=opts.review_timeout)
        except TimeoutError:
            return Status.REJECTED, f"no reviewer within {opts.review_timeout}", ""
        d = self._decision
        assert d is not None and self._state is not None
        self._move(reviewed_by=d.reviewer, review_note=d.note, review_edit=d.edit)
        if not d.approve:
            return Status.REJECTED, f"rejected by {d.reviewer}", ""
        self._move(status=Status.APPROVED)
        assert self._state.verdict is not None
        body = render_comment(capture.run, self._state.verdict, approved_by=d.reviewer,
                              trail=self._state.trail, edit=d.edit)
        return Status.POSTED, f"approved by {d.reviewer}", body
