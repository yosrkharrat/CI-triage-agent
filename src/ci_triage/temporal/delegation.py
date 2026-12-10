"""One workflow per handed-over fix: brief Claude, follow its push through CI.

    plan ─▶ (review: wait for a person) ─▶ dispatch ─▶ wait for Claude's push
                                               ▲             │
                                               │       CI on the fix branch
                                          retry (≤ N)        │
                                               └── not fixed ┴─ fixed ─▶ done

The triage workflow starts it, detached (`ParentClosePolicy.ABANDON`): the
diagnosis is final long before the fix is, and a fix can take hours.

The SQLite engine ran this as a state machine over a table, driven by two
things: a webhook handler that queued follow-up runs, and a housekeeping loop
that polled for approvals, pushes, closed PRs and deadlines. Here the workflow
waits where it is. The intake signals it when a run on the fix branch or a run
of the fix workflow completes, or when its pull request changes; a deadline is
a durable timer. Nothing polls.

Its id is `delegation/<repo>/<pr>`, so the server allows one running per pull
request: the guarantee the SQLite engine got from a unique index.

The rules are the SQLite engine's own, not copies: eligibility and the brief
(`delegate.py`), the planner, and the judgement of a CI run and of the fix
workflow (`service.judge_fix_run`, `service.fix_workflow_outcome`).
"""

from __future__ import annotations

from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError

with workflow.unsafe.imports_passed_through():
    from ci_triage.delegate import Attempt, fix_branch, render_brief
    from ci_triage.models import FixPlan, Verdict
    from ci_triage.service import (
        AUTO_REVIEWER,
        TRIAGE_CONCLUSIONS,
        delegation_marker,
        render_note,
    )
    from ci_triage.store import DelegationStatus
    from ci_triage.temporal.contracts import (
        Capture,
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
        PullState,
        PullStateRequest,
        ReviewDecision,
        RunRef,
        VerifyRequest,
    )
    from ci_triage.temporal.workflow import (
        GITHUB_RETRY,
        HEARTBEAT_TIMEOUT,
        LOCAL_RETRY,
        MODEL_RETRY,
        NEVER_RETRY,
        _failure,
    )

#: A dispatch is not idempotent: each one GitHub accepts starts a Claude run.
#: So it is retried only a few times, where the SQLite engine retried on every
#: housekeeping poll.
DISPATCH_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=5),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(minutes=1),
    maximum_attempts=3,
    non_retryable_error_types=NEVER_RETRY,
)


def _attempts(history: list[dict]) -> list[Attempt]:
    return [
        Attempt(
            number=h["attempt"],
            outcome=h["outcome"],
            verdict=Verdict.model_validate(h["verdict"]) if h.get("verdict") else None,
            guard=h.get("guard"),
        )
        for h in history
    ]


