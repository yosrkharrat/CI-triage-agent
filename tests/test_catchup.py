"""The catch-up: replay webhooks GitHub sent while the Mac was asleep."""

import json
import re
from datetime import UTC, datetime

import httpx
import pytest
from typer.testing import CliRunner

from ci_triage.catchup import catch_up
from ci_triage.github import GitHubError
from ci_triage.service import verify_signature

SINCE = datetime(2026, 12, 4, tzinfo=UTC)
HOOK = "https://smee.io/abc"


def _summary(i: int, guid: str, event: str = "workflow_run", action: str | None = "completed",
             at: str = "2026-12-05T10:00:00Z") -> dict:
    return {"id": i, "guid": guid, "event": event, "action": action, "delivered_at": at,
            "redelivery": False, "status_code": 200}


class FakeGitHub:
    def __init__(self, deliveries: list[dict], hook_id: int | None = 7):
        self.deliveries = deliveries
        self.hook_id = hook_id
        self.fetched: list[int] = []

    def find_hook(self, owner: str, repo: str, url: str) -> int | None:
        assert (owner, repo, url) == ("o", "r", HOOK)
        return self.hook_id

    def list_deliveries(self, owner: str, repo: str, hook_id: int, since: datetime) -> list[dict]:
        assert hook_id == 7 and since == SINCE
        return self.deliveries

    def get_delivery(self, owner: str, repo: str, hook_id: int, delivery_id: int) -> dict:
        self.fetched.append(delivery_id)
        guid = next(d["guid"] for d in self.deliveries if d["id"] == delivery_id)
        return {"id": delivery_id, "guid": guid,
                "request": {"payload": {"action": "completed", "marker": guid}}}


class Recorder:
    def __init__(self, answers: dict[str, httpx.Response] | None = None):
        self.calls: list[tuple[bytes, dict[str, str]]] = []
        self.answers = answers or {}

    def __call__(self, body: bytes, headers: dict[str, str]) -> httpx.Response:
        self.calls.append((body, headers))
        guid = headers["X-GitHub-Delivery"]
        return self.answers.get(guid, httpx.Response(200, json={"ok": True, "queued": f"triage/{guid}"}))


def test_replays_only_recent_completed_workflow_runs_once():
    gh = FakeGitHub([
        _summary(4, "A"),
        _summary(5, "A"),  # GitHub's redelivery of A shares its guid
        _summary(3, "B", action="requested"),
        _summary(2, "C", event="push", action=None),
    ])
    post = Recorder()
    report = catch_up(gh, "o/r", HOOK, "s3cret", SINCE, post)
    assert len(post.calls) == 1
    assert post.calls[0][1]["X-GitHub-Delivery"] == "A"
    assert report.replayed == ["A"]
    assert gh.fetched == [4]


def test_replayed_body_is_signed_with_the_secret():
    post = Recorder()
    catch_up(FakeGitHub([_summary(4, "A")]), "o/r", HOOK, "s3cret", SINCE, post)
    body, headers = post.calls[0]
    assert verify_signature("s3cret", body, headers["X-Hub-Signature-256"])
    assert headers["X-GitHub-Event"] == "workflow_run"
    assert headers["X-GitHub-Delivery"] == "A"
    assert json.loads(body)["marker"] == "A"


def test_sorts_intake_answers_into_the_report():
    gh = FakeGitHub([_summary(1, "Q"), _summary(2, "D"), _summary(3, "X"), _summary(4, "I")])
    post = Recorder({
        "D": httpx.Response(200, json={"ok": True, "duplicate": True}),
        "X": httpx.Response(401, json={"detail": "bad signature"}),
        "I": httpx.Response(200, json={"ok": True, "ignored": "conclusion 'success'"}),
    })
    report = catch_up(gh, "o/r", HOOK, "s3cret", SINCE, post)
    assert report.replayed == ["Q"]
    assert report.duplicate == ["D"]
    assert report.failed == ["X"]
    assert report.ignored == ["I"]


