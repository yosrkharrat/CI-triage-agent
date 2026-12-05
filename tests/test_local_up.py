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
    assert list(procs) == ["temporal", "intake", "worker", "smee", "catch-up"]
    assert not any("0.0.0.0" in arg for p in procs.values() for arg in p.argv)
    temporal = procs["temporal"].argv
    assert temporal[temporal.index("--db-filename") + 1] == ".ci-triage/temporal.db"
    assert temporal[temporal.index("--ip") + 1] == "127.0.0.1"
    smee = procs["smee"].argv
    assert smee[smee.index("--url") + 1] == "https://smee.io/abc"
    assert smee[smee.index("--target") + 1] == "http://127.0.0.1:8000/webhook"
    assert procs["intake"].argv[0] == "/v/ci-triage"
    assert procs["catch-up"].oneshot
