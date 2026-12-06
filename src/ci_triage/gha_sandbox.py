"""The sandbox as a GitHub Actions job, in a repository of its own.

On the owner's Mac (ADR 0012) there is no isolated place to run a stranger's
code: the Mac holds the GitHub token and the model key. So a reproduction runs
as one `workflow_dispatch` run of `reproduce.yml` (`sandbox/github/`) in a
separate public repository that holds no secrets, with a job token that can do
nothing (`permissions: {}`). What it could steal does not exist there.

The worker dispatches the run with its inputs and a fresh id, finds the run
again by its `run-name` (`reproduce <id>`), waits for it, and reads how it
ended from the `result` artifact the job uploads. Only public repositories can
be reproduced: cloning a private one would need a token in the job.

Every way this can go wrong short of the command itself running is reported as
a setup failure, never as a reproduction: a private target, a patch too large
for the dispatch inputs, a run that never appears (`dispatch`), GitHub failing
to answer five times in a row (`github-api`), a run that
ended without its result (`runner`). A run that does not finish in time is
cancelled and reported as timed out.
"""

from __future__ import annotations

import base64
import contextlib
import io
import json
import os
import re
import time
import uuid
import zipfile
from dataclasses import dataclass, field

import httpx

from ci_triage.sandbox import REPRO_SCRIPT, SETUP_FAILED, Reproduction, _result

API = "https://api.github.com"
#: `workflow_dispatch` inputs share a 65,535-character budget with the script,
#: the command and the setup; the patch gets most of it.
PATCH_B64_LIMIT = 48_000
#: The job clips its output to 60,000 characters; anything much larger than
#: that was not written by the job's own step.
MAX_ARTIFACT_BYTES = 1_000_000
MAX_RESULT_BYTES = 256 * 1024
#: Failed API calls in a row before a poll gives up.
API_ERRORS_IN_A_ROW = 5
_PUBLIC_GITHUB = re.compile(r"^https://github\.com/([\w.-]+)/([\w.-]+?)(?:\.git)?/?$")


class _ApiError(Exception):
    """GitHub kept failing to answer a call the sandbox needs."""


