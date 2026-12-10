"""Tests for the dashboard's API.

The live triage is streamed through a stub model, so what is pinned is the
wiring: the stream speaks the AI SDK's protocol, carries each tool call, ends
with the checks the model cannot make about itself, and leaves its answer in
the cache the eval reads.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import ci_triage.agent as agent_mod
from ci_triage.api import resolve_fixture
from ci_triage.service import Settings, create_app

FIXTURE = Path("fixtures/sweep__30005725094")
pytestmark = pytest.mark.skipif(not FIXTURE.exists(), reason="fixture not captured")
TOKEN = "t0ken"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


class _NoPipeline:
    def capture(self, record):  # pragma: no cover - the dashboard never queues
        raise AssertionError


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    settings = Settings(
        webhook_secret="s",
        db_path=tmp_path / "db.sqlite",
        capture_root=tmp_path / "runs",
        review_token=TOKEN,
    )
    return TestClient(create_app(settings, pipeline=_NoPipeline(), start_worker=False))  # type: ignore[arg-type]


def test_every_route_needs_the_token(client: TestClient):
    for path in ("/api/fixtures", f"/api/fixtures/{FIXTURE.name}", f"/api/fixtures/{FIXTURE.name}/logs"):
        assert client.get(path).status_code == 401
    assert client.post(f"/api/fixtures/{FIXTURE.name}/triage", json={}).status_code == 401


def test_a_url_cannot_reach_outside_the_fixture_roots(tmp_path: Path):
    from fastapi import HTTPException

    for bad in ("..", "../fixtures", "a/b", ".hidden", ""):
        with pytest.raises(HTTPException) as exc:
            resolve_fixture(bad, [Path("fixtures")])
        assert exc.value.status_code == 400
    with pytest.raises(HTTPException) as exc:
        resolve_fixture("nope", [Path("fixtures")])
    assert exc.value.status_code == 404


@pytest.fixture
def client_with_report(tmp_path: Path, monkeypatch) -> TestClient:
    import ci_triage.api as api

    score = {"fixture": FIXTURE.name, "predicted": "infra", "confidence": 0.9, "cited": 1,
             "verified": 1, "route": "auto_post"}  # fmt: skip
    (tmp_path / "eval-x.json").write_text(json.dumps({"model": "m:x", "scores": [score]}))
    monkeypatch.setattr(api, "REPORTS", tmp_path)
    settings = Settings(webhook_secret="s", db_path=tmp_path / "db.sqlite", review_token=TOKEN)
    return TestClient(create_app(settings, pipeline=_NoPipeline(), start_worker=False))  # type: ignore[arg-type]


def test_the_corpus_lists_with_last_scored_verdicts(client_with_report: TestClient):
    client = client_with_report
    rows = {r["name"]: r for r in client.get("/api/fixtures", headers=AUTH).json()}
    row = rows[FIXTURE.name]
    assert row["source"] == "corpus"
    assert row["failed_jobs"] >= 1
    assert row["verdicts"] == {
        "m:x": {"category": "infra", "confidence": 0.9, "cited": 1, "verified": 1, "route": "auto_post"}
    }


def test_the_tools_the_second_agent_calls_are_the_agents_own(client: TestClient):
    from ci_triage.tools import TriageContext

    ctx = TriageContext(FIXTURE)
    base = f"/api/fixtures/{FIXTURE.name}"
    assert client.get(f"{base}/logs", headers=AUTH).json()["text"] == ctx.get_logs()
    assert client.get(f"{base}/diff", headers=AUTH).json()["text"] == ctx.get_diff()
    assert client.get(f"{base}/history", headers=AUTH).json()["text"] == ctx.test_history()
    detail = client.get(base, headers=AUTH).json()
    assert detail["overview"] == ctx.overview()
    assert detail["head_sha"] == ctx.run.head_sha


def _events(body: str) -> list[dict]:
    return [
        json.loads(line.removeprefix("data: "))
        for line in body.splitlines()
        if line.startswith("data: {")
    ]


def test_a_live_triage_streams_tool_calls_then_the_checks(client: TestClient, tmp_path, monkeypatch):
    from pydantic_ai.models.test import TestModel

    monkeypatch.setattr(agent_mod, "CACHE_DIR", tmp_path / "cache")
    real = agent_mod.build_agent
    monkeypatch.setattr(agent_mod, "build_agent", lambda model=None, **kw: real(TestModel(), **kw))

    message = {"id": "m1", "role": "user", "parts": [{"type": "text", "text": "triage"}]}
    r = client.post(
        f"/api/fixtures/{FIXTURE.name}/triage",
        json={"trigger": "submit-message", "id": "chat", "messages": [message]},
        headers=AUTH,
    )
    assert r.status_code == 200
    events = _events(r.text)
    kinds = [e["type"] for e in events]
    tools = {e["toolName"] for e in events if e["type"] == "tool-input-available"}
    assert {"get_logs", "get_diff", "test_history"} <= tools
    [verdict] = [e for e in events if e["type"] == "data-verdict"]
    assert verdict["data"]["route"] in {"auto_post", "human_review"}
    assert len(verdict["data"]["checks"]) == len(verdict["data"]["verdict"]["evidence"])
    assert kinds.index("data-verdict") > max(i for i, k in enumerate(kinds) if k.startswith("tool-"))

    # Watched once, answered for good: `triage()` now finds it in the cache.
    result = agent_mod.triage(FIXTURE, model=verdict["data"]["model"])
    assert result.cached


def _http(status: int, code: str | None = None):
    from pydantic_ai.exceptions import ModelHTTPError

    body = {"error": {"message": "x", "code": code}} if code else {"error": {"message": "x"}}
    return ModelHTTPError(status, "m", body)


def _fails_on_request(exc, nth: int):
    """A stub model whose `nth` streamed request raises `exc`, mid-run: by then
    the browser has already been shown the first attempt's tool calls."""
    from contextlib import asynccontextmanager

    from pydantic_ai.models.test import TestModel
    from pydantic_ai.models.wrapper import WrapperModel

    class FailsOnce(WrapperModel):
        calls = 0

        @asynccontextmanager
        async def request_stream(self, *args, **kwargs):
            type(self).calls += 1
            if type(self).calls == nth:
                raise exc
            async with super().request_stream(*args, **kwargs) as stream:
                yield stream

    return FailsOnce(TestModel())


