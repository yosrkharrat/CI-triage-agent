"""Run the whole service on this Mac, with one command: `uv run python scripts/local_up.py`.

The Mac stand-in for `infra/azure` (ADR 0012), for as long as there is no cloud
to deploy to. It starts, in order, each waiting for the one before:

1. the Temporal dev server, its history in `.ci-triage/temporal.db`, kept for
   30 days (the dev server's own default is one day, after which a run would
   vanish from `/runs` and a replayed webhook would triage it again);
2. the webhook intake (`ci-triage serve --engine temporal`);
3. the worker (`ci-triage worker`), one triage at a time;
4. the smee client, which forwards GitHub's webhooks from a smee.io channel;
5. `ci-triage catch-up`, once: webhooks sent while none of this was running.

Everything listens on 127.0.0.1 only; GitHub reaches the intake through smee,
never directly, so `/runs` is never on the internet. Each process logs to
`.ci-triage/logs/<name>.log`. Ctrl-C, or closing the terminal, stops everything, and so does any one
long-running process exiting: a stack missing its worker would accept work and
never do it. A failed catch-up is reported and the rest keeps running.
"""

from __future__ import annotations

import contextlib
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

TEMPORAL_PORT = 7233
INTAKE_PORT = 8000
INTAKE = f"http://127.0.0.1:{INTAKE_PORT}"
REQUIRED = ("CI_TRIAGE_SMEE_URL", "CI_TRIAGE_WATCH_REPO")
TEMPORAL_ADDRESS = f"127.0.0.1:{TEMPORAL_PORT}"
LOCAL_TEMPORAL = {TEMPORAL_ADDRESS, f"localhost:{TEMPORAL_PORT}"}
RETENTION = "30d"
SMEE_CLIENT = "smee-client@5.0.0"


@dataclass
class Proc:
    name: str
    argv: list[str]
    ready: Callable[[], bool] | None = None
    oneshot: bool = False
    #: Printed once the process is ready.
    note: str = ""


