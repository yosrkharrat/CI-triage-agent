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
from ci_triage.models import Evidence, Route, Verdict, WorkflowRun
from ci_triage.store import Status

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
    failure: Failure | None = None
    updated_at: datetime | None = None

    FINAL: ClassVar[frozenset[Status]] = frozenset({
        Status.POSTED, Status.DRY_RUN, Status.NO_PR, Status.REJECTED, Status.FAILED,
    })

    @property
    def final(self) -> bool:
        return self.status in self.FINAL
