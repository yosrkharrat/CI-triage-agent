"""Tests for the sandbox.

The reproduction script is exercised for real, through `LocalSandbox`, against
a git repository built here: a failing test, and a patch that fixes it. That
proves the steps — fetch one commit, apply a patch, run, read the outcome —
without Docker or the network.

What Docker adds is isolation, and that is pinned on the `docker run` command
line the sandbox builds: the flags are the isolation. One test runs the real
container too, and skips wherever Docker is not installed.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from ci_triage.sandbox import (
    OUTPUT_LINES,
    DockerSandbox,
    LocalSandbox,
    Reproduction,
    failing_step,
    make_sandbox,
    setup_steps,
    try_patch,
)

FIX = """\
--- a/check.sh
+++ b/check.sh
@@ -1,2 +1,2 @@
 echo checking
-exit 1
+exit 0
"""


# -- the script, for real ---------------------------------------------------


def test_reproduces_a_failure_at_the_commit(repo):
    url, sha = repo
    r = LocalSandbox().run(url, sha, "bash check.sh")
    assert r.ran and not r.passed
    assert r.exit_code == 1
    assert "checking" in r.output
    assert "::ci-triage::" not in r.output  # markers are the sandbox's, not the job's


def test_a_patch_that_fixes_it_is_seen_to_fix_it(repo):
    url, sha = repo
    trial = try_patch(LocalSandbox(), url, sha, "bash check.sh", FIX)
    assert trial.fixed
    assert trial.verdict() == "reproduced, and the patch fixes it"
    assert trial.after is not None and trial.after.patched


def test_a_patch_that_does_not_apply_is_reported_as_such(repo):
    url, sha = repo
    trial = try_patch(LocalSandbox(), url, sha, "bash check.sh", FIX.replace("echo checking", "nope"))
    assert not trial.fixed
    assert trial.after is not None and trial.after.setup_failed == "apply-patch"
    assert "could not be tried" in trial.verdict()


def test_an_unknown_commit_fails_setup_not_the_command(repo):
    url, _ = repo
    r = LocalSandbox().run(url, "0" * 40, "bash check.sh")
    assert r.setup_failed == "fetch"
    assert not r.ran
    assert try_patch(LocalSandbox(), url, "0" * 40, "true", FIX).after is None


def test_a_passing_command_is_not_a_reproduction(repo):
    url, sha = repo
    trial = try_patch(LocalSandbox(), url, sha, "true", FIX)
    assert trial.verdict().startswith("did not reproduce")
    assert trial.after is None  # nothing to fix, so the patch is not tried


def test_the_command_cannot_rewrite_the_script(repo):
    url, sha = repo
    # The command arrives as data. Were it spliced into the script, the quote
    # would end a string and the rest would run as the script's own steps.
    r = LocalSandbox().run(url, sha, "echo 'unterminated")
    assert r.ran and r.exit_code != 0


def test_a_command_that_runs_too_long_is_cut_off(repo):
    url, sha = repo
    r = LocalSandbox(timeout=2).run(url, sha, "sleep 30")
    assert r.timed_out and r.exit_code is None
    assert r.outcome().startswith("timed out")


def test_output_keeps_the_end():
    from ci_triage.sandbox import _tail

    text = _tail("\n".join(f"line {i}" for i in range(500)))
    assert text.endswith("line 499")
    assert "line 0\n" not in text
    assert text.startswith(f"[… {500 - OUTPUT_LINES} earlier line(s) not shown]")


# -- the container --------------------------------------------------------


class _Recorder:
    def __init__(self, *, timeout: bool = False):
        self.calls: list[tuple[list[str], dict]] = []
        self.timeout = timeout

    def __call__(self, argv, **kw):
        self.calls.append((argv, kw))
        if self.timeout and argv[:2] == ["docker", "run"]:
            raise subprocess.TimeoutExpired(argv, kw.get("timeout", 0), output="::ci-triage::setup-ok\n")
        return subprocess.CompletedProcess(argv, 1, stdout="::ci-triage::setup-ok\nFAILED\n")


def test_the_container_is_locked_down():
    rec = _Recorder()
    DockerSandbox(runner=rec).run("https://github.com/o/r", "abc", "pytest -x", "a patch")
    [(argv, kw)] = rec.calls
    joined = " ".join(argv)
    for flag in (
        "--rm", "--cap-drop ALL", "--security-opt no-new-privileges", "--read-only",
        "--user 1000:1000", "--pids-limit 512", "--memory 4g", "--memory-swap 4g", "--cpus 2",
    ):
        assert flag in joined, flag
    assert "-v" not in argv and "--privileged" not in argv  # nothing of the host is mounted
    assert "CI_COMMAND=pytest -x" in argv  # the command travels as data
    assert "HAS_PATCH=1" in argv and kw["input"] == "a patch"


def test_a_timed_out_container_is_killed():
    rec = _Recorder(timeout=True)
    r = DockerSandbox(runner=rec, timeout=1).run("u", "abc", "sleep 1000")
    assert r.timed_out
    name = rec.calls[0][0][rec.calls[0][0].index("--name") + 1]
    assert rec.calls[1][0] == ["docker", "kill", name]


def test_make_sandbox():
    assert make_sandbox("docker", image="rust:1").describe() == "docker:rust:1"
    assert isinstance(make_sandbox("local"), LocalSandbox)
    with pytest.raises(ValueError, match="unknown sandbox"):
        make_sandbox("vm")


@pytest.mark.skipif(shutil.which("docker") is None, reason="docker not installed")
def test_reproduces_inside_a_real_container(repo):
    url, sha = repo
    src = url.removeprefix("file://")
    sandbox = DockerSandbox(
        image="python:3.12",
        timeout=600,
        # The test repository belongs to whoever runs the tests; run as them so
        # it can be read, served read-only, and trusted by git.
        user=f"{os.getuid()}:{os.getgid()}",
        extra_args=(
            "-v", f"{src}:/origin:ro",
            "-e", "GIT_CONFIG_COUNT=1",
            "-e", "GIT_CONFIG_KEY_0=safe.directory",
            "-e", "GIT_CONFIG_VALUE_0=*",
        ),
    )
    trial = try_patch(sandbox, "file:///origin", sha, "bash check.sh", FIX)
    assert trial.fixed, trial.render()


# -- what the job ran -----------------------------------------------------


def test_a_failing_uses_step_has_no_command():
    log = Path("fixtures/sweep__30005725094/logs/3_build (macos-latest, --target aarch64-apple-darwin).txt")
    if not log.exists():
        pytest.skip("fixture not captured")
    step = failing_step(log.read_text())
    assert step is not None
    assert step.title == "tauri-apps/tauri-action@v0"
    assert step.script is None


def test_a_failing_run_step_yields_its_script():
    log = "\n".join(
        [
            "2026-01-01T00:00:00.0000000Z ##[group]Run actions/checkout@v4",
            "2026-01-01T00:00:00.0000000Z with:",
            "2026-01-01T00:00:00.0000000Z ##[endgroup]",
            "2026-01-01T00:00:01.0000000Z ##[group]Run uv sync",
            "2026-01-01T00:00:01.0000000Z \x1b[36;1muv sync\x1b[0m",
            "2026-01-01T00:00:01.0000000Z \x1b[36;1muv run pytest -x tests/\x1b[0m",
            "2026-01-01T00:00:01.0000000Z shell: /usr/bin/bash -e {0}",
            "2026-01-01T00:00:01.0000000Z ##[endgroup]",
            "2026-01-01T00:00:09.0000000Z FAILED tests/test_a.py::test_b",
            "2026-01-01T00:00:09.0000000Z ##[error]Process completed with exit code 1.",
        ]
    )
    step = failing_step(log)
    assert step is not None
    assert step.title == "uv sync"
    assert step.script == "uv sync\nuv run pytest -x tests/"


def test_a_log_without_an_error_has_no_failing_step():
    assert failing_step("##[group]Run true\n\x1b[36;1mtrue\x1b[0m\n##[endgroup]\n") is None


def test_render_names_the_commit_and_the_outcome():
    r = Reproduction("pytest", "a" * 40, True, 1, False, 3.2, "boom")
    assert "at aaaaaaaaaaaa with the patch: failed with exit code 1" in r.render()


# -- setup: the failing job's earlier run steps ------------------------------


def test_setup_runs_before_the_command(repo):
    url, sha = repo
    r = LocalSandbox().run(url, sha, "test -f made", setup="touch made")
    assert r.passed


def test_a_failing_setup_is_a_setup_failure_not_a_reproduction(repo):
    """A missing tool or a failed install says nothing about the failure."""
    url, sha = repo
    r = LocalSandbox().run(url, sha, "bash check.sh", setup="exit 3")
    assert r.setup_failed == "setup"
    assert not r.ran


def test_setup_steps_are_the_run_steps_before_the_failing_one():
    log = "\n".join([
        "2026-01-01T00:00:00.0000000Z ##[group]Run actions/checkout@v4",
        "2026-01-01T00:00:00.0000000Z with:",
        "2026-01-01T00:00:00.0000000Z ##[endgroup]",
        "2026-01-01T00:00:01.0000000Z ##[group]Run pip install pytest",
        "2026-01-01T00:00:01.0000000Z \x1b[36;1mpip install pytest\x1b[0m",
        "2026-01-01T00:00:01.0000000Z shell: /usr/bin/bash -e {0}",
        "2026-01-01T00:00:01.0000000Z ##[endgroup]",
        "2026-01-01T00:00:05.0000000Z Successfully installed pytest",
        "2026-01-01T00:00:06.0000000Z ##[group]Run pytest -v",
        "2026-01-01T00:00:06.0000000Z \x1b[36;1mpytest -v\x1b[0m",
        "2026-01-01T00:00:06.0000000Z ##[endgroup]",
        "2026-01-01T00:00:09.0000000Z FAILED test_a.py::test_b",
        "2026-01-01T00:00:09.0000000Z ##[error]Process completed with exit code 1.",
    ])
    assert setup_steps(log) == ["pip install pytest"]
    assert setup_steps("no error here") == []


def test_the_container_gets_the_setup():
    rec = _Recorder()
    DockerSandbox(runner=rec).run("https://github.com/o/r", "abc", "pytest", setup="pip install pytest")
    [(argv, _)] = rec.calls
    assert "SETUP=pip install pytest" in argv
    assert argv[argv.index("SETUP=pip install pytest") - 1] == "-e"


def test_a_command_that_is_not_found_is_not_a_reproduction(repo):
    """Exit 127: the runner lacks a tool an earlier `uses:` step installed."""
    url, sha = repo
    r = LocalSandbox().run(url, sha, "definitely-not-a-command-xyz --version")
    assert r.setup_failed == "command-not-found"
    assert not r.ran


LANGCHAIN = Path("fixtures/langchain__34503536672")


@pytest.mark.skipif(not (LANGCHAIN / "run.json").exists(), reason="fixture not captured")
def test_failing_setup_is_the_failed_jobs_earlier_run_steps():
    from ci_triage.tools import TriageContext

    ctx = TriageContext(LANGCHAIN)
    assert ctx.failing_command() == "make test PYTEST_EXTRA=-q"
    from ci_triage.sandbox import setup_script

    assert ctx.failing_setup() == setup_script(["uv sync --group test --dev"])


# -- each setup step as GitHub runs it ---------------------------------------


def test_an_early_exit_in_one_setup_step_does_not_skip_the_next(repo):
    """`exit 0` is how a step says "nothing to do here", not "stop the job"."""
    from ci_triage.sandbox import setup_script

    url, sha = repo
    setup = setup_script(["exit 0", "touch made"])
    assert LocalSandbox().run(url, sha, "test -f made", setup=setup).passed


def test_a_cd_in_one_setup_step_does_not_move_the_next(repo):
    from ci_triage.sandbox import setup_script

    url, sha = repo
    setup = setup_script(["mkdir -p sub && cd sub", "touch made"])
    assert LocalSandbox().run(url, sha, "test -f made", setup=setup).passed


def test_github_env_written_by_setup_reaches_the_command(repo):
    from ci_triage.sandbox import setup_script

    url, sha = repo
    setup = setup_script(['echo "GREETING=hello there" >> "$GITHUB_ENV"'])
    r = LocalSandbox().run(url, sha, 'test "$GREETING" = "hello there"', setup=setup)
    assert r.passed, r.output


def test_github_path_written_by_setup_reaches_the_command(repo):
    from ci_triage.sandbox import setup_script

    url, sha = repo
    setup = setup_script([
        "mkdir -p tools && printf '#!/bin/sh\\necho from-tool\\n' > tools/mytool && chmod +x tools/mytool",
        'echo "$PWD/tools" >> "$GITHUB_PATH"',
    ])
    r = LocalSandbox().run(url, sha, "mytool", setup=setup)
    assert r.passed, r.output
    assert "from-tool" in r.output


def test_a_patch_trial_replays_the_jobs_setup_before_both_runs() -> None:
    """Without it the failing command may not exist in the sandbox at all:
    `pytest`, installed by an earlier `pip install` step, was missing on the
    first live run (reports/temporal-delegation-e2e-2026-12-10.md)."""
    seen: list[tuple[str | None, str]] = []

    class Recording:
        def run(self, repo_url, sha, command, patch=None, setup=""):  # type: ignore[no-untyped-def]
            seen.append((patch, setup))
            return Reproduction(command, sha, patch is not None, 1 if patch is None else 0,
                                False, 1.0, "")

        def describe(self) -> str:
            return "recording"

    trial = try_patch(Recording(), "u", "0" * 40, "pytest", FIX, setup="pip install pytest")
    assert trial.fixed
    assert seen == [(None, "pip install pytest"), (FIX, "pip install pytest")]
