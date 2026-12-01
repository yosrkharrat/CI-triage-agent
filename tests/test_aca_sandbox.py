"""The Container Apps Job sandbox, against a mocked ARM API and blob store."""

from __future__ import annotations

import base64
import json
from datetime import timedelta

import httpx
import pytest

from ci_triage.aca_sandbox import MAX_PATCH_B64_CHARS, ContainerAppsJobSandbox
from ci_triage.sandbox import REPRO_SCRIPT, SETUP_OK

JOB = ("/subscriptions/s/resourceGroups/ci-triage/providers/Microsoft.App/jobs/"
       "ci-triage-sandbox")
JOB_BODY = {"properties": {"template": {"containers": [
    {"name": "sandbox", "image": "ghcr.io/x/ci-triage-sandbox:abc",
     "resources": {"cpu": 2.0, "memory": "4Gi"}}]}}}
RESULT = json.dumps({"exit_code": 1, "timed_out": False,
                     "output": f"{SETUP_OK}\nFAILED tests/test_x.py::test_y\n"})


class Blobs:
    """The results container: a blob appears after `after` reads of it."""

    def __init__(self, after: int = 2, text: str | None = RESULT) -> None:
        self.after, self.text, self.reads = after, text, 0
        self.ttls: list[timedelta] = []

    def url(self, name: str, ttl: timedelta) -> str:
        self.ttls.append(ttl)
        return f"https://acct.blob/sandbox-results/{name}?sig=x"

    def read(self, name: str) -> str | None:
        self.reads += 1
        return self.text if self.reads > self.after else None


def arm(seen: dict, start_status: int = 202):  # type: ignore[no-untyped-def]
    def handler(req: httpx.Request) -> httpx.Response:
        assert req.headers["authorization"] == "Bearer tok"
        assert req.url.host == "management.azure.com"
        if req.method == "GET":
            assert req.url.path == JOB
            return httpx.Response(200, json=JOB_BODY)
        assert req.method == "POST" and req.url.path == f"{JOB}/start"
        seen["start"] = json.loads(req.content)
        return httpx.Response(start_status, json={})
    return handler


def sandbox(handler, blobs: Blobs, timeout: float = 5) -> ContainerAppsJobSandbox:  # type: ignore[no-untyped-def]
    return ContainerAppsJobSandbox(job=JOB, timeout=timeout, poll=0.0, token=lambda: "tok",
                                   result_url=blobs.url, read_result=blobs.read,
                                   http=httpx.Client(transport=httpx.MockTransport(handler)))


def test_starts_the_job_with_the_script_and_reads_its_result() -> None:
    seen: dict = {}
    r = sandbox(arm(seen), Blobs()).run("https://github.com/a/b", "abc123", "pytest",
                                        patch="diff --git")
    [container] = seen["start"]["containers"]
    assert (container["name"], container["image"]) == ("sandbox", "ghcr.io/x/ci-triage-sandbox:abc")
    # An execution template replaces the container: the job's size must ride along.
    assert container["resources"] == {"cpu": 2.0, "memory": "4Gi"}
    env = {e["name"]: e["value"] for e in container["env"]}
    assert env["CI_TRIAGE_SCRIPT"] == REPRO_SCRIPT
    assert (env["REPO_URL"], env["SHA"], env["CI_COMMAND"], env["HAS_PATCH"]) == (
        "https://github.com/a/b", "abc123", "pytest", "1")
    assert base64.b64decode(env["PATCH_B64"]).decode() == "diff --git"
    assert env["RESULT_URL"].startswith("https://acct.blob/sandbox-results/")
    assert r.exit_code == 1 and r.ran and not r.passed and r.patched
    assert "FAILED" in r.output


def test_a_job_that_never_reports_is_a_timeout() -> None:
    r = sandbox(arm({}), Blobs(text=None), timeout=0.05).run("https://github.com/a/b", "abc",
                                                              "make")
    assert r.timed_out and r.exit_code is None and not r.ran


def test_the_sas_outlives_the_job() -> None:
    blobs = Blobs()
    box = sandbox(arm({}), blobs, timeout=1200)
    box.run("https://github.com/a/b", "abc", "make")
    [ttl] = blobs.ttls
    assert ttl >= timedelta(seconds=box.timeout)


def test_a_refused_start_raises() -> None:
    with pytest.raises(httpx.HTTPStatusError):
        sandbox(arm({}, start_status=403), Blobs()).run("https://github.com/a/b", "abc", "make")


def test_a_patch_too_big_to_pass_is_refused_before_anything_runs() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        raise AssertionError("nothing should be called")

    # Raw size under the cap, base64 size over it: the cap is on what is sent.
    patch = "x" * (MAX_PATCH_B64_CHARS * 3 // 4 + 3)
    assert len(patch) < MAX_PATCH_B64_CHARS < len(base64.b64encode(patch.encode()))
    r = sandbox(handler, Blobs()).run("u", "s", "c", patch=patch)
    assert r.setup_failed == "patch-too-large"


def test_make_sandbox_aca_reads_its_env(monkeypatch: pytest.MonkeyPatch) -> None:
    import ci_triage.aca_sandbox as aca
    from ci_triage.sandbox import make_sandbox

    made: dict = {}

    class FakeCredential:
        def __init__(self, client_id: str) -> None:
            made["client_id"] = client_id

    class FakeBlobService:
        def __init__(self, account_url: str, credential: object) -> None:
            made["account_url"] = account_url

    monkeypatch.setattr(aca, "ManagedIdentityCredential", FakeCredential)
    monkeypatch.setattr(aca, "BlobServiceClient", FakeBlobService)
    monkeypatch.setenv("CI_TRIAGE_SANDBOX_JOB", JOB)
    monkeypatch.setenv("CI_TRIAGE_SANDBOX_ACCOUNT", "acct")
    monkeypatch.setenv("AZURE_CLIENT_ID", "worker-client-id")

    box = make_sandbox("aca")
    assert box.describe() == "aca-job:ci-triage-sandbox"
    assert made == {"client_id": "worker-client-id",
                    "account_url": "https://acct.blob.core.windows.net"}
