"""The GitHub Actions sandbox, against a fake GitHub."""

from __future__ import annotations

import io
import json
import re
import zipfile

import httpx
import pytest

from ci_triage.gha_sandbox import GitHubActionsSandbox
from ci_triage.sandbox import REPRO_SCRIPT, make_sandbox

API = "https://api.github.com"
SANDBOX = "o/sandbox"
TARGET = "https://github.com/a/b"
RUNS = f"/repos/{SANDBOX}/actions/workflows/reproduce.yml/runs"
BLOB = "https://blob.example/result.zip"


def _zip(result: dict) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("result.json", json.dumps(result))
    return buf.getvalue()


class FakeGitHub:
    def __init__(self, *, private: bool = False, appears_after: int = 0, finishes_after: int = 0,
                 never_appears: bool = False, never_finishes: bool = False,
                 artifact: dict | None = None, others: list[dict] | None = None):
        self.private = private
        self.appears_after = appears_after
        self.finishes_after = finishes_after
        self.never_appears = never_appears
        self.never_finishes = never_finishes
        self.artifact = artifact if artifact is not None else {
            "exit_code": 1, "timed_out": False, "output": "::ci-triage::setup-ok\nFAILED"}
        self.others = others or []
        self.dispatched: dict | None = None
        self.list_polls = 0
        self.run_polls = 0
        self.requests: list[httpx.Request] = []

    def _ours(self) -> dict:
        return {"id": 42, "display_title": f"reproduce {self.dispatched['inputs']['id']}"}

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.requests.append(req)
        path, method = req.url.path, req.method
        if req.url.host == "blob.example":
            return httpx.Response(200, content=_zip(self.artifact))
        if path == "/repos/a/b" and method == "GET":
            return httpx.Response(200, json={"private": self.private})
        if path.endswith("/dispatches") and method == "POST":
            self.dispatched = json.loads(req.content)
            return httpx.Response(204)
        if path == RUNS and method == "GET":
            self.list_polls += 1
            runs = list(self.others)
            if not self.never_appears and self.list_polls > self.appears_after:
                runs.append(self._ours())
            return httpx.Response(200, json={"workflow_runs": runs})
        if path == f"/repos/{SANDBOX}/actions/runs/42" and method == "GET":
            self.run_polls += 1
            done = not self.never_finishes and self.run_polls > self.finishes_after
            return httpx.Response(200, json={"status": "completed" if done else "in_progress",
                                             "conclusion": "success" if done else None})
        if path == f"/repos/{SANDBOX}/actions/runs/42/cancel" and method == "POST":
            return httpx.Response(202)
        if path == f"/repos/{SANDBOX}/actions/runs/42/artifacts":
            arts = [] if self.artifact == {} else [
                {"name": "result", "archive_download_url": f"{API}/repos/{SANDBOX}/actions/artifacts/9/zip"}]
            return httpx.Response(200, json={"artifacts": arts})
        if path == f"/repos/{SANDBOX}/actions/artifacts/9/zip":
            return httpx.Response(302, headers={"Location": BLOB})
        raise AssertionError(f"unexpected {method} {req.url}")


def _box(fake: FakeGitHub, **kw) -> GitHubActionsSandbox:
    opts = {"poll": 0.0, "find_timeout": 5.0, "timeout": 5.0, **kw}
    return GitHubActionsSandbox(repo=SANDBOX, token="tok",
                                http=httpx.Client(transport=httpx.MockTransport(fake)), **opts)


def test_dispatches_with_the_inputs_and_reads_the_result():
    fake = FakeGitHub(appears_after=1, finishes_after=2)
    r = _box(fake).run(TARGET, "abc123", "pytest -v", setup="pip install pytest")
    body = fake.dispatched
    assert body["ref"] == "main"
    inputs = body["inputs"]
    assert (inputs["repo_url"], inputs["sha"], inputs["command"], inputs["setup"]) == (
        TARGET, "abc123", "pytest -v", "pip install pytest")
    assert inputs["script"] == REPRO_SCRIPT
    assert inputs["patch_b64"] == ""
    assert re.fullmatch(r"[0-9a-f]{32}", inputs["id"])
    assert r.ran and not r.passed and r.exit_code == 1
    assert "FAILED" in r.output


def test_api_requests_carry_the_token():
    fake = FakeGitHub()
    _box(fake).run(TARGET, "abc", "pytest")
    api = [q for q in fake.requests if q.url.host == "api.github.com"]
    assert api and all(q.headers.get("authorization") == "Bearer tok" for q in api)


def test_picks_its_own_run_among_others():
    other = {"id": 7, "display_title": "reproduce " + "f" * 32}
    fake = FakeGitHub(appears_after=2, others=[other])
    r = _box(fake).run(TARGET, "abc", "pytest")
    assert r.exit_code == 1
    assert not any("/runs/7" in q.url.path for q in fake.requests)


def test_a_run_that_never_appears_is_a_dispatch_failure():
    r = _box(FakeGitHub(never_appears=True), find_timeout=0.2).run(TARGET, "abc", "pytest")
    assert r.setup_failed == "dispatch"
    assert not r.ran


def test_a_run_that_never_finishes_is_cancelled_and_timed_out():
    fake = FakeGitHub(never_finishes=True)
    r = _box(fake, timeout=0.2).run(TARGET, "abc", "pytest")
    assert r.timed_out
    assert any(q.method == "POST" and q.url.path.endswith("/runs/42/cancel") for q in fake.requests)


def test_a_run_without_the_artifact_is_a_runner_failure():
    r = _box(FakeGitHub(artifact={})).run(TARGET, "abc", "pytest")
    assert r.setup_failed == "runner"


def test_refuses_a_private_repo_without_dispatching():
    fake = FakeGitHub(private=True)
    r = _box(fake).run(TARGET, "abc", "pytest")
    assert r.setup_failed == "private-repo"
    assert fake.dispatched is None


def test_refuses_a_repo_that_is_not_on_github():
    fake = FakeGitHub()
    r = _box(fake).run("file:///tmp/x", "abc", "pytest")
    assert r.setup_failed == "private-repo"
    assert fake.dispatched is None


def test_refuses_a_patch_too_large_without_dispatching():
    fake = FakeGitHub()
    r = _box(fake).run(TARGET, "abc", "pytest", patch="x" * 40_000)
    assert r.setup_failed == "patch-too-large"
    assert fake.dispatched is None


def test_a_patch_travels_base64():
    import base64

    fake = FakeGitHub()
    r = _box(fake).run(TARGET, "abc", "pytest", patch="diff --git a b")
    assert base64.b64decode(fake.dispatched["inputs"]["patch_b64"]).decode() == "diff --git a b"
    assert r.patched


def test_the_artifact_download_does_not_carry_the_token():
    fake = FakeGitHub()
    _box(fake).run(TARGET, "abc", "pytest")
    [blob] = [q for q in fake.requests if q.url.host == "blob.example"]
    assert "authorization" not in blob.headers


def test_make_sandbox_gha(monkeypatch):
    monkeypatch.setenv("CI_TRIAGE_SANDBOX_REPO", SANDBOX)
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.delenv("CI_TRIAGE_SANDBOX_TOKEN", raising=False)
    assert make_sandbox("gha").describe() == f"gha:{SANDBOX}"
    monkeypatch.delenv("CI_TRIAGE_SANDBOX_REPO")
    with pytest.raises(RuntimeError, match="CI_TRIAGE_SANDBOX_REPO"):
        make_sandbox("gha")
