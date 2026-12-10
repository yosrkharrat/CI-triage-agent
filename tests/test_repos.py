"""Connected repositories: what a captured run was about, connecting a repo,
and catching up on the failures it had before it was connected."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ci_triage.models import HistoricalRun
from ci_triage.repos import RepoStore, connect, run_summary, to_catch_up

FIXTURE = Path(__file__).resolve().parent.parent / "fixtures" / "sweep__30005725094"


def test_a_capture_says_what_the_run_was_about() -> None:
    s = run_summary(FIXTURE)
    assert s is not None
    run = json.loads((FIXTURE / "run.json").read_text())
    assert s["title"] == run["display_title"]
    assert s["workflow"] == run["name"]
    assert s["branch"] == run["head_branch"]
    assert s["sha"] == run["head_sha"]
    assert s["pull_requests"] == [p["number"] for p in run["pull_requests"]]
    assert s["failed_jobs"] and all(isinstance(j, str) for j in s["failed_jobs"])


def test_no_capture_yet_is_no_summary(tmp_path: Path) -> None:
    assert run_summary(None) is None
    assert run_summary(tmp_path / "missing") is None


def test_the_store_remembers_each_repo_once(tmp_path: Path) -> None:
    store = RepoStore(tmp_path / "repos.json")
    assert store.list() == []
    store.add("me/one", hook_id=1)
    store.add("me/two", hook_id=2)
    store.add("me/one", hook_id=3)
    assert [(r["repo"], r["hook_id"]) for r in store.list()] == [("me/one", 3), ("me/two", 2)]
    # A second process reads what the first wrote.
    assert [r["repo"] for r in RepoStore(tmp_path / "repos.json").list()] == ["me/one", "me/two"]


class FakeGitHub:
    def __init__(self, hooks: dict[str, int] | None = None,
                 runs: list[HistoricalRun] | None = None) -> None:
        self.hooks = dict(hooks or {})
        self.created: list[tuple[str, str, str, list[str]]] = []
        self.runs = runs or []

    def find_hook(self, owner: str, repo: str, url: str) -> int | None:
        return self.hooks.get(f"{owner}/{repo} {url}")

    def create_hook(self, owner: str, repo: str, url: str, secret: str,
                    events: list[str]) -> int:
        self.created.append((f"{owner}/{repo}", url, secret, events))
        self.hooks[f"{owner}/{repo} {url}"] = 99
        return 99

    def list_failed_runs(self, owner: str, repo: str, *, limit: int = 10,
                         event: str | None = "pull_request",
                         since: datetime | None = None) -> list[HistoricalRun]:
        return [r for r in self.runs if since is None or r.created_at >= since][:limit]


def test_connecting_creates_the_webhook_for_failed_runs_and_pull_requests(tmp_path: Path) -> None:
    gh, store = FakeGitHub(), RepoStore(tmp_path / "repos.json")
    row = connect(gh, store, "me/app", hook_url="https://smee.io/x", secret="s")
    assert gh.created == [("me/app", "https://smee.io/x", "s", ["workflow_run", "pull_request"])]
    assert row["repo"] == "me/app" and row["hook_id"] == 99 and row["created"] is True
    assert [r["repo"] for r in store.list()] == ["me/app"]


def test_connecting_twice_reuses_the_webhook(tmp_path: Path) -> None:
    gh = FakeGitHub(hooks={"me/app https://smee.io/x": 7})
    row = connect(gh, RepoStore(tmp_path / "repos.json"), "me/app",
                  hook_url="https://smee.io/x", secret="s")
    assert gh.created == [] and row["hook_id"] == 7 and row["created"] is False


@pytest.mark.parametrize("bad", ["", "app", "me/app/x", "../etc", "me/a b"])
def test_only_owner_slash_name_can_be_connected(tmp_path: Path, bad: str) -> None:
    with pytest.raises(ValueError):
        connect(FakeGitHub(), RepoStore(tmp_path / "repos.json"), bad,
                hook_url="https://smee.io/x", secret="s")


def _run(id: int, hours_ago: float, *, branch: str = "feature", name: str = "CI",
         conclusion: str = "failure") -> HistoricalRun:
    return HistoricalRun(id=id, name=name, run_attempt=1, status="completed", conclusion=conclusion,
                         head_sha="abc", head_branch=branch,
                         created_at=datetime.now(UTC) - timedelta(hours=hours_ago),
                         html_url=f"https://github.com/me/app/actions/runs/{id}")


def test_catching_up_takes_recent_failures_newest_first_up_to_the_limit() -> None:
    gh = FakeGitHub(runs=[_run(3, 1), _run(2, 2), _run(1, 30)])
    picked = to_catch_up(gh, "me/app", hours=24, limit=5)
    assert [r.id for r in picked] == [3, 2]
    assert [r.id for r in to_catch_up(gh, "me/app", hours=24, limit=1)] == [3]


def test_catching_up_skips_claudes_fix_branches_and_the_fix_workflow() -> None:
    gh = FakeGitHub(runs=[_run(3, 1, branch="ci-triage/fix-123"),
                          _run(2, 1, name="ci-triage fix"), _run(1, 1)])
    assert [r.id for r in to_catch_up(gh, "me/app", hours=24, limit=5)] == [1]