@workflow.defn(name="delegation")
class DelegationWorkflow:
    def __init__(self) -> None:
        self._state: DelegationState | None = None
        self._req: DelegationRequest | None = None
        self._decision: ReviewDecision | None = None
        self._runs: list[FixRun] = []
        #: Runs already routed here: a redelivered webhook is judged once.
        self._seen: set[int] = set()
        self._pull_changed = False
        #: Who rejected the diagnosis this rests on ("" for nobody in time).
        self._diagnosis_rejected: str | None = None

    # -- what the outside world sees ---------------------------------------

    @workflow.query
    def state(self) -> DelegationState:
        assert self._state is not None
        return self._state

    @workflow.signal
    def fix_run(self, run: FixRun) -> None:
        """A run on the fix branch, or of the fix workflow, completed."""
        if run.run_id not in self._seen:
            self._seen.add(run.run_id)
            self._runs.append(run)

    @workflow.signal
    def diagnosis_rejected(self, reviewer: str) -> None:
        """The diagnosis this delegation rests on was rejected."""
        self._diagnosis_rejected = reviewer

    @workflow.signal
    def pull_changed(self) -> None:
        """The pull request was pushed to, closed or reopened."""
        self._pull_changed = True

    @workflow.update
    async def review(self, decision: ReviewDecision) -> DelegationState:
        """Approve or decline handing the fix to Claude. Approving also
        approves the diagnosis it rests on, as on the SQLite engine."""
        self._decision = decision
        await workflow.wait_condition(
            lambda: self._state is not None and self._state.status is not DelegationStatus.PROPOSED)
        assert self._state is not None
        return self._state

    @review.validator
    def _check_review(self, decision: ReviewDecision) -> None:
        s = self._state
        if s is None or s.status is not DelegationStatus.PROPOSED or self._decision is not None:
            status = s.status.value if s else "starting"
            raise ApplicationError(f"delegation is {status}, not proposed", type="conflict")

    # -- the delegation ----------------------------------------------------

    def _move(self, **changes: object) -> None:
        assert self._state is not None
        self._state = self._state.model_copy(update={**changes, "updated_at": workflow.now()})

    @property
    def _plan(self) -> FixPlan | None:
        assert self._state is not None
        return FixPlan.model_validate(self._state.plan) if self._state.plan else None

    @workflow.run
    async def run(self, req: DelegationRequest) -> DelegationState:
        self._req = req
        now = workflow.now()
        auto = req.mode == "auto"
        self._state = DelegationState(
            id=req.origin.run.id, temporal_id=req.workflow_id, repo=req.origin.ref.repo,
            pr_number=req.pull.number, origin_run=req.origin.run.id,
            workflow_id=req.origin.run.workflow_id or 0, failed_jobs=req.failed_jobs,
            head_branch=req.pull.head_ref, head_sha=req.pull.head_sha,
            base_branch=req.pull.base_ref, fix_branch=fix_branch(req.origin.run.id),
            command=req.command,
            status=DelegationStatus.APPROVED if auto else DelegationStatus.PROPOSED,
            max_attempts=req.max_attempts, created_at=now, updated_at=now,
            reviewed_by=AUTO_REVIEWER if auto else None, trail=req.trail,
            category=req.verdict.category.value,
        )
        try:
            await self._delegate(req)
        except ActivityError as err:
            # A step the delegation cannot go on without (the dispatch, above
            # all) failed past its retries. Close it, and say so on the PR
            # rather than leave the last note promising work nobody is doing.
            failure = _failure(err)
            assert self._state is not None
            reason = f"{self._state.step}: {failure}"
            self._move(status=DelegationStatus.GAVE_UP, error=str(failure),
                       closed_reason=reason, step="done")
            await self._note("gave up, over to you",
                             f"ci-triage could not go on ({reason}). The diagnosis above still "
                             "stands; this one needs a person.")
        assert self._state is not None
        return self._state

    async def _delegate(self, req: DelegationRequest) -> None:
        assert self._state is not None
        planned: PlanOutcome = await workflow.execute_activity(
            "plan_fix", req, result_type=PlanOutcome,
            start_to_close_timeout=timedelta(minutes=30), heartbeat_timeout=HEARTBEAT_TIMEOUT,
            schedule_to_close_timeout=timedelta(hours=24), retry_policy=MODEL_RETRY,
        )
        plan = planned.plan
        self._move(plan=plan.model_dump(mode="json") if plan is not None else None,
                   plan_checks=planned.checks)
        if plan is not None and not plan.feasible:
            # The planner read the code and found no fix within the rules. Say
            # what a person must do, and spend no Claude run finding that out.
            self._move(status=DelegationStatus.GAVE_UP, closed_reason=f"planner: {plan.blocker}",
                       step="done")
            await self._note(
                "no code fix, over to you",
                f"ci-triage read the code at `{req.pull.head_sha[:8]}` and found no fix it may "
                f"make within its rules, so nothing was handed to Claude.\n\n"
                f"**What a person must do:** {plan.blocker}")
            return
        self._move(brief=self._brief(attempt=1))

        if self._state.status is DelegationStatus.PROPOSED and not await self._approved(req):
            return

        while True:
            if await self._pull_moved_on():
                return
            await self._dispatch(req)
            entry = await self._follow(req)
            if entry is None:  # fixed, closed, superseded or stale: final
                return
            assert self._state is not None
            history = [*self._state.history, entry]
            if self._state.attempt < self._state.max_attempts:
                self._move(status=DelegationStatus.RETRY, history=history,
                           last_run_id=entry.get("run_id"),
                           brief=self._brief(attempt=self._state.attempt + 1, history=history))
                continue
            self._move(status=DelegationStatus.GAVE_UP, history=history,
                       last_run_id=entry.get("run_id"), closed_reason=entry["outcome"],
                       step="done")
            run_url = entry.get("html_url") or ""
            await self._note(
                "gave up, over to you",
                f"{self._state.max_attempts} attempt(s) did not fix it. The last one: "
                f"{entry['outcome']} ([run]({run_url})). The diagnosis above still stands; "
                "this one needs a person.")
            return

    def _brief(self, *, attempt: int, history: list[dict] | None = None) -> str:
        req, s = self._req, self._state
        assert req is not None and s is not None
        return render_brief(
            req.origin.run, req.verdict, branch=s.fix_branch, pr_number=s.pr_number,
            failing_command=req.command, files=req.files, attempt=attempt,
            max_attempts=s.max_attempts, previous=_attempts(history or []), plan=self._plan,
            trail=req.trail,
        )

    async def _approved(self, req: DelegationRequest) -> bool:
        """Wait for a person, closing early if the PR moves on. True once approved."""
        self._move(step="review", deadline=workflow.now() + req.proposal_deadline)
        while self._decision is None:
            assert self._state is not None and self._state.deadline is not None
            if self._diagnosis_rejected is not None:
                self._move(status=DelegationStatus.REJECTED, step="done",
                           reviewed_by=self._diagnosis_rejected or None,
                           closed_reason="the diagnosis was rejected")
                return False
            remaining = self._state.deadline - workflow.now()
            if remaining <= timedelta(0):
                self._move(status=DelegationStatus.STALE, step="done",
                           closed_reason="nobody approved it in time")
                return False
            try:
                await workflow.wait_condition(
                    lambda: self._decision is not None or self._pull_changed
                    or self._diagnosis_rejected is not None, timeout=remaining)
            except TimeoutError:
                continue
            if self._pull_changed and self._decision is None:
                self._pull_changed = False
                if await self._pull_moved_on():
                    return False
        d = self._decision
        if not d.approve:
            self._move(status=DelegationStatus.REJECTED, reviewed_by=d.reviewer, step="done",
                       closed_reason=d.note or f"rejected by {d.reviewer}")
            return False
        self._move(status=DelegationStatus.APPROVED, reviewed_by=d.reviewer)
        await self._vouch(d)
        return True

    async def _vouch(self, decision: ReviewDecision) -> None:
        """Approve the diagnosis this delegation rests on, when it still waits
        for review: one approval, not two."""
        parent = workflow.info().parent
        if parent is None:
            return
        try:
            await workflow.get_external_workflow_handle(parent.workflow_id).signal(
                "vouch", decision)
        except Exception as exc:  # the triage already finished: nothing to vouch for
            workflow.logger.info("could not vouch for %s: %s", parent.workflow_id, exc)

    async def _pull_moved_on(self) -> bool:
        """Close the delegation if its PR was closed or pushed past the commit
        it is fixing. True when it was closed."""
        req, s = self._req, self._state
        assert req is not None and s is not None
        dispatched = s.status is DelegationStatus.DISPATCHED
        try:
            ps: PullState = await workflow.execute_activity(
                "pull_state",
                PullStateRequest(on=req.origin.ref, pr=s.pr_number,
                                 fix_branch=s.fix_branch if dispatched else None),
                result_type=PullState,
                start_to_close_timeout=timedelta(minutes=1), heartbeat_timeout=HEARTBEAT_TIMEOUT,
                retry_policy=GITHUB_RETRY,
            )
        except ActivityError as err:
            # GitHub could not say. Carry on: the next event, or the
            # deadline, decides, as housekeeping's next poll would have.
            self._move(error=f"checking #{s.pr_number}: {_failure(err)}")
            return False
        if ps.state != "open":
            how = "merged" if ps.merged else "closed"
            self._move(status=DelegationStatus.CLOSED, step="done",
                       closed_reason=f"#{s.pr_number} was {how}")
            return True
        if ps.head_sha not in (s.head_sha, ps.fix_head):
            reason = (f"#{s.pr_number} moved on to {ps.head_sha[:8]}; the fix was for "
                      f"{s.head_sha[:8]}")
            self._move(status=DelegationStatus.SUPERSEDED, step="done", closed_reason=reason)
            if dispatched:
                await self._note("superseded", reason)
            return True
        return False

    async def _dispatch(self, req: DelegationRequest) -> None:
        s = self._state
        assert s is not None
        attempt = s.attempt + 1
        self._move(status=DelegationStatus.DISPATCHED, attempt=attempt, step="dispatch",
                   deadline=workflow.now() + req.deadline, error=None)
        await workflow.execute_activity(
            "dispatch_fix",
            DispatchRequest(on=req.origin.ref, payload={
                "fix_branch": s.fix_branch, "head_sha": s.head_sha, "brief": s.brief,
                "attempt": attempt, "delegation": s.id, "pr_number": s.pr_number,
            }),
            start_to_close_timeout=timedelta(minutes=1), heartbeat_timeout=HEARTBEAT_TIMEOUT,
            retry_policy=DISPATCH_RETRY,
        )
        self._move(step="waiting for Claude")
        await self._note(
            f"handed to Claude, attempt {attempt} of {s.max_attempts}",
            f"The diagnosis of this PR's failing run was handed to Claude, which will push a fix "
            f"to `{s.fix_branch}`. ci-triage will open it as a draft PR into `{s.head_branch}` "
            "and follow its CI.")

    async def _follow(self, req: DelegationRequest) -> dict | None:
        """Wait for this attempt's outcome. Returns the failed attempt's history
        entry, or None when the delegation reached a final state."""
        while True:
            s = self._state
            assert s is not None and s.deadline is not None
            remaining = s.deadline - workflow.now()
            if remaining <= timedelta(0):
                reason = f"no CI run to judge attempt {s.attempt} within {req.deadline}"
                self._move(status=DelegationStatus.STALE, step="done", closed_reason=reason)
                await self._note("stale", reason)
                return None
            try:
                await workflow.wait_condition(lambda: bool(self._runs) or self._pull_changed,
                                              timeout=remaining)
            except TimeoutError:
                continue
            if self._pull_changed:
                self._pull_changed = False
                if await self._pull_moved_on():
                    return None
            while self._runs:
                run = self._runs.pop(0)
                try:
                    done, entry = await self._judge(req, run)
                except ActivityError as err:
                    # This run could not be judged (GitHub, or a sandbox trial,
                    # failed past its retries). The SQLite engine fails that one
                    # follow-up and keeps the delegation; so does this: a later
                    # run, or the deadline, decides.
                    self._move(error=f"run {run.run_id}: {_failure(err)}")
                    continue
                if done:
                    return entry

    async def _judge(self, req: DelegationRequest, run: FixRun) -> tuple[bool, dict | None]:
        """One routed run. `(False, None)`: keep waiting. `(True, None)`: the
        delegation is final. `(True, entry)`: this attempt failed."""
        s = self._state
        assert s is not None
        if run.fix_workflow:
            if run.attempt is not None and run.attempt != s.attempt:
                return False, None  # a late run of an earlier attempt
            before = next((h["sha"] for h in reversed(s.history) if h.get("sha")), s.head_sha)
            done: FixWorkflowDone = await workflow.execute_activity(
                "fix_workflow_outcome",
                FixWorkflowRequest(on=req.origin.ref, run_id=run.run_id, fix_branch=s.fix_branch,
                                   before=before, attempt=s.attempt),
                result_type=FixWorkflowDone,
                start_to_close_timeout=timedelta(minutes=2), heartbeat_timeout=HEARTBEAT_TIMEOUT,
                retry_policy=GITHUB_RETRY,
            )
            if not done.pushed:
                assert done.entry is not None
                return True, done.entry
            self._move(step="waiting for CI")
            if s.fix_pr is None:
                number: int = await workflow.execute_activity(
                    "open_fix_pr",
                    FixPrRequest(
                        on=req.origin.ref, head=s.fix_branch, base=s.head_branch,
                        title=f"ci-triage: fix for #{s.pr_number}",
                        body=(
                            f"Claude's fix for the failing CI on #{s.pr_number}, from "
                            "ci-triage's diagnosis.\n\nci-triage follows this PR's CI and "
                            "reports it fixed only when the jobs that failed "
                            f"({', '.join(s.failed_jobs) or 'none recorded'}) pass, nothing "
                            f"else fails, and the diff guard passes. Merge it into "
                            f"`{s.head_branch}` if you accept it.\n\n{delegation_marker(s.id)}"
                        ),
                    ),
                    result_type=int,
                    start_to_close_timeout=timedelta(minutes=2),
                    heartbeat_timeout=HEARTBEAT_TIMEOUT, retry_policy=GITHUB_RETRY,
                )
                self._move(fix_pr=number)
            return False, None

        j: Judgement = await workflow.execute_activity(
            "judge_fix_run",
            JudgeRequest(
                on=req.origin.ref, run_id=run.run_id, workflow_id=s.workflow_id,
                judged=[h["sha"] for h in s.history if h.get("sha")], fix_branch=s.fix_branch,
                pr=s.pr_number, head_sha=s.head_sha, failed_jobs=s.failed_jobs,
                cited="\n".join(e.quote for e in req.verdict.evidence),
                category=s.category, command=s.command, setup=req.setup,
            ),
            result_type=Judgement,
            # Room for a sandbox trial of the patch, when there is a sandbox.
            start_to_close_timeout=timedelta(minutes=40), heartbeat_timeout=HEARTBEAT_TIMEOUT,
            retry_policy=GITHUB_RETRY,
        )
        if j.kind == "ignore":
            return False, None
        if j.kind == "closed":
            self._move(status=DelegationStatus.CLOSED, step="done", closed_reason=j.reason)
            return True, None
        if j.kind == "superseded":
            self._move(status=DelegationStatus.SUPERSEDED, step="done", closed_reason=j.reason)
            await self._note("superseded", j.reason)
            return True, None
        if j.kind == "fixed":
            self._move(status=DelegationStatus.FIXED, step="done", guard_result=j.guard,
                       last_run_id=run.run_id, closed_reason=j.reason)
            flags = "".join(f"\n- {f}" for f in j.flags)
            sandbox = f" (sandbox: {j.trial_note})" if j.trial_note else ""
            s = self._state
            assert s is not None
            where = f"draft PR #{s.fix_pr}" if s.fix_pr else "it"
            await self._note(
                "fix ready",
                f"[CI passed]({j.run.html_url}) on `{s.fix_branch}`: {j.reason}. The diff guard "
                f"passed{sandbox}.{chr(10) + 'For a reviewer:' + flags if flags else ''}\n\n"
                f"Review and merge {where} into `{s.head_branch}` if you accept it.")
            return True, None

        # Not fixed: by CI, or by the guard.
        entry: dict = {"attempt": s.attempt, "outcome": j.reason, "run_id": run.run_id,
                       "html_url": j.run.html_url, "sha": j.run.head_sha}
        if j.violations:
            entry["guard"] = j.violations
        self._move(guard_result=j.guard)
        if not j.ci_passed and j.run.conclusion in TRIAGE_CONCLUSIONS:
            verdict = await self._diagnose_fix_run(req, run)
            if verdict is not None:
                entry["verdict"] = verdict.model_dump(mode="json")
        return True, entry

    async def _diagnose_fix_run(self, req: DelegationRequest, run: FixRun) -> Verdict | None:
        """Why the fix's own CI failed, for the next attempt's brief. Only a
        verdict whose citations hold is passed on; any failure here leaves the
        next attempt with the outcome alone."""
        ref = RunRef(repo=req.origin.ref.repo, run_id=run.run_id, run_attempt=run.run_attempt,
                     html_url=run.html_url or req.origin.ref.html_url,
                     installation=req.origin.ref.installation)
        try:
            capture = await workflow.execute_activity(
                "capture", ref, result_type=Capture,
                start_to_close_timeout=timedelta(minutes=10), heartbeat_timeout=HEARTBEAT_TIMEOUT,
                retry_policy=GITHUB_RETRY,
            )
            diagnosis: Diagnosis = await workflow.execute_activity(
                "diagnose", DiagnoseRequest(capture=capture, model=req.model),
                result_type=Diagnosis,
                start_to_close_timeout=timedelta(minutes=60), heartbeat_timeout=HEARTBEAT_TIMEOUT,
                schedule_to_close_timeout=timedelta(hours=6), retry_policy=MODEL_RETRY,
            )
            citations: Citations = await workflow.execute_activity(
                "verify_citations",
                VerifyRequest(fixture=capture.fixture, verdict=diagnosis.verdict),
                result_type=Citations,
                start_to_close_timeout=timedelta(minutes=1), retry_policy=LOCAL_RETRY,
            )
        except ActivityError as err:
            workflow.logger.info("fix run %s not diagnosed: %s", run.run_id, _failure(err))
            return None
        return diagnosis.verdict if citations.ok else None

    async def _note(self, headline: str, detail: str) -> None:
        """Edit the delegation's PR comment, when posting is on. Never fails
        the delegation: a comment is a report, not a step."""
        req, s = self._req, self._state
        assert req is not None and s is not None
        if not req.post_comments:
            return
        body = render_note(delegation_marker(s.id), headline, detail, plan=self._plan,
                           fix_branch=s.fix_branch, fix_pr=s.fix_pr, attempt=s.attempt,
                           max_attempts=s.max_attempts)
        try:
            url: str = await workflow.execute_activity(
                "post_note", NoteRequest(on=req.origin.ref, pr=s.pr_number, body=body,
                                         marker=delegation_marker(s.id)),
                result_type=str,
                start_to_close_timeout=timedelta(minutes=2), heartbeat_timeout=HEARTBEAT_TIMEOUT,
                retry_policy=GITHUB_RETRY,
            )
        except ActivityError as err:
            workflow.logger.warning("%s: could not update its comment: %s", s.temporal_id,
                                    _failure(err))
            return
        self._move(comment_url=url)
