"""The regression gate: fail the build when a change makes citations worse.

`ci-triage eval --json` scores the corpus; this compares that report with a
committed baseline (`regression/baseline.json`) and says pass or fail.

**What it fails on.**

1. *Citation rate significantly lower than the baseline.* Not "lower": with 48
   citations, one quote more or less moves the rate by two points, and a gate
   that fails on noise is a gate people learn to re-run. So the run fails only
   when the baseline rate lies above the 95% Wilson interval of the new rate.
   At the baseline's 92% (44 of 48), a sweep of 48 citations fails at 40
   verified (83%) or fewer.
   A real regression of that size is what the gate exists for.
2. *Any auto-post resting on an invented quote.* The service refuses these, so
   they never reach a PR, but the eval counts them as a liability and a change
   that produces one should be looked at before it merges. Hard fail, no
   tolerance.
3. *Too little coverage to judge.* A sweep stopped by a quota, or one that
   answered fewer fixtures than the baseline asks for, has not shown anything
   either way. It fails rather than passing on a subset.

**What it costs.** The verdict cache is keyed on a hash of every input the
model sees (prompt, reduced logs, diff, history, model name). CI restores that
cache, so a PR that changes none of those inputs re-scores every verdict for
free, and one that does pays for exactly the fixtures whose inputs changed.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

from pydantic import BaseModel, Field

BASELINE = Path("regression/baseline.json")


class Baseline(BaseModel):
    """The numbers a change is compared against, for one model."""

    model: str
    cited: int = Field(ge=1)
    verified: int = Field(ge=0)
    #: Fewest answered fixtures a sweep needs before it can pass.
    min_answered: int = Field(ge=1)
    #: Where the numbers came from, for whoever reads a failure.
    source: str = ""
    #: `version.prompt_version()` of the agent the numbers were measured on
    #: (ADR 0014). Informational: a changed prompt is what the gate exists to
    #: judge, so it is named in the result and never a reason to fail. Absent
    #: from baselines recorded before versions were.
    prompt_version: str | None = None

    @property
    def rate(self) -> float:
        return self.verified / self.cited


class GateResult(BaseModel):
    passed: bool
    reasons: list[str]
    rate: float | None
    interval: tuple[float, float] | None
    baseline_rate: float
    answered: int
    cited: int
    verified: int
    unsound_auto_posts: int
    #: The report's `{"prompt", "code"}`, empty for a report written before them.
    versions: dict[str, str] = {}
    baseline_prompt: str | None = None

    def render(self) -> str:
        head = "PASS" if self.passed else "FAIL"
        lo, hi = self.interval or (math.nan, math.nan)
        rate = f"{self.rate:.0%}" if self.rate is not None else "n/a"
        lines = [
            f"regression gate: {head}",
            f"  citations verified: {self.verified}/{self.cited} = {rate} "
            f"(95% interval {lo:.0%} to {hi:.0%}); baseline {self.baseline_rate:.0%}",
            f"  fixtures answered: {self.answered}",
            f"  auto-posts resting on an invented quote: {self.unsound_auto_posts}",
            f"  agent: {self._agent()}",
        ]
        lines += [f"  - {r}" for r in self.reasons]
        return "\n".join(lines)

    def _agent(self) -> str:
        prompt = self.versions.get("prompt")
        code = self.versions.get("code")
        if not prompt:
            return "versions not recorded in this report"
        said = f"prompt {prompt}, code {code or 'unknown'}"
        if not self.baseline_prompt:
            return f"{said}; baseline prompt not recorded"
        if self.baseline_prompt == prompt:
            return f"{said}; same prompt as the baseline"
        return f"{said}; prompt changed since the baseline ({self.baseline_prompt})"


def wilson(successes: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """The Wilson score interval: honest at small n and near 0 or 1, where the
    normal approximation gives bounds outside [0, 1]."""
    if n == 0:
        return (0.0, 1.0)
    p = successes / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return (max(0.0, centre - half), min(1.0, centre + half))


def judge(report: dict, baseline: Baseline) -> GateResult:
    """Pass or fail one eval report against the baseline."""
    cites = report.get("citations") or {}
    cited, verified = int(cites.get("cited") or 0), int(cites.get("verified") or 0)
    answered = int(report.get("answered") or 0)
    unsound = len((report.get("routing") or {}).get("unsound_auto_posts") or [])
    reasons: list[str] = []

    if report.get("model") and report["model"] != baseline.model:
        reasons.append(f"report is for {report['model']}, baseline for {baseline.model}: "
                       "record a baseline for this model before gating on it")
    if report.get("stopped_early"):
        reasons.append(f"the sweep stopped early ({str(report['stopped_early'])[:120]}); "
                       "a subset proves nothing either way")
    if answered < baseline.min_answered:
        reasons.append(f"only {answered} fixtures answered; the gate needs "
                       f"{baseline.min_answered}")
    if unsound:
        reasons.append(f"{unsound} confident verdict(s) rest on a quote not in the log")

    rate = verified / cited if cited else None
    interval = wilson(verified, cited) if cited else None
    if interval is not None and interval[1] < baseline.rate:
        reasons.append(
            f"citation rate {rate:.0%} is significantly below the baseline's "
            f"{baseline.rate:.0%} (its 95% interval tops out at {interval[1]:.0%})")
    if not cited:
        reasons.append("no citations to score")

    return GateResult(
        passed=not reasons, reasons=reasons, rate=rate, interval=interval,
        baseline_rate=baseline.rate, answered=answered, cited=cited, verified=verified,
        unsound_auto_posts=unsound,
        versions={k: str(v) for k, v in (report.get("versions") or {}).items()},
        baseline_prompt=baseline.prompt_version,
    )


def load_baseline(path: Path = BASELINE, *, model: str) -> Baseline:
    entries = json.loads(path.read_text())
    for entry in entries:
        if entry["model"] == model:
            return Baseline.model_validate(entry)
    known = ", ".join(e["model"] for e in entries)
    raise KeyError(f"no baseline for {model} in {path} (have: {known})")
