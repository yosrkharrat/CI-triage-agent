"""Every eval report and every trace says which agent produced it."""

from __future__ import annotations

import re
from datetime import UTC, datetime

import pytest

from ci_triage import agent, version
from ci_triage.eval import EvalReport
from ci_triage.gate import Baseline, judge


@pytest.fixture(autouse=True)
def _fresh():
    version.prompt_version.cache_clear()
    version.code_version.cache_clear()
    yield
    version.prompt_version.cache_clear()
    version.code_version.cache_clear()


def test_the_prompt_version_is_short_and_stable() -> None:
    first = version.prompt_version()
    version.prompt_version.cache_clear()
    assert re.fullmatch(r"[0-9a-f]{12}", first)
    assert version.prompt_version() == first


def test_editing_the_instructions_changes_the_prompt_version(monkeypatch) -> None:
    before = version.prompt_version()
    version.prompt_version.cache_clear()
    monkeypatch.setattr(agent, "INSTRUCTIONS", agent.INSTRUCTIONS + "\nOne more rule.")
    assert version.prompt_version() != before


def test_changing_the_loop_limits_changes_the_prompt_version(monkeypatch) -> None:
    before = version.prompt_version()
    version.prompt_version.cache_clear()
    monkeypatch.setattr(agent, "REQUEST_LIMIT", agent.REQUEST_LIMIT + 1)
    assert version.prompt_version() != before


def test_the_tools_the_model_is_shown_are_part_of_the_prompt() -> None:
    shown = version.prompt_surface()
    assert {t["name"] for t in shown["tools"]} == {"get_logs", "get_diff", "test_history"}
    assert all(t["description"] for t in shown["tools"])
    assert shown["output_schema"]["title"] == "Verdict"


def test_a_deployed_image_names_its_own_version(monkeypatch) -> None:
    monkeypatch.setenv("CI_TRIAGE_VERSION", "abc123def456")
    assert version.code_version() == "abc123def456"


def test_in_a_checkout_the_code_version_is_the_commit(monkeypatch) -> None:
    monkeypatch.delenv("CI_TRIAGE_VERSION", raising=False)
    assert re.fullmatch(r"[0-9a-f]{12}(-dirty)?|unknown", version.code_version())


def test_without_git_the_code_version_is_unknown_not_an_error(monkeypatch) -> None:
    monkeypatch.delenv("CI_TRIAGE_VERSION", raising=False)

    def no_git(*a, **k):
        raise FileNotFoundError("git")

    monkeypatch.setattr(version.subprocess, "run", no_git)
    assert version.code_version() == "unknown"


def _report(**kw) -> EvalReport:
    return EvalReport(model="m", max_lines=300, scores=(), started_at=datetime.now(UTC),
                      seconds=1.0, **kw)


def test_an_eval_report_records_the_agent_versions() -> None:
    data = _report(versions={"prompt": "aaaaaaaaaaaa", "code": "bbbbbbbbbbbb"}).to_dict()
    assert data["versions"] == {"prompt": "aaaaaaaaaaaa", "code": "bbbbbbbbbbbb"}


def test_the_gate_names_both_prompts_and_says_when_they_differ() -> None:
    base = Baseline(model="m", cited=48, verified=44, min_answered=1, prompt_version="aaaaaaaaaaaa")
    data = {
        "model": "m", "answered": 30, "stopped_early": None,
        "citations": {"cited": 48, "verified": 44},
        "routing": {"unsound_auto_posts": []},
        "versions": {"prompt": "cccccccccccc", "code": "dddddddddddd"},
    }
    result = judge(data, base)
    assert result.passed  # a new prompt is what the gate is there to judge, not a reason to fail
    out = result.render()
    assert "cccccccccccc" in out and "dddddddddddd" in out
    assert "aaaaaaaaaaaa" in out and "changed since the baseline" in out


def test_an_old_report_without_versions_is_still_judged() -> None:
    base = Baseline(model="m", cited=48, verified=44, min_answered=1)
    data = {"model": "m", "answered": 30, "stopped_early": None,
            "citations": {"cited": 48, "verified": 44}, "routing": {"unsound_auto_posts": []}}
    result = judge(data, base)
    assert result.passed
    assert "not recorded" in result.render()
