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

from ci_triage.service import Settings
from ci_triage.temporal.contracts import RunRef, TriageOptions
from ci_triage.temporal.intake import create_app

FIXTURE = Path(__file__).resolve().parent.parent / "fixtures" / "sweep__30005725094"
SECRET, TOKEN = "s3cret", "t0ken"


class FakeTemporal:
    """Stands in for `temporalio.client.Client`: records starts, refuses a
    second start of the same id as the server does."""

    def __init__(self) -> None:
        self.started: dict[str, tuple[RunRef, TriageOptions]] = {}

    async def start_workflow(self, name, *, args, id, task_queue, id_reuse_policy):  # type: ignore[no-untyped-def]
        assert name == "triage"
        if id in self.started:
            raise WorkflowAlreadyStartedError(id, "triage")
        self.started[id] = (args[0], args[1])

    def list_workflows(self, query, limit):  # type: ignore[no-untyped-def]
        async def none():  # type: ignore[no-untyped-def]
            return
            yield

        return none()


def payload(**run) -> dict:  # type: ignore[no-untyped-def]
    r = json.loads((FIXTURE / "run.json").read_text())
    r.update(run)
    return {"action": "completed", "workflow_run": r, "installation": {"id": 42}}


def post(client: TestClient, body: dict, event: str = "workflow_run", secret: str = SECRET):  # type: ignore[no-untyped-def]
    raw = json.dumps(body).encode()
    sig = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return client.post("/webhook", content=raw,
                       headers={"X-GitHub-Event": event, "X-Hub-Signature-256": sig})


def app(token: str | None = TOKEN, post_comments: bool = True):  # type: ignore[no-untyped-def]
    fake = FakeTemporal()
    settings = Settings(webhook_secret=SECRET, review_token=token, post_comments=post_comments,
                        model="groq:openai/gpt-oss-120b")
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


def test_delegation_is_refused_rather_than_silently_dropped() -> None:
    settings = Settings(webhook_secret=SECRET, delegate="review")
    with pytest.raises(RuntimeError, match="SQLite engine"):
        create_app(settings, client=FakeTemporal())  # type: ignore[arg-type]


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
