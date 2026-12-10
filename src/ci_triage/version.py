"""Which agent produced a result, as two short identifiers.

An eval report, a gate result and a trace each describe one version of the
agent, and nothing said which. A citation rate that drops between two sweeps
could come from the prompt, the code underneath it, or the model; the model
was recorded, the other two were not. ADR 0014.

* **prompt** hashes what the model is shown before it reads any log: the
  instructions, every tool's name, description and argument schema, the
  output schema, and the loop's limits. Edit any of those and it changes;
  edit a comment and it does not. It describes the offline agent, the one the
  eval scores; the sandbox's extra tool is left out, as `build_agent` leaves it
  out of that agent.
* **code** is the commit the running code came from. A deployed image has no
  `.git`, so it is given as `CI_TRIAGE_VERSION` at build time
  (`Dockerfile`, `deploy.yml`); a checkout asks git, and marks uncommitted
  changes under `src/ci_triage/` as `-dirty`.
"""

from __future__ import annotations

import functools
import hashlib
import json
import os
import subprocess
from pathlib import Path
from typing import Any

#: Set at image build time, where there is no git to ask.
ENV = "CI_TRIAGE_VERSION"


def prompt_surface() -> dict[str, Any]:
    """Everything `prompt_version` hashes, readable, for whoever wonders why it moved."""
    from pydantic_ai.models.test import TestModel

    from ci_triage import agent as a

    built = a.build_agent(TestModel())
    tools = [
        {"name": t.name, "description": t.description or "",
         "parameters": t.function_schema.json_schema}
        for toolset in built.toolsets
        for t in getattr(toolset, "tools", {}).values()
    ]
    return {
        "instructions": a.INSTRUCTIONS,
        "tools": sorted(tools, key=lambda t: t["name"]),
        "output_schema": a.Verdict.model_json_schema(),
        "limits": {"request_limit": a.REQUEST_LIMIT, "retries": a.RETRIES,
                   "max_repairs": a.MAX_REPAIRS},
    }


@functools.cache
def prompt_version() -> str:
    """12 hex characters identifying what the model is shown and allowed."""
    canonical = json.dumps(prompt_surface(), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()[:12]


@functools.cache
def code_version() -> str:
    """The commit this code came from, or "unknown" when nothing can say."""
    if given := os.environ.get(ENV, "").strip():
        return given
    here = str(Path(__file__).resolve().parent)

    def git(*args: str) -> str:
        return subprocess.run(["git", "-C", here, *args], capture_output=True, text=True,
                              timeout=5, check=True).stdout.strip()

    try:
        sha = git("rev-parse", "--short=12", "HEAD")
        dirty = git("status", "--porcelain", "--", ".")
    except (OSError, subprocess.SubprocessError):
        # No git, or not a checkout: a version stamp is a label, never a
        # reason for a triage or a sweep to fail.
        return "unknown"
    return f"{sha}-dirty" if dirty else sha


def versions() -> dict[str, str]:
    return {"prompt": prompt_version(), "code": code_version()}
