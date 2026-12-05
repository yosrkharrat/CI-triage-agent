"""The sandbox repo's workflow (`sandbox/github/reproduce.yml`).

Its `Reproduce` step is executed for real here, with bash, against a
repository built for the test: the same script GitHub would run, minus the
runner. What only GitHub can check (the job token, the artifact upload) is
pinned on the YAML instead.
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
from pathlib import Path

import yaml

from ci_triage.sandbox import REPRO_SCRIPT, SETUP_OK

WORKFLOW = Path(__file__).parent.parent / "sandbox" / "github" / "reproduce.yml"

FIX = """\
--- a/check.sh
+++ b/check.sh
@@ -1,2 +1,2 @@
 echo checking
-exit 1
+exit 0
"""


def _workflow() -> dict:
    return yaml.safe_load(WORKFLOW.read_text())


def _job() -> dict:
    return _workflow()["jobs"]["reproduce"]


def _step(name: str) -> dict:
    return next(s for s in _job()["steps"] if s.get("name") == name)


def _reproduce(tmp_path: Path, url: str, sha: str, command: str, setup: str = "",
               patch: str = "") -> dict:
    step = _step("Reproduce")
    values = {
        "REPO_URL": url, "SHA": sha, "SETUP": setup, "CI_COMMAND": command,
        "PATCH_B64": base64.b64encode(patch.encode()).decode() if patch else "",
        "CI_TRIAGE_SCRIPT": REPRO_SCRIPT,
    }
    assert set(step["env"]) == set(values), "the test fills every input the step reads"
    work = tmp_path / "job"
    work.mkdir()
    env = {"PATH": os.environ["PATH"], "RUNNER_TEMP": str(tmp_path / "runner-temp"),
           "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1", **values}
    (tmp_path / "runner-temp").mkdir()
    subprocess.run(["bash", "-e", "-c", step["run"]], cwd=work, env=env, check=True,
                   capture_output=True, text=True, timeout=120)
    return json.loads((work / "result.json").read_text())


def test_workflow_is_keyless_and_bound_to_its_id():
    wf = _workflow()
    assert wf["permissions"] == {}
    assert wf["run-name"] == "reproduce ${{ inputs.id }}"
    on = wf.get("on", wf.get(True))  # YAML 1.1 reads a bare `on` as True
    assert set(on["workflow_dispatch"]["inputs"]) == {
        "id", "repo_url", "sha", "setup", "command", "patch_b64", "script"}
    job = _job()
    assert job["timeout-minutes"] == 20
    assert job["runs-on"] == "ubuntu-latest"
    upload = next(s for s in job["steps"] if str(s.get("uses", "")).startswith(
        "actions/upload-artifact@"))
    assert upload["if"] == "always()"
    assert upload["with"]["name"] == "result"
    assert upload["with"]["retention-days"] == 1
    for step in job["steps"]:
        assert "${{" not in step.get("run", ""), "inputs reach a script as env, never as text"


def test_workflow_sets_up_python_before_anything_untrusted():
    steps = _job()["steps"]
    first = steps[0]
    assert str(first["uses"]).startswith("actions/setup-python@")
    assert str(first["with"]["python-version"]) == "3.12"


def test_workflow_reproduces_a_failure(repo, tmp_path):
    url, sha = repo
    result = _reproduce(tmp_path, url, sha, "bash check.sh")
    assert result["exit_code"] == 1
    assert result["timed_out"] is False
    assert SETUP_OK in result["output"]
    assert "checking" in result["output"]


def test_workflow_reports_a_failing_setup(repo, tmp_path):
    url, sha = repo
    result = _reproduce(tmp_path, url, sha, "bash check.sh", setup="exit 3")
    assert "::ci-triage::setup-failed setup" in result["output"]


def test_workflow_applies_a_patch(repo, tmp_path):
    url, sha = repo
    assert _reproduce(tmp_path, url, sha, "bash check.sh", patch=FIX)["exit_code"] == 0


def test_workflow_inputs_are_data_not_script(repo, tmp_path):
    url, sha = repo
    command = 'echo "$(echo injected)" > /dev/null; exit 1'
    before = _step("Reproduce")["run"]
    result = _reproduce(tmp_path, url, sha, command)
    assert result["exit_code"] == 1
    assert _step("Reproduce")["run"] == before
