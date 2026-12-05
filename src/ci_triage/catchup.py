"""Catch up on webhooks that arrived while the Mac was asleep.

Run on the owner's Mac, the service hears GitHub through a smee.io channel
(`infra/local/README.md`). smee keeps nothing for a client that is not
connected, yet it still answers GitHub with a 200, so GitHub records every
delivery as a success and its delivery status cannot say which ones were
missed. Asking GitHub to redeliver would also need write access to the hook.

So this reads the hook's stored deliveries instead, and replays each
`workflow_run.completed` payload straight to the local intake, signed with the
same secret GitHub uses. Whether a run was already triaged is the intake's to
say: its workflow id is the run attempt, and a second start is refused, so a
replay of a run already seen comes back as `duplicate` and changes nothing.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol

import httpx

from ci_triage.github import GitHubError


class HookReader(Protocol):
    def find_hook(self, owner: str, repo: str, url: str) -> int | None: ...
    def list_deliveries(self, owner: str, repo: str, hook_id: int, since: datetime) -> list[dict]: ...
    def get_delivery(self, owner: str, repo: str, hook_id: int, delivery_id: int) -> dict: ...


Post = Callable[[bytes, dict[str, str]], httpx.Response]


class NoHook(GitHubError):
    """No webhook on the repo posts to the URL given: a configuration mistake,
    not a missing permission."""


@dataclass
class CatchUpReport:
    """Delivery guids, by what the intake made of each replay."""

    replayed: list[str] = field(default_factory=list)
    duplicate: list[str] = field(default_factory=list)
    ignored: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)


def sign(secret: str, body: bytes) -> str:
    """The `X-Hub-Signature-256` GitHub would have sent with `body`."""
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def catch_up(gh: HookReader, repo: str, hook_url: str, secret: str, since: datetime,
             post: Post) -> CatchUpReport:
    """Replay every `workflow_run.completed` delivery since `since` to the intake."""
    owner, name = repo.split("/", 1)
    hook_id = gh.find_hook(owner, name, hook_url)
    if hook_id is None:
        raise NoHook(f"no webhook on {repo} points at {hook_url}")

    report = CatchUpReport()
    seen: set[str] = set()
    for summary in gh.list_deliveries(owner, name, hook_id, since):
        guid = summary["guid"]
        if summary.get("event") != "workflow_run" or summary.get("action") != "completed":
            continue
        if guid in seen:  # a redelivery carries the guid of the first attempt
            continue
        seen.add(guid)
        try:
            payload = gh.get_delivery(owner, name, hook_id, summary["id"])["request"]["payload"]
        except GitHubError:
            report.failed.append(guid)  # the next catch-up tries it again
            continue
        body = json.dumps(payload).encode()
        headers = {
            "Content-Type": "application/json",
            "X-GitHub-Event": "workflow_run",
            "X-GitHub-Delivery": guid,
            "X-Hub-Signature-256": sign(secret, body),
        }
        try:
            r = post(body, headers)
        except httpx.HTTPError:
            report.failed.append(guid)
            continue
        answer = r.json() if r.is_success else {}
        if not r.is_success:
            report.failed.append(guid)
        elif answer.get("duplicate"):
            report.duplicate.append(guid)
        elif "ignored" in answer:
            report.ignored.append(guid)
        else:
            report.replayed.append(guid)
    return report
