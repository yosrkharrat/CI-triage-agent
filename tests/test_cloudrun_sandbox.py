"""The Cloud Run Job sandbox, against a mocked Cloud Run and Cloud Storage."""

from __future__ import annotations

import base64
import json

import httpx

from ci_triage.cloudrun_sandbox import MAX_PATCH_BYTES, CloudRunJobSandbox
from ci_triage.sandbox import REPRO_SCRIPT, SETUP_OK

JOB = "projects/p/locations/europe-west1/jobs/ci-triage-sandbox"


def sandbox(handler) -> CloudRunJobSandbox:  # type: ignore[no-untyped-def]
    return CloudRunJobSandbox(job=JOB, bucket="results", poll=0.0, timeout=5,
                              token=lambda: "tok",
                              http=httpx.Client(transport=httpx.MockTransport(handler)))


def test_runs_the_job_with_the_script_and_reads_its_result() -> None:
    seen: dict = {}

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.headers["authorization"] == "Bearer tok"
        if req.method == "POST":
            assert req.url.path == f"/v2/{JOB}:run"
            env = {e["name"]: e["value"] for e in
                   json.loads(req.content)["overrides"]["containerOverrides"][0]["env"]}
            seen.update(env)
            return httpx.Response(200, json={"name": "operations/1"})
        if seen.get("polls", 0) < 2:  # not written yet, twice
            seen["polls"] = seen.get("polls", 0) + 1
            return httpx.Response(404)
        assert seen["RESULT_OBJECT"] in str(req.url)
        out = f"{SETUP_OK}\nFAILED tests/test_x.py::test_y\n"
        return httpx.Response(200, text=json.dumps({"exit_code": 1, "timed_out": False,
                                                    "output": out}))

    r = sandbox(handler).run("https://github.com/a/b", "abc123", "pytest", patch="diff --git",
                             setup="pip install pytest")
    assert seen["CI_TRIAGE_SCRIPT"] == REPRO_SCRIPT
    assert (seen["SHA"], seen["CI_COMMAND"], seen["HAS_PATCH"]) == ("abc123", "pytest", "1")
    assert seen["SETUP"] == "pip install pytest"
    assert base64.b64decode(seen["PATCH_B64"]).decode() == "diff --git"
    assert r.ran and not r.passed and r.exit_code == 1 and r.patched
    assert "test_y" in r.output


def test_a_job_that_never_reports_is_a_timeout() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={}) if req.method == "POST" else httpx.Response(404)

    box = sandbox(handler)
    box.timeout = 0.05
    r = box.run("https://github.com/a/b", "abc", "make")
    assert r.timed_out and not r.ran


def test_a_patch_too_big_to_pass_is_refused_before_anything_runs() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        raise AssertionError("nothing should be called")

    r = sandbox(handler).run("u", "s", "c", patch="x" * (MAX_PATCH_BYTES + 1))
    assert r.setup_failed == "patch-too-large"


def test_a_long_output_keeps_the_setup_marker() -> None:
    import importlib.util
    from pathlib import Path

    from ci_triage.sandbox import _result

    spec = importlib.util.spec_from_file_location(
        "sandbox_entry", Path(__file__).parent.parent / "sandbox" / "entry.py")
    entry = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(entry)

    raw = SETUP_OK + "\n" + "x" * 100 + "\n" * 2 + ("PASSED test\n" * 10_000) + "FAILED test_y\n"
    clipped = entry.clip(raw)
    assert len(clipped) < len(raw)
    assert clipped.startswith(SETUP_OK)
    assert clipped.endswith("FAILED test_y\n")
    assert _result("pytest", "abc", False, 1, False, 0.0, clipped).setup_failed is None
