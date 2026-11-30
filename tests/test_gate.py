"""The regression gate fails on a real drop, and not on noise."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ci_triage.gate import BASELINE, Baseline, judge, load_baseline, wilson

BASE = Baseline(model="groq:openai/gpt-oss-120b", cited=48, verified=44, min_answered=28)


def report(verified: int, cited: int = 48, *, answered: int = 30, unsound: int = 0,
           stopped: str | None = None, model: str = BASE.model) -> dict:
    return {
        "model": model,
        "answered": answered,
        "stopped_early": stopped,
        "citations": {"cited": cited, "verified": verified},
        "routing": {"unsound_auto_posts": [f"f{i}" for i in range(unsound)]},
    }


def test_the_baseline_itself_passes() -> None:
    assert judge(report(44), BASE).passed


def test_a_drop_within_noise_passes() -> None:
    # 41/48 is 85%: lower, but not distinguishable from 92% at this sample size.
    assert judge(report(41), BASE).passed


def test_a_real_drop_fails() -> None:
    result = judge(report(40), BASE)
    assert not result.passed
    assert "significantly below" in result.reasons[0]


def test_an_invented_quote_on_an_auto_post_fails_however_good_the_rate() -> None:
    result = judge(report(48, unsound=1), BASE)
    assert not result.passed and "not in the log" in result.reasons[0]


def test_a_sweep_stopped_by_a_quota_fails_rather_than_passing_on_a_subset() -> None:
    assert not judge(report(44, stopped="429"), BASE).passed
    assert not judge(report(44, answered=10), BASE).passed


def test_a_report_for_another_model_is_not_judged_against_this_baseline() -> None:
    assert not judge(report(44, model="anthropic:claude-sonnet-5-5"), BASE).passed


def test_wilson_stays_inside_zero_and_one() -> None:
    assert wilson(0, 5)[0] == 0.0 and wilson(5, 5)[1] == 1.0
    lo, hi = wilson(44, 48)
    assert lo < 44 / 48 < hi


def test_the_committed_baseline_matches_the_report_it_cites() -> None:
    root = Path(__file__).resolve().parent.parent
    base = load_baseline(root / BASELINE, model="groq:openai/gpt-oss-120b")
    r = json.loads((root / "reports" / "eval-gpt-oss-120b.json").read_text())
    assert (base.cited, base.verified) == (r["citations"]["cited"], r["citations"]["verified"])


def test_an_unknown_model_has_no_baseline() -> None:
    root = Path(__file__).resolve().parent.parent
    with pytest.raises(KeyError):
        load_baseline(root / BASELINE, model="nope")
