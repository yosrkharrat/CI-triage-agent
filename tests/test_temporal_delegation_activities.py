"""The delegation activities against the fake GitHub the SQLite engine's tests use.

The workflow tests stub these out; here they run for real, in Temporal's
activity test environment, so eligibility and the judgement of a fix are
checked on the Temporal path too, with the same rules as the SQLite one.
"""

from __future__ import annotations

import pytest

pytest.importorskip("temporalio")

from temporalio.testing import ActivityEnvironment
from test_delegation import (
    CHEAT,
    FIXTURE,
    PR,
    REPO,
    RUN,
    SHA,
    WORKFLOW,
    FakeGitHub,
    _jobs,
    _result,
)

from ci_triage.delegate import PullInfo, fix_branch
from ci_triage.github import load_fixture
from ci_triage.models import WorkflowRun
from ci_triage.service import Settings
from ci_triage.temporal.activities import Activities
from ci_triage.temporal.contracts import (
    Capture,
    DelegationRequest,
    FixWorkflowRequest,
    JudgeRequest,
    PullRef,
    RunRef,
    TargetRequest,
)

ORIGIN, _, _ = load_fixture(FIXTURE)
REF = RunRef(repo=REPO, run_id=ORIGIN.id, run_attempt=1, html_url="https://x", installation=1)
CAPTURE = Capture(ref=REF, fixture=str(FIXTURE), run=ORIGIN)
BRANCH = fix_branch(ORIGIN.id)


def rig(**kw) -> tuple[Activities, FakeGitHub]:  # type: ignore[no-untyped-def]
    gh = FakeGitHub(_result(**kw))
    return Activities(Settings(webhook_secret="s"), pipeline=gh), gh  # type: ignore[arg-type]


def run(fn, *args):  # type: ignore[no-untyped-def]
    import asyncio

    return asyncio.run(ActivityEnvironment().run(fn, *args))


def target(acts: Activities, mode: str = "auto"):  # type: ignore[no-untyped-def]
    v = _result().verdict
    return run(acts.delegation_target,
               TargetRequest(capture=CAPTURE, verdict=v, evidence_ok=True, mode=mode))


def test_an_eligible_regression_names_its_pull_request_and_what_failed() -> None:
    acts, _ = rig()
    t = target(acts)
    assert t.ok and t.pull is not None and (t.pull.number, t.pull.head_sha) == (PR, SHA)
    # This fixture fails in an action step, so there is no command; its diff names a file.
    assert t.failed_jobs and t.files == ["src-tauri/src/lib.rs"]


def test_a_fork_is_never_handed_to_claude() -> None:
    acts, gh = rig()
    gh.pulls_[PR] = PullInfo(PR, "open", "feature", SHA, "someone/fork", "main")
    t = target(acts)
    assert not t.ok and "fork" in t.reason


def test_a_fix_branch_that_already_exists_is_not_reused() -> None:
    acts, gh = rig()
    gh.branches[BRANCH] = "f" * 40
    t = target(acts)
    assert not t.ok and "already exists" in t.reason


def test_a_planner_that_fails_does_not_fail_the_delegation() -> None:
    acts, gh = rig()
    gh.planned = RuntimeError("model down")
    req = DelegationRequest(origin=CAPTURE, verdict=_result().verdict, failed_jobs=["b"],
                            pull=PullRef(number=PR, head_ref="feature", head_sha=SHA),
                            mode="auto", model="test")
    out = run(acts.plan_fix, req)
    assert out.plan is None and "the planner failed: RuntimeError: model down" in (out.dropped or "")
    # Recorded where the SQLite engine records it, and the dashboard reads it.
    assert out.checks is not None and out.checks["ok"] is False
    assert out.checks["dropped"] == out.dropped


def _ci_run(gh: FakeGitHub, run_id: int, head: str) -> None:
    gh.runs[run_id] = WorkflowRun.model_validate(
        {**RUN, "id": run_id, "head_branch": BRANCH, "head_sha": head, "conclusion": "success",
         "workflow_id": WORKFLOW})
    gh.branches[BRANCH] = head
    gh.jobs_[run_id] = _jobs()


def judge(acts: Activities, run_id: int, judged: list[str] | None = None):  # type: ignore[no-untyped-def]
    return run(acts.judge_fix_run, JudgeRequest(
        on=REF, run_id=run_id, workflow_id=WORKFLOW, judged=judged or [], fix_branch=BRANCH,
        pr=PR, head_sha=SHA, failed_jobs=sorted({j.name for j in _jobs()}),
        cited="error[E0425]", category="regression"))


def test_a_green_run_with_an_honest_diff_is_fixed() -> None:
    acts, gh = rig()
    _ci_run(gh, 900, "a" * 40)
    j = judge(acts, 900)
    assert j.kind == "fixed" and j.guard is not None and j.guard["ok"]


def test_a_green_run_that_skips_a_test_is_not_fixed() -> None:
    acts, gh = rig()
    _ci_run(gh, 901, "b" * 40)
    gh.diffs["b" * 40] = CHEAT
    j = judge(acts, 901)
    assert j.kind == "not_fixed" and j.ci_passed and j.violations


def test_a_commit_already_judged_is_ignored() -> None:
    acts, gh = rig()
    _ci_run(gh, 902, "c" * 40)
    assert judge(acts, 902, judged=["c" * 40]).kind == "ignore"


def test_a_fix_workflow_that_pushed_nothing_is_a_failed_attempt_in_claudes_words() -> None:
    acts, gh = rig()
    gh.said = "the failure needs a secret I cannot set"
    gh.runs[903] = WorkflowRun.model_validate(
        {**RUN, "id": 903, "event": "repository_dispatch", "conclusion": "success"})
    done = run(acts.fix_workflow_outcome, FixWorkflowRequest(
        on=REF, run_id=903, fix_branch=BRANCH, before=SHA, attempt=1))
    assert not done.pushed and done.entry is not None
    assert done.entry["outcome"].endswith("It said: the failure needs a secret I cannot set")


def test_the_target_carries_the_failing_jobs_setup(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from ci_triage.tools import TriageContext

    monkeypatch.setattr(TriageContext, "failing_setup", lambda self: "pip install pytest")
    acts, _ = rig()
    # The tracked fixture fails in an action step: no command, so no setup.
    assert target(acts).setup == ""
    monkeypatch.setattr(TriageContext, "failing_command", lambda self: "pytest")
    t = target(acts)
    assert (t.command, t.setup) == ("pytest", "pip install pytest")


def test_the_judgement_hands_the_setup_to_the_patch_trial() -> None:
    acts, gh = rig()
    _ci_run(gh, 904, "d" * 40)
    run(acts.judge_fix_run, JudgeRequest(
        on=REF, run_id=904, workflow_id=WORKFLOW, fix_branch=BRANCH, pr=PR, head_sha=SHA,
        failed_jobs=sorted({j.name for j in _jobs()}), cited="error[E0425]",
        category="regression", command="pytest", setup="pip install pytest"))
    assert gh.trial_setups == ["pip install pytest"]
