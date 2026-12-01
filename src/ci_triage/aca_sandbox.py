"""The sandbox as a Container Apps Job: the same script, somewhere else entirely.

`DockerSandbox` isolates a reproduction from the host with a container. On the
VM the worker is the process holding the GitHub App key and the model key, so
a reproduction runs as an execution of a separate job (`infra/azure/apps.tf`)
instead, in a Container Apps environment with no route into the VNet, and with
no managed identity: there is nothing in it to steal.

It reports through the one thing the worker hands it per run: a URL for one
blob, carrying a user-delegation SAS that allows create and write on that blob
and nothing else, expiring soon after the job's own timeout.

The worker reads the job (to reuse its container name and current image,
which the start API's override requires), starts an execution with per-run
environment overrides, then polls for the result blob. The ARM calls are plain
REST; the storage side (delegation key, SAS, reading the blob) uses the Azure
SDK, so the SAS signature is not hand-rolled.
"""

from __future__ import annotations

import base64
import json
import os
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import httpx
from azure.core.exceptions import ResourceNotFoundError
from azure.identity import ManagedIdentityCredential
from azure.storage.blob import BlobSasPermissions, BlobServiceClient, generate_blob_sas

from ci_triage.sandbox import REPRO_SCRIPT, Reproduction, _result

ARM = "https://management.azure.com"
API_VERSION = "2024-03-01"
#: A patch reaches the job as an environment override, base64-encoded. The cap
#: is on what is sent, so a patch just under a raw-byte limit cannot overflow.
MAX_PATCH_B64_CHARS = 24_000


@dataclass
class ContainerAppsJobSandbox:
    #: The job's ARM id: /subscriptions/…/resourceGroups/…/providers/Microsoft.App/jobs/<name>.
    job: str
    token: Callable[[], str] = field(repr=False)
    #: (blob name, lifetime) → a URL with a create+write SAS for that blob alone.
    result_url: Callable[[str, timedelta], str] = field(repr=False)
    #: blob name → its text, or None while it does not exist.
    read_result: Callable[[str], str | None] = field(repr=False)
    #: The job's own replica timeout (900 s) plus room to be scheduled.
    timeout: float = 900 + 300
    poll: float = 10.0
    http: httpx.Client = field(default_factory=lambda: httpx.Client(timeout=30), repr=False)

    @classmethod
    def from_env(cls) -> ContainerAppsJobSandbox:
        credential = ManagedIdentityCredential(client_id=os.environ["AZURE_CLIENT_ID"])
        account = os.environ["CI_TRIAGE_SANDBOX_ACCOUNT"]
        container = os.environ.get("CI_TRIAGE_SANDBOX_CONTAINER", "sandbox-results")
        blobs = BlobServiceClient(f"https://{account}.blob.core.windows.net",
                                  credential=credential)

        def token() -> str:
            return str(credential.get_token(f"{ARM}/.default").token)

        def result_url(name: str, ttl: timedelta) -> str:
            now = datetime.now(UTC)
            key = blobs.get_user_delegation_key(now - timedelta(minutes=5), now + ttl)
            sas = generate_blob_sas(account, container, name, user_delegation_key=key,
                                    permission=BlobSasPermissions(create=True, write=True),
                                    start=now - timedelta(minutes=5), expiry=now + ttl)
            return f"https://{account}.blob.core.windows.net/{container}/{name}?{sas}"

        def read_result(name: str) -> str | None:
            try:
                data = blobs.get_blob_client(container, name).download_blob().readall()
            except ResourceNotFoundError:
                return None
            return data.decode() if isinstance(data, bytes) else str(data)

        return cls(job=os.environ["CI_TRIAGE_SANDBOX_JOB"], token=token,
                   result_url=result_url, read_result=read_result)

    def describe(self) -> str:
        return f"aca-job:{self.job.rsplit('/', 1)[-1]}"

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token()}"}

    def run(self, repo_url: str, sha: str, command: str, patch: str | None = None) -> Reproduction:
        started = time.monotonic()
        patched = patch is not None
        patch_b64 = base64.b64encode((patch or "").encode()).decode()
        if len(patch_b64) > MAX_PATCH_B64_CHARS:
            return _result(command, sha, patched, None, False, started,
                           "::ci-triage::setup-failed patch-too-large")

        got = self.http.get(f"{ARM}{self.job}", params={"api-version": API_VERSION},
                            headers=self._headers())
        got.raise_for_status()
        container = got.json()["properties"]["template"]["containers"][0]

        blob = f"{uuid.uuid4().hex}.json"
        env = {
            "REPO_URL": repo_url,
            "SHA": sha,
            "CI_COMMAND": command,
            "HAS_PATCH": str(int(patched)),
            "PATCH_B64": patch_b64,
            "CI_TRIAGE_SCRIPT": REPRO_SCRIPT,
            "RESULT_URL": self.result_url(blob, timedelta(seconds=self.timeout + 600)),
        }
        # An execution template replaces the job's container rather than merging
        # into it, so everything but the env is carried over from the job itself.
        override = {k: container[k] for k in ("name", "image", "resources", "command", "args")
                    if k in container}
        override["env"] = [{"name": k, "value": v} for k, v in env.items()]
        body = {"containers": [override]}
        started_job = self.http.post(f"{ARM}{self.job}/start",
                                     params={"api-version": API_VERSION}, json=body,
                                     headers=self._headers())
        started_job.raise_for_status()

        deadline = started + self.timeout
        while time.monotonic() < deadline:
            text = self.read_result(blob)
            if text is not None:
                result = json.loads(text)
                return _result(command, sha, patched, result.get("exit_code"),
                               bool(result.get("timed_out")), started, result.get("output", ""))
            time.sleep(self.poll)
        # The execution never reported: crashed before uploading, or stuck.
        return _result(command, sha, patched, None, True, started, "")
