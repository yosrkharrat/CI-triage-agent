"""The supervisor that runs the whole stack on the Mac (`scripts/local_up.py`)."""

import importlib.util
import os
import socket
import sys
import time
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    "local_up", Path(__file__).parent.parent / "scripts" / "local_up.py")
local_up = importlib.util.module_from_spec(spec)
sys.modules["local_up"] = local_up  # @dataclass looks its module up there
spec.loader.exec_module(local_up)

ENV_OK = {"CI_TRIAGE_SMEE_URL": "https://smee.io/abc", "CI_TRIAGE_WATCH_REPO": "o/r"}


def _py(code: str) -> list[str]:
    return [sys.executable, "-c", code]


def test_refuses_when_a_port_is_taken():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        port = s.getsockname()[1]
        assert f"port {port} is already in use" in local_up.preflight(ENV_OK, ports=(port,))


def test_refuses_without_smee_url_or_repo():
    problems = " ".join(local_up.preflight({}, ports=()))
    assert "CI_TRIAGE_SMEE_URL" in problems
    assert "CI_TRIAGE_WATCH_REPO" in problems


def test_clear_to_start_when_nothing_is_wrong():
    assert local_up.preflight(ENV_OK, ports=()) == []


def test_one_process_exiting_stops_the_rest(tmp_path: Path):
    pids: dict[str, int] = {}
    procs = [
        local_up.Proc("a", _py("import time; time.sleep(60)")),
        local_up.Proc("b", _py("import time; time.sleep(0.2); raise SystemExit(3)")),
    ]
    started = time.monotonic()
    code = local_up.run(procs, tmp_path, on_start=pids.__setitem__)
    assert code == 1
    assert time.monotonic() - started < 15
    with pytest.raises(ProcessLookupError):
        os.kill(pids["a"], 0)


def test_a_process_that_never_gets_ready_stops_the_start(tmp_path: Path, capsys):
    procs = [
        local_up.Proc("a", _py("import time; time.sleep(60)"), ready=lambda: False),
        local_up.Proc("b", _py("print('should not start')")),
    ]
    assert local_up.run(procs, tmp_path, ready_timeout=0.5) == 1
    assert "a did not get ready" in capsys.readouterr().out
    assert not (tmp_path / "b.log").exists()


def test_a_failed_one_shot_step_does_not_stop_the_stack(tmp_path: Path, capsys):
    procs = [
        local_up.Proc("a", _py("import time; time.sleep(1.5); print('a finished', flush=True)")),
        local_up.Proc("c", _py("raise SystemExit(1)"), oneshot=True),
    ]
    local_up.run(procs, tmp_path)
    assert "c failed" in capsys.readouterr().out
    assert "a finished" in (tmp_path / "a.log").read_text()


def test_plan_binds_everything_to_localhost():
    procs = {p.name: p for p in local_up.plan(ENV_OK, Path("/v"))}
    assert list(procs) == ["temporal", "retention", "intake", "worker", "smee", "catch-up"]
    assert not any("0.0.0.0" in arg for p in procs.values() for arg in p.argv)
    temporal = procs["temporal"].argv
    assert temporal[temporal.index("--db-filename") + 1] == ".ci-triage/temporal.db"
    assert temporal[temporal.index("--ip") + 1] == "127.0.0.1"
    smee = procs["smee"].argv
    assert smee[smee.index("--url") + 1] == "https://smee.io/abc"
    assert smee[smee.index("--target") + 1] == "http://127.0.0.1:8000/webhook"
    assert procs["intake"].argv[0] == "/v/ci-triage"
    assert procs["catch-up"].oneshot


def test_history_is_kept_for_thirty_days():
    """The dev server keeps closed workflows for a day; /runs and the duplicate
    guard both need them for the whole month."""
    retention = {p.name: p for p in local_up.plan(ENV_OK, Path("/v"))}["retention"]
    assert retention.oneshot
    argv = retention.argv
    assert argv[:4] == ["temporal", "operator", "namespace", "update"]
    assert argv[argv.index("--retention") + 1] == "30d"
    assert argv[argv.index("--address") + 1] == "127.0.0.1:7233"
    assert argv[-1] == "default"


