"""`classify`: every raised exception becomes one typed `Failure`."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
import pytest
from pydantic_ai.exceptions import (
    ModelAPIError,
    ModelHTTPError,
    UnexpectedModelBehavior,
    UsageLimitExceeded,
)

from ci_triage.failures import DEFAULT_QUOTA_WAIT, Failure, FailureKind, TriageFailed, classify
from ci_triage.github import GitHubError, GitHubUnavailable, RateLimited

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)


def http(status: int, headers: dict[str, str] | None = None) -> ModelHTTPError:
    return ModelHTTPError(status, "m", body={"error": "x"}, headers=headers)


@pytest.mark.parametrize(
    ("exc", "kind"),
    [
        (http(429), FailureKind.QUOTA),
        (http(413), FailureKind.TOO_LARGE),
        (http(500), FailureKind.PROVIDER_DOWN),
        (http(503), FailureKind.PROVIDER_DOWN),
        (http(529), FailureKind.PROVIDER_DOWN),
        (http(408), FailureKind.PROVIDER_DOWN),
        (http(400), FailureKind.MODEL_REFUSED),
        (http(401), FailureKind.MODEL_REFUSED),
        (http(404), FailureKind.MODEL_REFUSED),
        # A connection refused or a read timeout: pydantic-ai raises the base
        # class with no status. This is the one the old checks missed.
        (ModelAPIError("m", "Connection error."), FailureKind.PROVIDER_DOWN),
        (UnexpectedModelBehavior("Exceeded maximum retries (5) for output validation"),
         FailureKind.BAD_OUTPUT),
        (UsageLimitExceeded("request_limit of 12"), FailureKind.OVER_BUDGET),
        (GitHubError("not found: /repos/a/b"), FailureKind.GITHUB_DENIED),
        (GitHubUnavailable("GET /x failed after 3 attempts"), FailureKind.GITHUB_DOWN),
        (httpx.ConnectError("refused"), FailureKind.GITHUB_DOWN),
        (ValueError("a bug"), FailureKind.BUG),
        (KeyError("also a bug"), FailureKind.BUG),
    ],
)
def test_each_exception_has_one_kind(exc: BaseException, kind: FailureKind) -> None:
    assert classify(exc, now=NOW).kind is kind


def test_only_what_resets_is_retryable() -> None:
    assert classify(http(429), now=NOW).retryable
    assert classify(http(503), now=NOW).retryable
    assert classify(ModelAPIError("m", "Connection error."), now=NOW).retryable
    # Waiting never makes a request smaller, a bad key valid, or a bug go away.
    assert not classify(http(413), now=NOW).retryable
    assert not classify(http(401), now=NOW).retryable
    assert not classify(ValueError("x"), now=NOW).retryable


def test_quota_waits_as_long_as_the_provider_says() -> None:
    assert classify(http(429, {"Retry-After": "42"}), now=NOW).retry_after == timedelta(seconds=42)
    date = "Sun, 29 Nov 2026 12:10:00 GMT"
    assert classify(http(429, {"retry-after": date}), now=NOW).retry_after == timedelta(minutes=10)


def test_quota_without_a_hint_waits_the_default() -> None:
    assert classify(http(429), now=NOW).retry_after == DEFAULT_QUOTA_WAIT
    assert classify(http(429, {"retry-after": "soon"}), now=NOW).retry_after == DEFAULT_QUOTA_WAIT


def test_github_rate_limit_waits_for_its_reset() -> None:
    f = classify(RateLimited("limited", NOW + timedelta(minutes=3)), now=NOW)
    assert f.kind is FailureKind.GITHUB_RATE_LIMITED
    assert f.retry_after == timedelta(minutes=3, seconds=5)


def test_github_status_errors_split_on_server_or_client() -> None:
    req = httpx.Request("GET", "https://api.github.com/x")
    down = httpx.HTTPStatusError("x", request=req, response=httpx.Response(502, request=req))
    denied = httpx.HTTPStatusError("x", request=req, response=httpx.Response(403, request=req))
    assert classify(down, now=NOW).kind is FailureKind.GITHUB_DOWN
    assert classify(denied, now=NOW).kind is FailureKind.GITHUB_DENIED


def test_an_already_classified_failure_passes_through() -> None:
    f = Failure(kind=FailureKind.TOO_LARGE, message="m")
    assert classify(TriageFailed(f), now=NOW) == f


def test_a_failure_survives_a_round_trip_as_json() -> None:
    f = classify(http(429, {"retry-after": "7"}), now=NOW)
    back = Failure.model_validate_json(f.model_dump_json())
    assert back == f and back.retryable
