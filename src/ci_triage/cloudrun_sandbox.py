"""The sandbox as a Cloud Run Job: the same script, somewhere else entirely.

`DockerSandbox` isolates a reproduction from the host with a container. On
Cloud Run there is no Docker daemon to ask, and the worker is the process
holding the GitHub App key and the model key. So the reproduction runs as an
execution of a separate job (`infra/terraform/sandbox.tf`) whose service
account can create one object in one bucket and do nothing else, with no route
into the VPC.

The worker starts an execution with per-run overrides (repository, commit,
command, and `REPRO_SCRIPT` itself), then waits for the job's result object.
No client library: two REST calls with the token the metadata server gives
the worker's own service account.
"""

from __future__ import annotations

import base64
import json
import os
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import quote

import httpx

from ci_triage.sandbox import REPRO_SCRIPT, Reproduction, _result

METADATA_TOKEN = (
    "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token"
)
#: A patch reaches the job as an environment override, and Cloud Run caps the
#: size of those. A fix bigger than this is not one a reproduction should test.
MAX_PATCH_BYTES = 24_000


def metadata_token() -> str:
    r = httpx.get(METADATA_TOKEN, headers={"Metadata-Flavor": "Google"}, timeout=10)
    r.raise_for_status()
    return str(r.json()["access_token"])


@dataclass
class CloudRunJobSandbox:
    #: projects/<p>/locations/<r>/jobs/<name>, as Terraform's job id gives it.
    job: str
    bucket: str
    timeout: float = 900 + 120
    poll: float = 10.0
    token: Callable[[], str] = field(default=metadata_token, repr=False)
    http: httpx.Client = field(default_factory=lambda: httpx.Client(timeout=30), repr=False)

    @classmethod
    def from_env(cls) -> CloudRunJobSandbox:
        return cls(job=os.environ["CI_TRIAGE_SANDBOX_JOB"],
                   bucket=os.environ["CI_TRIAGE_SANDBOX_BUCKET"])

    def describe(self) -> str:
        return f"cloudrun-job:{self.job.rsplit('/', 1)[-1]}"

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token()}"}

    def run(self, repo_url: str, sha: str, command: str, patch: str | None = None,
            setup: str = "") -> Reproduction:
        started = time.monotonic()
        patched = patch is not None
        if patch is not None and len(patch.encode()) > MAX_PATCH_BYTES:
            return _result(command, sha, patched, None, False, started,
                           "::ci-triage::setup-failed patch-too-large")
        obj = f"{uuid.uuid4().hex}.json"
        env = {
            "REPO_URL": repo_url,
            "SHA": sha,
            "CI_COMMAND": command,
            "HAS_PATCH": str(int(patched)),
            "SETUP": setup,
            "PATCH_B64": base64.b64encode((patch or "").encode()).decode(),
            "CI_TRIAGE_SCRIPT": REPRO_SCRIPT,
            "RESULT_OBJECT": obj,
        }
        body = {"overrides": {"containerOverrides": [
            {"env": [{"name": k, "value": v} for k, v in env.items()]}]}}
        r = self.http.post(f"https://run.googleapis.com/v2/{self.job}:run", json=body,
                           headers=self._headers())
        r.raise_for_status()

        url = (f"https://storage.googleapis.com/storage/v1/b/{quote(self.bucket)}/o/"
               f"{quote(obj, safe='')}?alt=media")
        deadline = started + self.timeout
        while time.monotonic() < deadline:
            got = self.http.get(url, headers=self._headers())
            if got.status_code == 200:
                result = json.loads(got.text)
                return _result(command, sha, patched, result.get("exit_code"),
                               bool(result.get("timed_out")), started, result.get("output", ""))
            if got.status_code != 404:
                got.raise_for_status()
            time.sleep(self.poll)
        # The execution never reported: crashed before uploading, or stuck.
        return _result(command, sha, patched, None, True, started, "")
