"""The Temporal intake: what it starts, what it refuses, and who may read."""

from __future__ import annotations

import hashlib
import hmac
import json
from pathlib import Path

import pytest

pytest.importorskip("temporalio")

from fastapi.testclient import TestClient
from temporalio.exceptions import WorkflowAlreadyStartedError
from temporalio.service import RPCError, RPCStatusCode

from ci_triage.service import Settings
from ci_triage.temporal.contracts import FixRun, RunRef, TriageOptions
from ci_triage.temporal.intake import create_app

FIXTURE = Path(__file__).resolve().parent.parent / "fixtures" / "sweep__30005725094"
SECRET, TOKEN = "s3cret", "t0ken"


class _Listed:
    def __init__(self, id: str, memo: dict) -> None:
        self.id, self._memo = id, memo

    async def memo(self) -> dict:
        return self._memo


class _Handle:
    def __init__(self, fake: FakeTemporal, id: str) -> None:
        self.fake, self.id = fake, id

    async def signal(self, name: str, arg: object = None) -> None:
        if self.id not in dict(self.fake.delegations):
            raise RPCError("workflow not found", RPCStatusCode.NOT_FOUND, b"")
        self.fake.signals.append((self.id, name, arg))


class FakeTemporal:
    """Stands in for `temporalio.client.Client`: records starts, refuses a
    second start of the same id as the server does, lists the running
    delegations it was given, and records the signals sent to them."""

    def __init__(self, delegations: list[tuple[str, dict]] | None = None) -> None:
        self.started: dict[str, tuple[RunRef, TriageOptions]] = {}
        self.delegations = delegations or []
        self.signals: list[tuple[str, str, object]] = []

    def get_workflow_handle(self, id: str) -> _Handle:
        return _Handle(self, id)

    async def start_workflow(self, name, *, args, id, task_queue, id_reuse_policy):  # type: ignore[no-untyped-def]
        assert name == "triage"
        if id in self.started:
            raise WorkflowAlreadyStartedError(id, "triage")
        self.started[id] = (args[0], args[1])

    def list_workflows(self, query, limit):  # type: ignore[no-untyped-def]
        listed = ([_Listed(i, m) for i, m in self.delegations]
                  if "'delegation'" in query else [])

        async def each():  # type: ignore[no-untyped-def]
            for wf in listed:
                yield wf

        return each()


def payload(**run) -> dict:  # type: ignore[no-untyped-def]
    r = json.loads((FIXTURE / "run.json").read_text())
    r.update(run)
    return {"action": "completed", "workflow_run": r, "installation": {"id": 42}}


def post(client: TestClient, body: dict, event: str = "workflow_run", secret: str = SECRET):  # type: ignore[no-untyped-def]
    raw = json.dumps(body).encode()
    sig = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return client.post("/webhook", content=raw,
                       headers={"X-GitHub-Event": event, "X-Hub-Signature-256": sig})


def app(token: str | None = TOKEN, post_comments: bool = True,  # type: ignore[no-untyped-def]
        delegations: list[tuple[str, dict]] | None = None, delegate: str = "off"):
    fake = FakeTemporal(delegations)
    settings = Settings(webhook_secret=SECRET, review_token=token, post_comments=post_comments,
                        model="groq:openai/gpt-oss-120b", delegate=delegate)
    return TestClient(create_app(settings, client=fake)), fake  # type: ignore[arg-type]


def test_a_failed_run_starts_one_workflow_keyed_on_its_attempt() -> None:
    client, fake = app()
    with client:
        r = post(client, payload())
    assert r.json()["queued"] == "triage/Agence-OOO/sweep/30005725094/1"
    ref, opts = fake.started["triage/Agence-OOO/sweep/30005725094/1"]
    assert (ref.run_id, ref.installation) == (30005725094, 42)
    assert opts.post_comments and opts.model == "groq:openai/gpt-oss-120b"


def test_a_redelivery_is_a_duplicate_not_a_second_workflow() -> None:
    client, fake = app()
    with client:
        post(client, payload())
        r = post(client, payload())
    assert r.json() == {"ok": True, "duplicate": True}
    assert len(fake.started) == 1


def test_a_rerun_is_a_new_attempt_and_a_new_workflow() -> None:
    client, fake = app()
    with client:
        post(client, payload())
        post(client, payload(run_attempt=2))
    assert len(fake.started) == 2


def test_a_bad_signature_starts_nothing() -> None:
    client, fake = app()
    with client:
        assert post(client, payload(), secret="wrong").status_code == 401
    assert fake.started == {}


@pytest.mark.parametrize("conclusion", ["success", "cancelled", "skipped"])
def test_only_failures_are_triaged(conclusion: str) -> None:
    client, fake = app()
    with client:
        assert "ignored" in post(client, payload(conclusion=conclusion)).json()
    assert fake.started == {}


def test_runs_need_the_token_once_one_is_set() -> None:
    client, _ = app()
    with client:
        assert client.get("/runs").status_code == 401
        assert client.get("/runs", headers={"Authorization": f"Bearer {TOKEN}"}).json() == []


def test_runs_stay_open_for_local_use_without_a_token() -> None:
    client, _ = app(token=None)
    with client:
        assert client.get("/runs").status_code == 200


REPO = "Agence-OOO/sweep"
WORKFLOW = 318871659
DELEGATION = ("delegation/Agence-OOO/sweep/7", {
    "repo": REPO, "fix_branch": "ci-triage/fix-123", "origin_run": 123, "workflow_id": WORKFLOW,
})


