"""Every way a triage can fail, as one typed value.

The service used to recognise failures by poking at whatever was raised:
`isinstance(exc, ModelHTTPError) and exc.status_code == 429` in one place,
`status_code in {500, 502, ...}` in another, `RateLimited` from GitHub in a
third. Anything none of them recognised was a permanent failure. That is how a
connection refused from the model's host, which is a `ModelAPIError` with no
status code at all, failed a run for good after a few seconds of network
trouble (see `reports/chaos/`).

`classify` is now the one place a raised exception becomes a `Failure`, and
everything downstream decides on `Failure.kind` alone: whether to wait, how
long, and whether waiting can help at all. It is a pydantic model so it can
cross a process boundary intact: stored on a run, returned from a Temporal
activity, asserted on in a test.
"""

from __future__ import annotations

import email.utils
from datetime import UTC, datetime, timedelta
from enum import Enum

import httpx
from pydantic import BaseModel, Field


class FailureKind(str, Enum):
    # The model provider.
    QUOTA = "quota"
    """429: the token bucket is empty. It refills; wait for it."""
    PROVIDER_DOWN = "provider_down"
    """5xx, 529, a timeout or no connection at all. Passes in minutes."""
    TOO_LARGE = "too_large"
    """413: this request is bigger than the provider ever accepts. Waiting never
    fixes it; only a smaller conversation does."""
    BAD_OUTPUT = "bad_output"
    """The model kept answering in a shape the schema rejects."""
    OVER_BUDGET = "over_budget"
    """The run hit its own request limit."""
    MODEL_REFUSED = "model_refused"
    """A 4xx that is about the request: bad key, unknown model, bad parameters."""
    # GitHub.
    GITHUB_RATE_LIMITED = "github_rate_limited"
    GITHUB_DOWN = "github_down"
    GITHUB_DENIED = "github_denied"
    """404 or 403 that is not a rate limit: no access, or it is gone."""
    # Ours.
    BUG = "bug"
    """Anything not recognised. Not retried: a retry loop around a bug only
    spends quota on it."""


#: The kinds a later attempt can plausibly get past without anyone changing anything.
RETRYABLE = frozenset({
    FailureKind.QUOTA,
    FailureKind.PROVIDER_DOWN,
    FailureKind.GITHUB_RATE_LIMITED,
    FailureKind.GITHUB_DOWN,
})

#: How long to wait out an exhausted quota when the provider gives no hint.
#: Groq's daily cap is a rolling window, so half an hour usually buys something back.
DEFAULT_QUOTA_WAIT = timedelta(minutes=30)

_PROVIDER_DOWN_STATUS = frozenset({408, 500, 502, 503, 504, 520, 522, 524, 529})


class Failure(BaseModel):
    kind: FailureKind
    message: str = Field(max_length=2000)
    #: How long the source said to wait (`retry-after`, GitHub's reset time).
    #: None when it said nothing, and the caller's own backoff applies.
    retry_after: timedelta | None = None
    #: The exception type, for the logs. Never decided on.
    raised: str = ""

    @property
    def retryable(self) -> bool:
        return self.kind in RETRYABLE

    def __str__(self) -> str:
        wait = f", retry in {self.retry_after}" if self.retry_after else ""
        return f"{self.kind.value}: {self.message}{wait}"


class TriageFailed(Exception):
    """Raised with a `Failure` once an exception has been classified."""

    def __init__(self, failure: Failure):
        self.failure = failure
        super().__init__(str(failure))


def _retry_after(headers: dict[str, str] | None, now: datetime) -> timedelta | None:
    """`retry-after` as seconds or as an HTTP date; None when absent or unreadable."""
    value = (headers or {}).get("retry-after")
    if not value:
        return None
    try:
        return timedelta(seconds=max(float(value), 0.0))
    except ValueError:
        pass
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(when - now, timedelta(0))


def classify(exc: BaseException, *, now: datetime | None = None) -> Failure:
    """The one mapping from whatever was raised to what it means."""
    from pydantic_ai.exceptions import (
        ModelAPIError,
        ModelHTTPError,
        UnexpectedModelBehavior,
        UsageLimitExceeded,
    )

    from ci_triage.github import GitHubError, GitHubUnavailable, RateLimited

    now = now or datetime.now(UTC)
    raised = type(exc).__name__
    message = str(exc)[:2000]

    if isinstance(exc, TriageFailed):
        return exc.failure

    if isinstance(exc, ModelHTTPError):
        status = exc.status_code
        if status == 429:
            wait = _retry_after(exc.headers, now) or DEFAULT_QUOTA_WAIT
            return Failure(kind=FailureKind.QUOTA, message=message, retry_after=wait, raised=raised)
        if status == 413:
            return Failure(kind=FailureKind.TOO_LARGE, message=message, raised=raised)
        if status in _PROVIDER_DOWN_STATUS or status >= 500:
            return Failure(kind=FailureKind.PROVIDER_DOWN, message=message,
                           retry_after=_retry_after(exc.headers, now), raised=raised)
        return Failure(kind=FailureKind.MODEL_REFUSED, message=message, raised=raised)
    if isinstance(exc, ModelAPIError):
        # No status code: the request never got an answer. Connection refused,
        # reset, DNS, a read timeout: all of them mean "not reachable right now".
        return Failure(kind=FailureKind.PROVIDER_DOWN, message=message, raised=raised)
    if isinstance(exc, UsageLimitExceeded):
        return Failure(kind=FailureKind.OVER_BUDGET, message=message, raised=raised)
    if isinstance(exc, UnexpectedModelBehavior):
        return Failure(kind=FailureKind.BAD_OUTPUT, message=message, raised=raised)

    if isinstance(exc, RateLimited):
        return Failure(kind=FailureKind.GITHUB_RATE_LIMITED, message=message,
                       retry_after=max(exc.reset - now, timedelta(0)) + timedelta(seconds=5),
                       raised=raised)
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        kind = FailureKind.GITHUB_DOWN if status >= 500 else FailureKind.GITHUB_DENIED
        return Failure(kind=kind, message=message, raised=raised)
    if isinstance(exc, httpx.TransportError | GitHubUnavailable):
        return Failure(kind=FailureKind.GITHUB_DOWN, message=message, raised=raised)
    if isinstance(exc, GitHubError):
        return Failure(kind=FailureKind.GITHUB_DENIED, message=message, raised=raised)

    return Failure(kind=FailureKind.BUG, message=message, raised=raised)