@dataclass
class GitHubActionsSandbox:
    """Run a reproduction as one run of `reproduce.yml` in `repo`."""

    #: The sandbox repository, `owner/name`.
    repo: str
    token: str
    workflow: str = "reproduce.yml"
    ref: str = "main"
    #: Seconds between polls.
    poll: float = 10.0
    #: How long a dispatched run may take to appear.
    find_timeout: float = 120.0
    #: How long a run may take, queueing included, before it is cancelled.
    timeout: float = 25 * 60
    http: httpx.Client = field(default_factory=lambda: httpx.Client(timeout=30), repr=False)

    @classmethod
    def from_env(cls) -> GitHubActionsSandbox:
        repo = os.environ.get("CI_TRIAGE_SANDBOX_REPO", "")
        token = os.environ.get("CI_TRIAGE_SANDBOX_TOKEN") or os.environ.get("GITHUB_TOKEN", "")
        if not repo:
            raise RuntimeError("CI_TRIAGE_SANDBOX=gha needs CI_TRIAGE_SANDBOX_REPO (owner/name)")
        if not token:
            raise RuntimeError("CI_TRIAGE_SANDBOX=gha needs CI_TRIAGE_SANDBOX_TOKEN or GITHUB_TOKEN")
        return cls(repo=repo, token=token)

    def describe(self) -> str:
        return f"gha:{self.repo}"

    def _api(self, method: str, path: str, **kw: object) -> httpx.Response:
        # The token goes on API calls only, never on a redirect to storage.
        headers = {"Authorization": f"Bearer {self.token}",
                   "Accept": "application/vnd.github+json",
                   "X-GitHub-Api-Version": "2022-11-28"}
        return self.http.request(method, f"{API}{path}", headers=headers, **kw)  # type: ignore[arg-type]

    def run(self, repo_url: str, sha: str, command: str, patch: str | None = None,
            setup: str = "") -> Reproduction:
        started = time.monotonic()
        patched = patch is not None

        def failed(step: str, detail: str = "") -> Reproduction:
            return _result(command, sha, patched, None, False, started,
                           f"{SETUP_FAILED}{step}\n{detail}".rstrip())

        if not self._public(repo_url):
            return failed("private-repo", f"{repo_url} is not a public GitHub repository")
        patch_b64 = base64.b64encode(patch.encode()).decode() if patch else ""
        if len(patch_b64) > PATCH_B64_LIMIT:
            return failed("patch-too-large", f"{len(patch_b64)} base64 characters")

        run_key = uuid.uuid4().hex
        r = self._api("POST", f"/repos/{self.repo}/actions/workflows/{self.workflow}/dispatches",
                      json={"ref": self.ref, "inputs": {
                          "id": run_key, "repo_url": repo_url, "sha": sha, "setup": setup,
                          "command": command, "patch_b64": patch_b64, "script": REPRO_SCRIPT}})
        if r.status_code != 204:
            return failed("dispatch", f"GitHub answered {r.status_code}: {r.text[:300]}")

        run_id: int | None = None
        completed = False
        try:
            run_id = self._find(run_key)
            if run_id is None:
                return failed("dispatch", f"no run titled 'reproduce {run_key}' "
                                          f"appeared within {self.find_timeout:.0f}s")
            deadline = started + self.timeout
            while True:
                status = self._polled(f"/repos/{self.repo}/actions/runs/{run_id}")
                if status.get("status") == "completed":
                    completed = True
                    break
                if time.monotonic() > deadline:
                    return _result(command, sha, patched, None, True, started, "")
                time.sleep(self.poll)
            result = self._artifact(run_id)
        except _ApiError as exc:
            return failed("github-api", str(exc))
        finally:
            # A run this call stopped watching, for whatever reason, is not left
            # to use a runner for nothing.
            if run_id is not None and not completed:
                self._cancel(run_id)

        if result is None:
            return failed("runner", f"run {run_id} ended {status.get('conclusion')} "
                                    "without a usable result")
        return _result(command, sha, patched, result["exit_code"], result["timed_out"],
                       started, result["output"])

    def _public(self, repo_url: str) -> bool:
        m = _PUBLIC_GITHUB.match(repo_url)
        if m is None:
            return False
        try:
            body = self._get_json(f"/repos/{m.group(1)}/{m.group(2)}")
        except _ApiError:
            return False
        return body.get("private") is False

    def _get_json(self, path: str, params: dict | None = None) -> dict:
        try:
            r = self._api("GET", path, params=params)
        except httpx.HTTPError as exc:
            raise _ApiError(f"GET {path}: {type(exc).__name__}") from None
        if r.status_code != 200:
            raise _ApiError(f"GET {path}: {r.status_code} {r.text[:200]}")
        try:
            body = r.json()
        except ValueError:
            raise _ApiError(f"GET {path}: answered something other than JSON") from None
        if not isinstance(body, dict):
            raise _ApiError(f"GET {path}: answered {type(body).__name__}, not an object")
        return body

    def _polled(self, path: str, params: dict | None = None) -> dict:
        """A GET that rides out a bad gateway or a dropped connection, and gives
        up after API_ERRORS_IN_A_ROW of them in a row."""
        errors = 0
        while True:
            try:
                return self._get_json(path, params)
            except _ApiError:
                errors += 1
                if errors >= API_ERRORS_IN_A_ROW:
                    raise
                time.sleep(self.poll)

    def _cancel(self, run_id: int) -> None:
        with contextlib.suppress(httpx.HTTPError):
            self._api("POST", f"/repos/{self.repo}/actions/runs/{run_id}/cancel")

    def _find(self, run_key: str) -> int | None:
        title = f"reproduce {run_key}"
        deadline = time.monotonic() + self.find_timeout
        while True:
            runs = self._polled(f"/repos/{self.repo}/actions/workflows/{self.workflow}/runs",
                                {"event": "workflow_dispatch", "per_page": 30})
            for run in runs.get("workflow_runs") or []:
                if isinstance(run, dict) and run.get("display_title") == title:
                    return int(run["id"])
            if time.monotonic() > deadline:
                return None
            time.sleep(self.poll)

    def _artifact(self, run_id: int) -> dict | None:
        """The run's result, or None when there is none worth reading.

        Untrusted code wrote it: the job runs a stranger's commands with
        passwordless sudo, and a background process can rewrite `result.json`
        before the upload step. So its size is checked before it is downloaded
        and before it is unpacked, and its shape before it is believed.
        """
        arts = self._polled(f"/repos/{self.repo}/actions/runs/{run_id}/artifacts")
        art = next((a for a in arts.get("artifacts") or []
                    if isinstance(a, dict) and a.get("name") == "result"), None)
        if art is None or not isinstance(art.get("size_in_bytes"), int):
            return None
        if art["size_in_bytes"] > MAX_ARTIFACT_BYTES:
            return None
        try:
            r = self._api("GET", str(art["archive_download_url"]).removeprefix(API))
            if r.status_code in (301, 302, 303, 307, 308):
                r = self.http.get(r.headers["Location"])  # signed storage URL: no token
        except httpx.HTTPError as exc:
            raise _ApiError(f"artifact download: {type(exc).__name__}") from None
        if r.status_code != 200 or len(r.content) > MAX_ARTIFACT_BYTES:
            return None
        try:
            with zipfile.ZipFile(io.BytesIO(r.content)) as z:
                if z.getinfo("result.json").file_size > MAX_RESULT_BYTES:
                    return None
                result = json.loads(z.read("result.json"))
        except (zipfile.BadZipFile, KeyError, ValueError):
            return None
        return result if _well_formed(result) else None


def _well_formed(result: object) -> bool:
    if not isinstance(result, dict):
        return False
    code = result.get("exit_code")
    return ((code is None or type(code) is int)
            and type(result.get("timed_out")) is bool
            and isinstance(result.get("output"), str))
