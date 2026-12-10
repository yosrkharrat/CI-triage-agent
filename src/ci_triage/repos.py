"""The repositories ci-triage watches.

Connecting one creates the repo webhook GitHub sends failed runs through (on
the owner's Mac, the smee.io channel the intake listens on), and remembers the
repo so the dashboard can list it. A webhook only reports what happens after it
exists, so a freshly connected repo can also catch up: its recent failed runs
are started as triages, keyed on the run attempt like any delivery, so one
already triaged is refused as a duplicate.

`run_summary` reads what a run was about (its pull request, branch, workflow
and failed jobs) from the capture the triage already wrote, so the dashboard
needs nothing more from GitHub to show it.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Protocol

from ci_triage.delegate import FIX_BRANCH
from ci_triage.models import HistoricalRun
from ci_triage.service import FIX_WORKFLOW

#: The events a connected repo's webhook sends: failed runs to triage, and
#: pull request changes a delegation follows.
EVENTS = ["workflow_run", "pull_request"]

_REPO = re.compile(r"^[\w.-]+/[\w.-]+$")


def run_summary(fixture: str | Path | None) -> dict | None:
    """What a captured run was about, or None before it is captured."""
    if not fixture:
        return None
    root = Path(fixture)
    try:
        run = json.loads((root / "run.json").read_text())
    except (OSError, ValueError):
        return None
    try:
        jobs = json.loads((root / "jobs.json").read_text()).get("jobs", [])
    except (OSError, ValueError):
        jobs = []
    commit = run.get("head_commit") or {}
    return {
        "title": run.get("display_title"),
        "workflow": run.get("name"),
        "branch": run.get("head_branch"),
        "sha": run.get("head_sha"),
        "event": run.get("event"),
        "actor": (run.get("triggering_actor") or run.get("actor") or {}).get("login"),
        "created_at": run.get("created_at"),
        "commit_message": commit.get("message"),
        "pull_requests": [p["number"] for p in run.get("pull_requests") or [] if "number" in p],
        "failed_jobs": [j["name"] for j in jobs
                        if j.get("conclusion") in {"failure", "timed_out", "startup_failure"}],
    }


class RepoStore:
    """The connected repos, in one JSON file beside the captures.

    A list a person grows a few times a year, read by one intake: a file is
    enough, and it survives a restart of the stack.
    """

    def __init__(self, path: Path) -> None:
        self.path = path

    def list(self) -> list[dict]:
        try:
            return json.loads(self.path.read_text())
        except (OSError, ValueError):
            return []

    def add(self, repo: str, *, hook_id: int) -> dict:
        rows = self.list()
        row = {"repo": repo, "hook_id": hook_id, "connected_at": datetime.now(UTC).isoformat()}
        for i, old in enumerate(rows):
            if old["repo"] == repo:
                rows[i] = row = {**row, "connected_at": old["connected_at"]}
                break
        else:
            rows.append(row)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(rows, indent=2))
        return row


class HookWriter(Protocol):
    def find_hook(self, owner: str, repo: str, url: str) -> int | None: ...
    def create_hook(self, owner: str, repo: str, url: str, secret: str,
                    events: list[str]) -> int: ...
    def list_failed_runs(self, owner: str, repo: str, *, limit: int = 10,
                         event: str | None = "pull_request",
                         since: datetime | None = None) -> list[HistoricalRun]: ...


def _split(repo: str) -> tuple[str, str]:
    if not _REPO.match(repo) or ".." in repo:
        raise ValueError(f"not an owner/name: {repo!r}")
    owner, name = repo.split("/", 1)
    return owner, name


def connect(gh: HookWriter, store: RepoStore, repo: str, *, hook_url: str,
            secret: str) -> dict:
    """Make sure `repo` sends its failed runs to `hook_url`, and remember it.

    A webhook already posting there is reused, so connecting twice is safe.
    """
    owner, name = _split(repo)
    hook_id = gh.find_hook(owner, name, hook_url)
    created = hook_id is None
    if hook_id is None:
        hook_id = gh.create_hook(owner, name, hook_url, secret, EVENTS)
    return {**store.add(repo, hook_id=hook_id), "created": created}


def _is_fix(run: HistoricalRun) -> bool:
    if run.head_branch and FIX_BRANCH.match(run.head_branch):
        return True
    return any((t or "").startswith(FIX_WORKFLOW) for t in (run.name, run.display_title))


def to_catch_up(gh: HookWriter, repo: str, *, hours: int, limit: int) -> list[HistoricalRun]:
    """The repo's failed runs of the last `hours`, newest first, that a
    webhook would have triaged: Claude's fix branches and the fix workflow are
    followed by their delegation, never triaged."""
    owner, name = _split(repo)
    since = datetime.now(UTC) - timedelta(hours=hours)
    runs = gh.list_failed_runs(owner, name, limit=100, event=None, since=since)
    picked = [r for r in runs if r.failed and r.created_at >= since and not _is_fix(r)]
    picked.sort(key=lambda r: r.created_at, reverse=True)
    return picked[:limit]