def _stream(client: TestClient, monkeypatch, tmp_path, model) -> list[dict]:
    monkeypatch.setattr(agent_mod, "CACHE_DIR", tmp_path / "cache")
    real = agent_mod.build_agent
    monkeypatch.setattr(agent_mod, "build_agent", lambda m=None, **kw: real(model, **kw))
    message = {"id": "m1", "role": "user", "parts": [{"type": "text", "text": "triage"}]}
    r = client.post(
        f"/api/fixtures/{FIXTURE.name}/triage",
        json={"trigger": "submit-message", "id": "chat", "messages": [message]},
        headers=AUTH,
    )
    assert r.status_code == 200
    return _events(r.text)


@pytest.mark.parametrize(
    "exc", [_http(413), _http(400, "tool_use_failed")], ids=["too-large", "tool-use-failed"]
)
def test_a_live_triage_restarts_on_a_failure_another_attempt_can_avoid(client: TestClient, tmp_path, monkeypatch, exc):
    """`triage()` already gives these a second attempt; the live view did not,
    so one bad roll of the model ended the run the reviewer was watching."""
    events = _stream(client, monkeypatch, tmp_path, _fails_on_request(exc, nth=2))
    kinds = [e["type"] for e in events]

    assert "error" not in kinds
    [restart] = [e for e in events if e["type"] == "data-triage_restart"]
    assert restart["data"]["attempt"] == 2
    assert restart["data"]["reason"]
    at = kinds.index("data-triage_restart")
    # The first attempt was on screen before it failed, and the second one
    # streams after the marker the dashboard clears the view at.
    assert any(k.startswith("tool-") for k in kinds[:at])
    assert any(k.startswith("tool-") for k in kinds[at:])
    [verdict] = [e for e in events if e["type"] == "data-verdict"]
    assert kinds.index("data-verdict") > at
    # Billed like `triage()`: the verdict cost every attempt it took, so more
    # than the same triage answered on the first try.
    from pydantic_ai.models.test import TestModel

    [clean] = [e for e in _stream(client, monkeypatch, tmp_path, TestModel()) if e["type"] == "data-verdict"]
    assert verdict["data"]["tokens"] > clean["data"]["tokens"]


def test_a_live_triage_does_not_retry_a_rate_limit(client: TestClient, tmp_path, monkeypatch):
    events = _stream(client, monkeypatch, tmp_path, _fails_on_request(_http(429), nth=2))
    kinds = [e["type"] for e in events]
    assert "data-triage_restart" not in kinds
    assert "error" in kinds
    assert "data-verdict" not in kinds


