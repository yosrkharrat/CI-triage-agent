"""What crosses the boundary between the triage workflow and its activities.

Every activity takes one model and returns one model, and they travel through
Temporal's pydantic data converter. So a step's input and output are validated
on both sides, stored in the workflow's history as JSON, and readable there
when something goes wrong months later. Nothing crosses as a bare dict.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import ClassVar

from pydantic import BaseModel, ConfigDict, Field

from ci_triage.failures import Failure
from ci_triage.models import Evidence, FixPlan, Route, Verdict, VerdictEdit, WorkflowRun
from ci_triage.store import DelegationStatus, Status

TASK_QUEUE = "ci-triage"


class RunRef(BaseModel):
    """One run attempt, as a webhook reports it. The workflow id is derived
    from it, which is what makes a duplicate delivery a no-op."""

    model_config = ConfigDict(frozen=True)

    repo: str = Field(pattern=r"^[\w.-]+/[\w.-]+$")
    run_id: int
    run_attempt: int = Field(ge=1)
    html_url: str
    installation: int | None = None
    delivery: str | None = None

    @property
    def owner_repo(self) -> tuple[str, str]:
        owner, name = self.repo.split("/", 1)
        return owner, name

    @property
    def workflow_id(self) -> str:
        # The natural key, not the delivery GUID: two envelopes about the same
        # run attempt are the same question.
        return f"triage/{self.repo}/{self.run_id}/{self.run_attempt}"


class Capture(BaseModel):
    """A run captured to storage. Keyed on the attempt and never overwritten,
    so the citation check reads the exact bytes the model was shown."""

    ref: RunRef
    fixture: str
    run: WorkflowRun


class DiagnoseRequest(BaseModel):
    capture: Capture
    model: str
    sandbox: bool = False


class Diagnosis(BaseModel):
    verdict: Verdict
    route: Route
    route_reason: str
    trail: list[str] = []
    cached: bool = False
    requests: int | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None


class CitationCheck(BaseModel):
    evidence: Evidence
    ok: bool
    reason: str


class Citations(BaseModel):
    checks: list[CitationCheck]

    @property
    def ok(self) -> bool:
        return all(c.ok for c in self.checks)


class VerifyRequest(BaseModel):
    fixture: str
    verdict: Verdict


class ReproduceRequest(BaseModel):
    capture: Capture
    command: str | None = None


class Reproduction(BaseModel):
    ran: bool
    reproduced: bool | None = None
    summary: str = ""


class PostRequest(BaseModel):
    ref: RunRef
    pulls: list[int]
    body: str
    marker: str


class Posted(BaseModel):
    urls: list[str]


class ReviewDecision(BaseModel):
    approve: bool
    #: Shown in the posted comment as an @-mention, so held to a login's shape.
    reviewer: str = Field(pattern=r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
    note: str | None = Field(default=None, max_length=2000)
    #: Approve with changed words: the "edit" decision (ADR 0004).
    edit: VerdictEdit | None = None


class TriageOptions(BaseModel):
    """Settings fixed when the workflow starts. Changing the service's
    configuration later does not change a run already in flight."""

    model: str
    post_comments: bool = False
    #: The agent may run commands in the sandbox while it diagnoses.
    sandbox: bool = False
    #: The verdict is checked by a reproduction in the sandbox, after it is
    #: given. Spends no model requests, unlike the agent's tool.
    reproduce: bool = False
    #: How long a verdict waits for a person before it is closed unreviewed.
    review_timeout: timedelta = timedelta(days=7)
    #: Hand an eligible fix to Claude: `off`, `review` (a person approves the
    #: hand-over) or `auto`. Defaults keep workflows started before delegation
    #: moved here on the path they were recorded on.
    delegate: str = "off"
    delegate_attempts: int = 2
    #: How long one attempt waits for Claude's push and the CI run after it.
    delegate_deadline: timedelta = timedelta(hours=2)
    #: How long a proposed delegation waits for a person.
    proposal_deadline: timedelta = timedelta(hours=24)


class RunState(BaseModel):
    """Where a run is. The workflow's query answer and its result."""

    ref: RunRef
    status: Status
    step: str = "queued"
    reason: str | None = None
    verdict: Verdict | None = None
    route: Route | None = None
    evidence_ok: bool | None = None
    checks: list[CitationCheck] = []
    reproduction: Reproduction | None = None
    trail: list[str] = []
    comment: str | None = None
    comment_url: str | None = None
    reviewed_by: str | None = None
    review_note: str | None = None
    #: A reviewer's change to the words; `verdict` stays the agent's own.
    review_edit: VerdictEdit | None = None
    failure: Failure | None = None
    updated_at: datetime | None = None
    #: Where the run was captured: what its citations are checked against.
    fixture: str | None = None
    #: The delegation workflow this run started, when it started one.
    delegation: str | None = None
    #: Why it started none, when delegation is on.
    delegation_reason: str | None = None

    FINAL: ClassVar[frozenset[Status]] = frozenset({
        Status.POSTED, Status.DRY_RUN, Status.NO_PR, Status.REJECTED, Status.FAILED,
    })

    @property
    def final(self) -> bool:
        return self.status in self.FINAL