def test_refuses_to_run_a_sandbox_on_the_mac():
    problems = " ".join(local_up.preflight({**ENV_OK, "CI_TRIAGE_SANDBOX": "local"}, ports=()))
    assert "CI_TRIAGE_SANDBOX" in problems


def test_refuses_a_temporal_address_that_is_not_this_mac():
    env = {**ENV_OK, "TEMPORAL_ADDRESS": "ns.tmprl.cloud:7233"}
    assert "TEMPORAL_ADDRESS" in " ".join(local_up.preflight(env, ports=()))
    for ok in ("127.0.0.1:7233", "localhost:7233"):
        assert local_up.preflight({**ENV_OK, "TEMPORAL_ADDRESS": ok}, ports=()) == []


def _gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


def test_closing_the_terminal_stops_the_stack(tmp_path: Path):
    """SIGHUP reaches only the supervisor (children have their own sessions),
    so unless it is handled the whole stack is orphaned."""
    import signal
    import subprocess

    driver = tmp_path / "driver.py"
    driver.write_text(
        "import importlib.util, sys\n"
        f"spec = importlib.util.spec_from_file_location('local_up', {str(Path(spec.origin))!r})\n"
        "m = importlib.util.module_from_spec(spec); sys.modules['local_up'] = m; spec.loader.exec_module(m)\n"
        "m.run([m.Proc('a', [sys.executable, '-c', 'import time; time.sleep(60)'])], "
        f"__import__('pathlib').Path({str(tmp_path / 'logs')!r}), "
        "on_start=lambda n, pid: print(pid, flush=True))\n")
    sup = subprocess.Popen([sys.executable, str(driver)], stdout=subprocess.PIPE, text=True)
    child = int(sup.stdout.readline())
    time.sleep(0.5)
    sup.send_signal(signal.SIGHUP)
    sup.wait(timeout=15)
    deadline = time.monotonic() + 5
    while not _gone(child) and time.monotonic() < deadline:
        time.sleep(0.1)
    try:
        assert _gone(child)
    finally:
        if not _gone(child):
            os.kill(child, signal.SIGKILL)


def test_a_dead_leader_does_not_leave_its_children_behind(tmp_path: Path):
    """npx runs node as a child: if npx dies, node must not outlive the stack."""
    import signal

    spawner = ("import subprocess, sys; "
               "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
               "print('grandchild', p.pid, flush=True)")
    procs = [local_up.Proc("a", _py("import time; time.sleep(60)")), local_up.Proc("b", _py(spawner))]
    assert local_up.run(procs, tmp_path) == 1
    line = next(x for x in (tmp_path / "b.log").read_text().splitlines() if x.startswith("grandchild"))
    grandchild = int(line.split()[1])
    deadline = time.monotonic() + 5
    while not _gone(grandchild) and time.monotonic() < deadline:
        time.sleep(0.1)
    try:
        assert _gone(grandchild)
    finally:
        if not _gone(grandchild):
            os.kill(grandchild, signal.SIGKILL)


def test_allows_the_actions_sandbox_with_its_repo():
    gha = {**ENV_OK, "CI_TRIAGE_SANDBOX": "gha", "CI_TRIAGE_SANDBOX_REPO": "o/s"}
    assert local_up.preflight(gha, ports=()) == []
    no_repo = {**ENV_OK, "CI_TRIAGE_SANDBOX": "gha"}
    assert "CI_TRIAGE_SANDBOX_REPO" in " ".join(local_up.preflight(no_repo, ports=()))
    docker = {**ENV_OK, "CI_TRIAGE_SANDBOX": "docker"}
    assert "CI_TRIAGE_SANDBOX" in " ".join(local_up.preflight(docker, ports=()))
