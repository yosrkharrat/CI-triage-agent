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
for the dispatch inputs, a run that never appears (`dispatch`), a run that
ended without its result (`runner`). A run that does not finish in time is
cancelled and reported as timed out.
"""

from __future__ import annotations

import base64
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
_PUBLIC_GITHUB = re.compile(r"^https://github\.com/([\w.-]+)/([\w.-]+?)(?:\.git)?/?$")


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

        run_id = self._find(run_key)
        if run_id is None:
            return failed("dispatch", f"no run titled 'reproduce {run_key}' "
                                      f"appeared within {self.find_timeout:.0f}s")

        deadline = started + self.timeout
        while True:
            status = self._api("GET", f"/repos/{self.repo}/actions/runs/{run_id}").json()
            if status.get("status") == "completed":
                break
            if time.monotonic() > deadline:
                self._api("POST", f"/repos/{self.repo}/actions/runs/{run_id}/cancel")
                return _result(command, sha, patched, None, True, started, "")
            time.sleep(self.poll)

        result = self._artifact(run_id)
        if result is None:
            return failed("runner", f"run {run_id} ended {status.get('conclusion')} "
                                    "without its result")
        return _result(command, sha, patched, result.get("exit_code"),
                       bool(result.get("timed_out")), started, result.get("output", ""))

    def _public(self, repo_url: str) -> bool:
        m = _PUBLIC_GITHUB.match(repo_url)
        if m is None:
            return False
        r = self._api("GET", f"/repos/{m.group(1)}/{m.group(2)}")
        return r.status_code == 200 and r.json().get("private") is False

    def _find(self, run_key: str) -> int | None:
        title = f"reproduce {run_key}"
        deadline = time.monotonic() + self.find_timeout
        while True:
            runs = self._api("GET", f"/repos/{self.repo}/actions/workflows/{self.workflow}/runs",
                             params={"event": "workflow_dispatch", "per_page": 30}).json()
            for run in runs.get("workflow_runs", []):
                if run.get("display_title") == title:
                    return int(run["id"])
            if time.monotonic() > deadline:
                return None
            time.sleep(self.poll)

    def _artifact(self, run_id: int) -> dict | None:
        arts = self._api("GET", f"/repos/{self.repo}/actions/runs/{run_id}/artifacts").json()
        art = next((a for a in arts.get("artifacts", []) if a.get("name") == "result"), None)
        if art is None:
            return None
        r = self._api("GET", art["archive_download_url"].removeprefix(API))
        if r.status_code in (301, 302, 303, 307, 308):
            r = self.http.get(r.headers["Location"])  # signed storage URL: no token
        if r.status_code != 200:
            return None
        with zipfile.ZipFile(io.BytesIO(r.content)) as z:
            return dict(json.loads(z.read("result.json")))