def _listening(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def _healthy() -> bool:
    try:
        with urllib.request.urlopen(f"{INTAKE}/healthz", timeout=1) as r:
            return bool(r.status == 200)
    except OSError:
        return False


def plan(env: Mapping[str, str], venv_bin: Path) -> list[Proc]:
    cli = str(venv_bin / "ci-triage")
    return [
        Proc("temporal", ["temporal", "server", "start-dev", "--headless",
                          "--ip", "127.0.0.1", "--port", str(TEMPORAL_PORT),
                          "--db-filename", ".ci-triage/temporal.db", "--log-level", "warn"],
             ready=lambda: _listening(TEMPORAL_PORT)),
        Proc("retention", ["temporal", "operator", "namespace", "update",
                           "--retention", RETENTION, "--address", TEMPORAL_ADDRESS, "default"],
             oneshot=True),
        Proc("intake", [cli, "serve", "--engine", "temporal",
                        "--host", "127.0.0.1", "--port", str(INTAKE_PORT)],
             ready=_healthy, note=f"verdicts at {INTAKE}/runs"),
        Proc("worker", [cli, "worker"]),
        Proc("smee", ["npx", "--yes", SMEE_CLIENT, "--url", env["CI_TRIAGE_SMEE_URL"],
                      "--target", f"{INTAKE}/webhook"]),
        Proc("catch-up", [cli, "catch-up"], oneshot=True),
    ]


def preflight(env: Mapping[str, str], ports: Sequence[int] = (TEMPORAL_PORT, INTAKE_PORT)) -> list[str]:
    """What stops the stack from starting; empty when it can."""
    problems = [f"{name} is not set (add it to .env.local)" for name in REQUIRED if not env.get(name)]
    sandbox = env.get("CI_TRIAGE_SANDBOX")
    if sandbox and sandbox != "gha":
        # Reproductions run a stranger's code, and this Mac holds the keys.
        # Only the GitHub Actions backend runs them somewhere else.
        problems.append(f"CI_TRIAGE_SANDBOX={sandbox} would run reproductions on this Mac; "
                        "use gha or unset it")
    if sandbox == "gha" and not env.get("CI_TRIAGE_SANDBOX_REPO"):
        problems.append("CI_TRIAGE_SANDBOX=gha needs CI_TRIAGE_SANDBOX_REPO (owner/name)")
    if (address := env.get("TEMPORAL_ADDRESS")) and address not in LOCAL_TEMPORAL:
        problems.append(f"TEMPORAL_ADDRESS is {address}, not this Mac's {TEMPORAL_ADDRESS}; unset it")
    problems += [f"port {port} is already in use" for port in ports if _listening(port)]
    return problems


def _stop(running: dict[str, subprocess.Popen]) -> None:
    # Every group, even one whose leader has exited: npx dies, node lives on.
    for p in running.values():
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(p.pid, signal.SIGTERM)
    deadline = time.monotonic() + 10
    for p in running.values():
        try:
            p.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(p.pid, signal.SIGKILL)
            p.wait()
    for p in running.values():
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(p.pid, signal.SIGKILL)


def run(procs: list[Proc], log_dir: Path, ready_timeout: float = 30.0,
        on_start: Callable[[str, int], None] | None = None) -> int:
    """Start `procs` in order and watch them; 0 after a signal, 1 when one died."""
    log_dir.mkdir(parents=True, exist_ok=True)
    stopping: list[int] = []

    def on_signal(signum: int, _frame: object) -> None:
        stopping.append(signum)

    # SIGHUP: closing the terminal. The children have their own sessions, so
    # it reaches only this process, and left unhandled it orphans all of them.
    signals = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
    previous = {s: signal.signal(s, on_signal) for s in signals}
    running: dict[str, subprocess.Popen] = {}
    oneshots: dict[str, subprocess.Popen] = {}

    def log(name: str) -> Path:
        return log_dir / f"{name}.log"

    def died() -> str | None:
        """The first long-running process that has exited, reporting finished one-shots."""
        for name, p in list(oneshots.items()):
            if (code := p.poll()) is not None:
                del oneshots[name]
                if code:
                    print(f"{name} failed (exit {code}); see {log(name)}", flush=True)
                else:
                    print(f"{name} done; see {log(name)}", flush=True)
        return next((n for n, p in running.items() if p.poll() is not None), None)

    try:
        for proc in procs:
            if stopping:
                return 0
            with log(proc.name).open("a") as out:
                out.write(f"\n=== {time.strftime('%Y-%m-%d %H:%M:%S')} {' '.join(proc.argv)}\n")
                out.flush()
                p = subprocess.Popen(proc.argv, stdout=out, stderr=subprocess.STDOUT,
                                     stdin=subprocess.DEVNULL, start_new_session=True)
            (oneshots if proc.oneshot else running)[proc.name] = p
            if on_start:
                on_start(proc.name, p.pid)
            if proc.ready is not None:
                deadline = time.monotonic() + ready_timeout
                while not proc.ready():
                    if stopping:
                        return 0
                    if (name := died()) is not None:
                        print(f"{name} exited while starting; see {log(name)}", flush=True)
                        return 1
                    if time.monotonic() > deadline:
                        print(f"{proc.name} did not get ready in {ready_timeout:.0f}s; "
                              f"see {log(proc.name)}", flush=True)
                        return 1
                    time.sleep(0.2)
            print(f"{proc.name} started" + (f": {proc.note}" if proc.note else ""), flush=True)

        while not stopping:
            if (name := died()) is not None:
                code = running[name].returncode
                print(f"{name} exited (code {code}); stopping everything. See {log(name)}", flush=True)
                return 1
            time.sleep(0.5)
        return 0
    finally:
        _stop({**running, **oneshots})
        for s, handler in previous.items():
            signal.signal(s, handler)


def main() -> int:
    from dotenv import load_dotenv

    load_dotenv(".env.local")
    load_dotenv(".env")
    os.environ.setdefault("CI_TRIAGE_CONCURRENCY", "1")
    if problems := preflight(os.environ):
        for problem in problems:
            print(f"cannot start: {problem}")
        return 2
    print("starting; Ctrl-C stops everything", flush=True)
    code = run(plan(os.environ, Path(sys.executable).parent), Path(".ci-triage/logs"))
    print("stopped", flush=True)
    return code


if __name__ == "__main__":
    sys.exit(main())
