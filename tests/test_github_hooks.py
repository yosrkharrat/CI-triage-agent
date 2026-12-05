"""Reading a repo webhook's stored deliveries, for the catch-up after a sleep."""

from datetime import UTC, datetime

import httpx

from ci_triage.github import GitHubClient


def _client(handler) -> GitHubClient:
    client = GitHubClient("t")
    client._client = httpx.Client(base_url="https://api.github.com", transport=httpx.MockTransport(handler))
    return client


def test_find_hook_matches_on_config_url():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/repos/o/r/hooks"
        return httpx.Response(200, json=[
            {"id": 1, "config": {"url": "https://example.com/hook"}},
            {"id": 2, "config": {"url": "https://smee.io/abc"}},
        ])

    gh = _client(handler)
    assert gh.find_hook("o", "r", "https://smee.io/abc") == 2
    assert gh.find_hook("o", "r", "https://smee.io/other") is None


def _delivery(i: int, at: str) -> dict:
    return {"id": i, "guid": f"g{i}", "event": "workflow_run", "action": "completed",
            "delivered_at": at, "redelivery": False, "status_code": 200}


def test_list_deliveries_follows_pages_and_stops_at_the_cutoff():
    asked: list[str] = []
    page2 = "https://api.github.com/repos/o/r/hooks/7/deliveries?cursor=p2"
    page3 = "https://api.github.com/repos/o/r/hooks/7/deliveries?cursor=p3"

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url))
        cursor = request.url.params.get("cursor")
        if cursor is None:
            assert request.url.params["per_page"] == "100"
            return httpx.Response(
                200, headers={"Link": f'<{page2}>; rel="next"'},
                json=[_delivery(4, "2026-12-05T10:00:00Z"), _delivery(3, "2026-12-05T09:00:00Z")])
        if cursor == "p2":
            return httpx.Response(
                200, headers={"Link": f'<{page3}>; rel="next"'},
                json=[_delivery(2, "2026-12-05T08:00:00Z"), _delivery(1, "2026-12-03T08:00:00Z")])
        raise AssertionError("read past the cutoff")

    gh = _client(handler)
    got = gh.list_deliveries("o", "r", 7, since=datetime(2026, 12, 4, tzinfo=UTC))
    assert [d["id"] for d in got] == [4, 3, 2]
    assert len(asked) == 2


def test_get_delivery_returns_the_payload():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/repos/o/r/hooks/7/deliveries/42"
        return httpx.Response(200, json={"id": 42, "guid": "g", "request": {
            "headers": {}, "payload": {"action": "completed"}}})

    gh = _client(handler)
    assert gh.get_delivery("o", "r", 7, 42)["request"]["payload"]["action"] == "completed"