def test_an_unreachable_intake_is_a_failure_not_a_crash():
    def post(body: bytes, headers: dict[str, str]) -> httpx.Response:
        raise httpx.ConnectError("refused")

    report = catch_up(FakeGitHub([_summary(1, "A")]), "o/r", HOOK, "s3cret", SINCE, post)
    assert report.failed == ["A"]


def test_no_matching_hook_raises():
    with pytest.raises(GitHubError, match=re.escape(HOOK)):
        catch_up(FakeGitHub([], hook_id=None), "o/r", HOOK, "s3cret", SINCE, Recorder())


def test_catch_up_names_the_missing_permission(monkeypatch):
    from ci_triage import cli

    class NoAccess:
        def __init__(self, token: str):
            pass

        def find_hook(self, owner: str, repo: str, url: str) -> int | None:
            raise GitHubError("not found: /repos/o/r/hooks (private repo, or token lacks access?)")

    monkeypatch.setattr(cli, "load_dotenv", lambda *a, **k: False)
    monkeypatch.setattr(cli, "GitHubClient", NoAccess)
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "s3cret")
    result = CliRunner().invoke(cli.app, ["catch-up", "--repo", "o/r", "--hook-url", HOOK])
    assert result.exit_code == 1
    assert "Webhooks: read" in result.output


def test_one_unreadable_delivery_does_not_drop_the_rest():
    class Flaky(FakeGitHub):
        def get_delivery(self, owner, repo, hook_id, delivery_id):
            if delivery_id == 2:
                raise GitHubError("not found: /repos/o/r/hooks/7/deliveries/2")
            return super().get_delivery(owner, repo, hook_id, delivery_id)

    post = Recorder()
    report = catch_up(Flaky([_summary(1, "A"), _summary(2, "B"), _summary(3, "C")]),
                      "o/r", HOOK, "s3cret", SINCE, post)
    assert report.replayed == ["A", "C"]
    assert report.failed == ["B"]


def _cli(monkeypatch, client_factory):
    from ci_triage import cli

    monkeypatch.setattr(cli, "load_dotenv", lambda *a, **k: False)
    monkeypatch.setattr(cli, "GitHubClient", client_factory)
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "s3cret")
    return CliRunner().invoke(cli.app, ["catch-up", "--repo", "o/r", "--hook-url", HOOK])


def test_a_403_from_github_names_the_missing_permission(monkeypatch):
    from ci_triage.github import GitHubClient

    def real_client_answering_403(token: str) -> GitHubClient:
        client = GitHubClient(token)
        client._client = httpx.Client(
            base_url="https://api.github.com",
            transport=httpx.MockTransport(lambda r: httpx.Response(403, json={"message": "nope"})))
        return client

    result = _cli(monkeypatch, real_client_answering_403)
    assert result.exit_code == 1
    assert "Webhooks: read" in result.output


def test_github_unreachable_says_to_rerun_not_to_change_the_token(monkeypatch):
    from ci_triage.github import GitHubUnavailable

    class Offline:
        def __init__(self, token: str):
            pass

        def find_hook(self, owner, repo, url):
            raise GitHubUnavailable("GET /repos/o/r/hooks failed after 3 attempts: ConnectError")

    result = _cli(monkeypatch, Offline)
    assert result.exit_code == 1
    assert "Webhooks: read" not in result.output
    assert "ci-triage catch-up" in result.output


def test_no_matching_hook_points_at_the_url_not_the_token(monkeypatch):
    class NoHook:
        def __init__(self, token: str):
            pass

        def find_hook(self, owner, repo, url):
            return None

    result = _cli(monkeypatch, NoHook)
    assert result.exit_code == 1
    assert "Webhooks: read" not in result.output
    assert "CI_TRIAGE_SMEE_URL" in result.output