# --------------------------------------------------------------------------
# Delegation: handing the fix to Claude, and following it through CI
# --------------------------------------------------------------------------


def delegation_workflow_id(repo: str, pr_number: int) -> str:
    """One delegation per pull request at a time, held by the server: a second
    start with this id fails while the first is running."""
    return f"delegation/{repo}/{pr_number}"


class PullRef(BaseModel):
    number: int
    head_ref: str
    head_sha: str
    base_ref: str | None = None


class TargetRequest(BaseModel):
    capture: Capture
    verdict: Verdict
    evidence_ok: bool
    mode: str


class Target(BaseModel):
    """Whether a verdict may be handed over, and what the hand-over needs."""

    ok: bool
    reason: str
    pull: PullRef | None = None
    failed_jobs: list[str] = []
    command: str | None = None
    #: The failing job's earlier `run:` steps, which a patch trial replays.
    setup: str = ""
    files: list[str] = []


class DelegationRequest(BaseModel):
    """Everything the delegation workflow starts from. Fixed at start."""

    origin: Capture
    verdict: Verdict
    trail: list[str] = []
    pull: PullRef
    failed_jobs: list[str]
    command: str | None = None
    setup: str = ""
    files: list[str] = []
    mode: str
    model: str
    post_comments: bool = False
    max_attempts: int = 2
    deadline: timedelta = timedelta(hours=2)
    proposal_deadline: timedelta = timedelta(hours=24)

    @property
    def workflow_id(self) -> str:
        return delegation_workflow_id(self.origin.ref.repo, self.pull.number)


class PlanOutcome(BaseModel):
    plan: FixPlan | None = None
    checks: dict | None = None
    dropped: str | None = None


class PullStateRequest(BaseModel):
    on: RunRef
    pr: int
    fix_branch: str | None = None


class PullState(BaseModel):
    state: str
    merged: bool = False
    head_sha: str
    fix_head: str | None = None


class DispatchRequest(BaseModel):
    on: RunRef
    payload: dict


class NoteRequest(BaseModel):
    on: RunRef
    pr: int
    body: str
    marker: str


class FixPrRequest(BaseModel):
    on: RunRef
    head: str
    base: str
    title: str
    body: str


class FixRun(BaseModel):
    """A completed run the intake routed to a delegation: CI on its fix branch,
    or the fix workflow's own run (`fix_workflow`)."""

    run_id: int
    run_attempt: int = 1
    html_url: str = ""
    fix_workflow: bool = False
    #: The attempt a fix workflow run was for, from its run name.
    attempt: int | None = None


class FixWorkflowRequest(BaseModel):
    on: RunRef
    run_id: int
    fix_branch: str
    before: str
    attempt: int


class FixWorkflowDone(BaseModel):
    pushed: bool
    head: str | None = None
    entry: dict | None = None


class JudgeRequest(BaseModel):
    on: RunRef
    run_id: int
    workflow_id: int
    judged: list[str] = []
    fix_branch: str
    pr: int
    head_sha: str
    failed_jobs: list[str]
    cited: str = ""
    category: str
    command: str | None = None
    setup: str = ""


class Judgement(BaseModel):
    kind: str
    reason: str
    ci_passed: bool = False
    guard: dict | None = None
    violations: list[str] = []
    flags: list[str] = []
    trial_note: str | None = None
    run: WorkflowRun


class DelegationState(BaseModel):
    """Where a delegation is: the workflow's query answer and its result.

    The field names are the SQLite engine's `Delegation` row's, so the
    dashboard reads either. `id` is the GitHub run id of the failure being
    fixed, which also names the fix branch.
    """

    id: int
    temporal_id: str
    repo: str
    pr_number: int
    origin_run: int
    workflow_id: int
    failed_jobs: list[str]
    head_branch: str
    head_sha: str
    base_branch: str | None = None
    fix_branch: str
    fix_pr: int | None = None
    command: str | None = None
    status: DelegationStatus
    step: str = "plan"
    attempt: int = 0
    max_attempts: int
    brief: str = ""
    history: list[dict] = []
    last_run_id: int | None = None
    guard_result: dict | None = None
    closed_reason: str | None = None
    error: str | None = None
    reviewed_by: str | None = None
    comment_url: str | None = None
    created_at: datetime
    updated_at: datetime
    deadline: datetime | None = None
    plan: dict | None = None
    plan_checks: dict | None = None
    trail: list[str] = []
    category: str = "regression"

    FINAL: ClassVar[frozenset[DelegationStatus]] = frozenset({
        DelegationStatus.FIXED, DelegationStatus.GAVE_UP, DelegationStatus.REJECTED,
        DelegationStatus.STALE, DelegationStatus.SUPERSEDED, DelegationStatus.CLOSED,
    })

    @property
    def final(self) -> bool:
        return self.status in self.FINAL