def test_delegation_settings_reach_the_workflow_it_starts() -> None:
    client, fake = app(delegate="review")
    with client:
        post(client, payload())
    _, opts = fake.started["triage/Agence-OOO/sweep/30005725094/1"]
    assert opts.delegate == "review" and opts.delegate_attempts == 2


def test_a_run_on_a_fix_branch_is_signalled_to_its_delegation_not_triaged() -> None:
    client, fake = app(delegations=[DELEGATION], delegate="auto")
    with client:
        r = post(client, payload(id=555, head_branch="ci-triage/fix-123", conclusion="success"))
    assert r.json()["follow_up"] == DELEGATION[0]
    assert not fake.started
    [(wf, name, run)] = fake.signals
    assert (wf, name) == (DELEGATION[0], "fix_run")
    assert isinstance(run, FixRun) and run.run_id == 555 and not run.fix_workflow


def test_a_fix_branch_with_no_running_delegation_is_ignored() -> None:
    client, fake = app(delegations=[], delegate="auto")
    with client:
        r = post(client, payload(head_branch="ci-triage/fix-123"))
    assert "no open delegation" in r.json()["ignored"]
    assert not fake.started and not fake.signals


def test_only_the_workflow_that_failed_is_followed_on_the_fix_branch() -> None:
    client, fake = app(delegations=[DELEGATION], delegate="auto")
    with client:
        r = post(client, payload(head_branch="ci-triage/fix-123", workflow_id=WORKFLOW + 1))
    assert "not the workflow" in r.json()["ignored"]
    assert not fake.signals


def test_the_fix_workflow_run_is_signalled_with_its_attempt() -> None:
    client, fake = app(delegations=[DELEGATION], delegate="auto")
    name = "ci-triage fix ci-triage/fix-123 attempt 2"
    with client:
        r = post(client, payload(id=777, event="repository_dispatch", head_branch="main",
                                 name=name, display_title=name, conclusion="success"))
    assert r.json()["fix_workflow"] == DELEGATION[0]
    [(_, name_, run)] = fake.signals
    assert name_ == "fix_run" and run.fix_workflow and run.attempt == 2  # type: ignore[union-attr]


def test_a_push_to_the_pull_request_wakes_its_delegation() -> None:
    client, fake = app(delegations=[DELEGATION], delegate="auto")
    event = {"action": "synchronize", "pull_request": {"number": 7},
             "repository": {"full_name": REPO}}
    with client:
        r = post(client, event, event="pull_request")
        opened = post(client, {**event, "action": "opened"}, event="pull_request")
        other = post(client, {**event, "pull_request": {"number": 8}}, event="pull_request")
    assert r.json()["signalled"] == DELEGATION[0]
    assert fake.signals == [(DELEGATION[0], "pull_changed", None)]
    assert "ignored" in opened.json() and "no delegation" in other.json()["ignored"]


def test_a_sandbox_reproduces_after_the_verdict_but_is_no_agent_tool():
    from ci_triage.temporal.intake import options

    gha = Settings(webhook_secret=SECRET, sandbox="gha")
    assert options(gha).reproduce is True
    assert options(gha).sandbox is False
    tool = Settings(webhook_secret=SECRET, sandbox="gha", sandbox_tool=True)
    assert options(tool).sandbox is True
    none = Settings(webhook_secret=SECRET)
    assert (options(none).reproduce, options(none).sandbox) == (False, False)


def test_the_agent_tool_setting_reads_from_the_environment(monkeypatch):
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", SECRET)
    monkeypatch.setenv("CI_TRIAGE_SANDBOX_TOOL", "1")
    assert Settings.from_env().sandbox_tool is True
    monkeypatch.delenv("CI_TRIAGE_SANDBOX_TOOL")
    assert Settings.from_env().sandbox_tool is False


# -- the dashboard's contract ------------------------------------------------

#: `RunRecord` in dashboard/lib/types.ts: what the review queue reads.
DASHBOARD_RUN = {"id", "repo", "run_id", "run_attempt", "html_url", "status", "attempts",
                 "received_at", "updated_at", "fixture", "verdict", "route", "reason",
                 "evidence_ok", "comment", "comment_url", "error", "reviewed_by", "reviewed_at",
                 "review_note", "kind", "delegation", "trail"}


def test_a_run_reads_as_the_dashboards_run_record() -> None:
    from datetime import UTC, datetime

    from ci_triage.store import Status
    from ci_triage.temporal.contracts import RunState
    from ci_triage.temporal.intake import run_record

    ref = RunRef(repo=REPO, run_id=555, run_attempt=2, html_url="https://x")
    state = RunState(ref=ref, status=Status.AWAITING_REVIEW, updated_at=datetime.now(UTC),
                     fixture="captures/x", delegation="delegation/o/r/7")
    row = run_record(state, workflow_id=ref.workflow_id, started=None, temporal_status="RUNNING")
    assert set(row) >= DASHBOARD_RUN
    assert (row["id"], row["status"], row["fixture"]) == (555, "awaiting_review", "captures/x")
    # The delegation is addressed by the failed run it fixes, as on /delegations.
    assert row["delegation"] == 555 and row["workflow_id"] == ref.workflow_id


def test_the_dashboards_api_is_served_by_this_engine_too() -> None:
    client, _ = app()
    with client:
        assert client.get("/api/fixtures").status_code == 401
        r = client.get("/api/fixtures", headers={"Authorization": f"Bearer {TOKEN}"})
    assert r.status_code == 200 and isinstance(r.json(), list)