def test_a_queued_verdict_comes_back_with_each_citation_rechecked(client: TestClient):
    from ci_triage.models import Evidence, FailureCategory, Verdict
    from ci_triage.store import Status

    store = client.app.state.store  # type: ignore[attr-defined]
    invented = Evidence(job_name="j", log_path="2_build (ubuntu-22.04).txt", line_start=1, line_end=1,
                        quote="a line that is nowhere in this log", why="w")  # fmt: skip
    verdict = Verdict(category=FailureCategory.INFRA, confidence=0.9, summary="s", reasoning="r", evidence=[invented])
    rid = store.enqueue(repo="o/r", run_id=1, run_attempt=1, html_url="u")
    store.claim_next()
    store.finish(rid, Status.AWAITING_REVIEW, fixture=str(FIXTURE), verdict=verdict.model_dump(mode="json"),
                 evidence_ok=False)  # fmt: skip

    body = client.get(f"/api/runs/{rid}/verdict", headers=AUTH).json()
    assert body["evidence_ok"] is False
    assert [c["ok"] for c in body["checks"]] == [False]
    assert client.get("/api/runs/999/verdict", headers=AUTH).status_code == 404


def _verdict_citing(line_no: int, quote: str, *, fix: str | None = None, confidence: float = 0.95) -> dict:
    log = sorted((FIXTURE / "logs").iterdir())[0].name
    return {
        "category": "infra",
        "confidence": confidence,
        "summary": "The runner could not download its toolchain.",
        "reasoning": "The log shows the download failing.",
        "evidence": [
            {
                "job_name": "build",
                "log_path": log,
                "line_start": line_no,
                "line_end": line_no,
                "quote": quote,
                "why": "the failing step",
            }
        ],
        "suggested_fix": fix,
    }


def _a_real_line() -> tuple[int, str]:
    from ci_triage.logs import normalize

    log = sorted((FIXTURE / "logs").iterdir())[0]
    lines = normalize(log.read_text(encoding="utf-8", errors="replace"))
    n = next(i for i, line in enumerate(lines, 1) if len(line.strip()) > 20 and i > 10)
    return n, lines[n - 1].strip()


def test_a_checked_verdict_shows_each_quote_in_its_log(client: TestClient):
    n, quote = _a_real_line()
    body = {"verdict": _verdict_citing(n, quote, fix="Pin the toolchain.")}
    out = client.post(f"/api/fixtures/{FIXTURE.name}/check", json=body, headers=AUTH).json()

    assert out["evidence_ok"] is True
    [context] = out["context"]
    # Numbered like the citation, so the cited line is the one a page highlights.
    assert context["lines"][n - context["first_line"]].strip() == quote
    assert context["first_line"] < n < context["first_line"] + len(context["lines"]) - 1

    # The service holds a verdict that proposes a fix; the Action posts the
    # diagnosis without it, and the comment is the one it would post.
    assert out["route"] == "human_review"
    action = out["action"]
    assert action["posts"] is True and action["fix_withheld"] is True
    assert quote in action["comment"] and "Pin the toolchain." not in action["comment"]


def test_a_verdict_with_an_invented_quote_is_never_posted(client: TestClient):
    n, _ = _a_real_line()
    body = {"verdict": _verdict_citing(n, "this line was never in the log")}
    out = client.post(f"/api/fixtures/{FIXTURE.name}/check", json=body, headers=AUTH).json()

    assert out["evidence_ok"] is False
    assert out["action"]["posts"] is False and out["action"]["comment"] is None
    # The context is still there: it is how a reader sees what the log really says.
    assert out["context"][0]["lines"]


def test_checking_needs_a_verdict(client: TestClient):
    url = f"/api/fixtures/{FIXTURE.name}/check"
    assert client.post(url, json={"verdict": {"category": "nope"}}, headers=AUTH).status_code == 422
    assert client.post(url, json={}).status_code == 401


def test_a_verdict_can_come_from_another_engine(tmp_path: Path):
    """The Temporal intake keeps no run table; it hands the router a lookup."""
    from fastapi import FastAPI

    from ci_triage.api import dashboard_router

    line_no, quote = _a_real_line()
    verdict = _verdict_citing(line_no, quote)

    async def lookup(run: int):  # type: ignore[no-untyped-def]
        return (FIXTURE, verdict) if run == 42 else None

    api = FastAPI()
    api.include_router(dashboard_router(Settings(webhook_secret="s", review_token="t"),
                                        runs=lookup))
    client = TestClient(api)
    auth = {"Authorization": "Bearer t"}
    body = client.get("/api/runs/42/verdict", headers=auth).json()
    assert body["evidence_ok"] is True and [c["ok"] for c in body["checks"]] == [True]
    assert client.get("/api/runs/43/verdict", headers=auth).status_code == 404
