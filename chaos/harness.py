"""Systems under test, and the scenarios that try to break them.

A system under test (`SUT`) is started as real processes, pointed at the fakes,
and driven only through what production has: signed webhooks in, signals to its
processes. Every scenario then reads its verdict off the fakes. So a scenario
written against the SQLite service runs unchanged against the Temporal rebuild,
and the two reports can be put side by side.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import os
import shutil
import signal
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

import httpx

from chaos.fakes import FIRST_RUN_ID, FakeGitHub, FakeModel, free_port

SECRET = "chaos-webhook-secret"
ROOT = Path(__file__).resolve().parent.parent
BIN = ROOT / ".venv" / "bin"


# --------------------------------------------------------------------------
# Systems under test
# --------------------------------------------------------------------------


class SUT(Protocol):
    name: str

    def start(self) -> None: ...
    def stop(self) -> None: ...
    def kill_worker(self) -> None:
        """SIGKILL whatever process is doing the triage, mid-flight."""
    def restart_worker(self) -> None: ...
    def kill_intake(self) -> None:
        """Make the webhook endpoint unreachable."""
    def restart_intake(self) -> None: ...
    def webhook_url(self) -> str: ...
    def status_of(self, run_id: int) -> str | None:
        """The service's own word on a run, for the report; never for a verdict."""


def _base_env(github: FakeGitHub, model: FakeModel) -> dict[str, str]:
    """A clean environment: nothing from this shell (no real keys) leaks in."""
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", "/tmp"),
        "PYDANTIC_AI_NO_BANNER": "1",
        "GITHUB_WEBHOOK_SECRET": SECRET,
        "GITHUB_TOKEN": "fake-token",
        "GITHUB_API_URL": github.url,
        "OPENAI_BASE_URL": model.url,
        "OPENAI_API_KEY": "fake-key",
        "CI_TRIAGE_MODEL": "openai-chat:fake-model",
        "CI_TRIAGE_POST_COMMENTS": "1",
    }


def _wait_http(url: str, timeout: float = 30) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if httpx.get(url, timeout=1).status_code < 500:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.1)
    raise RuntimeError(f"{url} did not come up within {timeout}s")


class Proc:
    """One child process in its own session, so a kill takes its children too."""

    def __init__(self, name: str, argv: list[str], env: dict[str, str], cwd: Path):
        self.name, self.argv, self.env, self.cwd = name, argv, env, cwd
        self.popen: subprocess.Popen | None = None
        self.log = cwd / f"{name}.log"

    def start(self) -> None:
        out = self.log.open("ab")
        self.popen = subprocess.Popen(self.argv, env=self.env, cwd=self.cwd, stdout=out,
                                      stderr=subprocess.STDOUT, start_new_session=True)

    def kill(self, sig: int = signal.SIGKILL) -> None:
        if self.popen is not None and self.popen.poll() is None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(self.popen.pid, sig)
            self.popen.wait(timeout=15)
        self.popen = None

    @property
    def alive(self) -> bool:
        return self.popen is not None and self.popen.poll() is None


@dataclass
class ServiceSUT:
    """Today's service: one process holding the webhook handler, the SQLite
    queue and the single worker thread. Killing the worker kills intake too."""

    github: FakeGitHub
    model: FakeModel
    workdir: Path
    name: str = "sqlite-service"
    port: int = field(default_factory=free_port)

    def __post_init__(self) -> None:
        env = _base_env(self.github, self.model) | {
            "CI_TRIAGE_DB": str(self.workdir / "service.db"),
            "CI_TRIAGE_CAPTURES": str(self.workdir / "runs"),
        }
        argv = [str(BIN / "ci-triage"), "serve", "--port", str(self.port)]
        self.proc = Proc("service", argv, env, self.workdir)

    def start(self) -> None:
        self.proc.start()
        _wait_http(f"http://127.0.0.1:{self.port}/healthz")

    def stop(self) -> None:
        self.proc.kill(signal.SIGTERM)

    def kill_worker(self) -> None:
        self.proc.kill()

    restart_worker = start
    kill_intake = kill_worker
    restart_intake = start

    def webhook_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/webhook"

    def status_of(self, run_id: int) -> str | None:
        try:
            rows = httpx.get(f"http://127.0.0.1:{self.port}/runs", params={"limit": 500},
                             timeout=5).json()
        except httpx.HTTPError:
            return None
        found = [r for r in rows if r["run_id"] == run_id]
        return found[0]["status"] if found else None


def temporal_cli() -> Path:
    """The Temporal CLI, whose `server start-dev` is a single-binary server.

    Taken from `TEMPORAL_CLI`, or `temporal` on PATH. Not downloaded on the
    fly: install it once (https://docs.temporal.io/cli#install).
    """
    if env := os.environ.get("TEMPORAL_CLI"):
        return Path(env)
    if found := shutil.which("temporal"):
        return Path(found)
    raise RuntimeError("no Temporal CLI: install it (https://docs.temporal.io/cli#install) "
                       "or set TEMPORAL_CLI to its path")


@dataclass
class TemporalSUT:
    """The rebuild: a Temporal server, the webhook intake and a worker, as three
    processes. Killing the worker leaves intake up; killing intake leaves the
    work in flight alone."""

    github: FakeGitHub
    model: FakeModel
    workdir: Path
    name: str = "temporal"
    port: int = field(default_factory=free_port)
    temporal_port: int = field(default_factory=free_port)

    def __post_init__(self) -> None:
        address = f"127.0.0.1:{self.temporal_port}"
        env = _base_env(self.github, self.model) | {
            "TEMPORAL_ADDRESS": address,
            "CI_TRIAGE_CAPTURES": str(self.workdir / "runs"),
        }
        self.server = Proc("temporal", [
            str(temporal_cli()), "server", "start-dev", "--headless",
            "--ip", "127.0.0.1", "--port", str(self.temporal_port),
            "--db-filename", str(self.workdir / "temporal.db"), "--log-level", "warn",
        ], env, self.workdir)
        self.api = Proc("api", [str(BIN / "ci-triage"), "serve", "--engine", "temporal",
                                "--port", str(self.port)], env, self.workdir)
        self.worker = Proc("worker", [str(BIN / "ci-triage"), "worker"], env, self.workdir)

    def start(self) -> None:
        self.server.start()
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", self.temporal_port), timeout=1):
                    break
            except OSError:
                time.sleep(0.2)
        self.api.start()
        _wait_http(f"http://127.0.0.1:{self.port}/healthz", timeout=60)
        self.worker.start()

    def stop(self) -> None:
        for p in (self.worker, self.api, self.server):
            p.kill(signal.SIGTERM)

    def kill_worker(self) -> None:
        self.worker.kill()

    def restart_worker(self) -> None:
        self.worker.start()

    def kill_intake(self) -> None:
        self.api.kill()

    def restart_intake(self) -> None:
        self.api.start()
        _wait_http(f"http://127.0.0.1:{self.port}/healthz", timeout=60)

    def webhook_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/webhook"

    def status_of(self, run_id: int) -> str | None:
        try:
            rows = httpx.get(f"http://127.0.0.1:{self.port}/runs", params={"limit": 500},
                             timeout=10).json()
        except httpx.HTTPError:
            return None
        found = [r for r in rows if r.get("run_id") == run_id]
        return found[0].get("status") if found else None


SUTS: dict[str, Callable[[FakeGitHub, FakeModel, Path], SUT]] = {
    "sqlite-service": lambda g, m, d: ServiceSUT(g, m, d),
    "temporal": lambda g, m, d: TemporalSUT(g, m, d),
}


# --------------------------------------------------------------------------
# Driving it
# --------------------------------------------------------------------------


def deliver(sut: SUT, github: FakeGitHub, run_id: int, *, delivery: str | None = None) -> int | str:
    """Send one signed `workflow_run.completed` delivery, as GitHub would.

    Returns the HTTP status, or the name of the connection error. GitHub does
    not redeliver a failed delivery on its own, so an error here is a lost run
    unless someone presses "Redeliver".
    """
    body = json.dumps({
        "action": "completed",
        "workflow_run": github.run_payload(run_id),
        "installation": None,
    }).encode()
    sig = "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
    headers = {
        "X-GitHub-Event": "workflow_run",
        "X-GitHub-Delivery": delivery or str(uuid.uuid4()),
        "X-Hub-Signature-256": sig,
        "Content-Type": "application/json",
    }
    try:
        return httpx.post(sut.webhook_url(), content=body, headers=headers, timeout=10).status_code
    except httpx.HTTPError as exc:
        return type(exc).__name__


def wait_for(predicate: Callable[[], bool], timeout: float, step: float = 0.2) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return predicate()


@dataclass
class Result:
    scenario: str
    question: str
    expected: str
    observed: dict
    verdict: str  # "held" | "broke"
    notes: list[str] = field(default_factory=list)
    seconds: float = 0.0


@dataclass
class World:
    sut: SUT
    github: FakeGitHub
    model: FakeModel
    next_run: int = FIRST_RUN_ID

    def new_run(self) -> int:
        self.next_run += 1
        return self.next_run

    def comments(self, run_id: int) -> int:
        return len(self.github.comments_on(run_id))

    def settle(self, run_ids: list[int], timeout: float, quiet: float = 3.0) -> bool:
        """Wait until every run has its comment, then a little longer so a
        duplicate has time to show up."""
        ok = wait_for(lambda: all(self.comments(r) >= 1 for r in run_ids), timeout)
        time.sleep(quiet)
        return ok


#: Model requests one triage of the fixture takes when nothing goes wrong:
#: read the logs, then answer.
CLEAN_REQUESTS = 2


# --------------------------------------------------------------------------
# Scenarios
# --------------------------------------------------------------------------


def duplicate_webhooks(w: World) -> Result:
    """The same run reported 25 times at once: 20 copies of one delivery and 5
    distinct deliveries about the same run attempt."""
    run = w.new_run()
    same = str(uuid.uuid4())
    codes: list[int | str] = []
    lock = threading.Lock()

    def send(delivery: str) -> None:
        code = deliver(w.sut, w.github, run, delivery=delivery)
        with lock:
            codes.append(code)

    threads = [threading.Thread(target=send, args=(same,)) for _ in range(20)]
    threads += [threading.Thread(target=send, args=(str(uuid.uuid4()),)) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    settled = w.settle([run], timeout=60)
    observed = {
        "deliveries": len(codes),
        "accepted_http": sum(1 for c in codes if c == 200),
        "comments": w.comments(run),
        "model_requests": w.model.served(),
        "status": w.sut.status_of(run),
    }
    held = settled and observed["comments"] == 1 and observed["model_requests"] == CLEAN_REQUESTS
    return Result("duplicate-webhooks", "Does a run reported 25 times get triaged and posted once?",
                  f"1 comment, {CLEAN_REQUESTS} model requests", observed,
                  "held" if held else "broke")


def kill_mid_triage(w: World) -> Result:
    """SIGKILL the worker while the model is answering its first request."""
    w.model.delay = 3.0
    run = w.new_run()
    w.model.request_seen.clear()
    deliver(w.sut, w.github, run)
    w.model.request_seen.wait(30)
    time.sleep(1.0)  # in the middle of a 3 s answer
    killed_at = time.monotonic()
    w.sut.kill_worker()
    w.sut.restart_worker()
    settled = w.settle([run], timeout=120)
    recovered = time.monotonic() - killed_at
    w.model.delay = 0.0
    observed = {
        "comments": w.comments(run),
        "model_requests": w.model.served(),
        "wasted_requests": w.model.served() - CLEAN_REQUESTS,
        "seconds_kill_to_comment": round(recovered, 1),
        "status": w.sut.status_of(run),
    }
    held = settled and observed["comments"] == 1
    notes = []
    if observed["wasted_requests"] > 0:
        notes.append(f"{observed['wasted_requests']} model request(s) paid twice: the triage "
                     "starts again from scratch after a crash.")
    return Result("kill-mid-triage", "Does a worker killed mid-triage lose the run, or post twice?",
                  "1 comment; the run finishes after restart", observed,
                  "held" if held else "broke", notes)


def kill_after_comment(w: World) -> Result:
    """SIGKILL the worker after GitHub stored the comment but before the
    service heard back: the side effect happened, the record of it did not."""
    w.github.comment_delay = 5.0
    w.github.comment_written.clear()
    run = w.new_run()
    deliver(w.sut, w.github, run)
    w.github.comment_written.wait(60)
    w.sut.kill_worker()
    killed_at = time.monotonic()
    w.github.comment_delay = 0.0
    before = w.model.served()
    w.sut.restart_worker()
    settled = w.settle([run], timeout=60, quiet=5)
    # The comment exists either way; what differs is how long the service takes
    # to learn its own post went through, and whether it posts again meanwhile.
    recorded = wait_for(lambda: w.sut.status_of(run) == "posted", timeout=240, step=1.0)
    c = w.github.comments_on(run)
    observed = {
        "comments": len(c),
        "edits_of_the_one_comment": sum(x.edits for x in c),
        "model_requests_after_restart": w.model.served() - before,
        "seconds_kill_to_recorded_posted": round(time.monotonic() - killed_at, 1)
        if recorded else None,
        "status": w.sut.status_of(run),
    }
    held = settled and recorded and len(w.github.comments_on(run)) == 1
    return Result("kill-after-comment",
                  "A crash between GitHub storing the comment and the service recording it: "
                  "is a second comment posted?",
                  "1 comment, edited in place on retry", observed, "held" if held else "broke")


def webhook_while_down(w: World) -> Result:
    """A delivery that arrives while the process doing the triage restarts.

    For the SQLite service that process is also the webhook handler. For the
    Temporal rebuild it is only the worker; intake stays up.
    """
    w.sut.kill_worker()
    run = w.new_run()
    code = deliver(w.sut, w.github, run)
    time.sleep(3)
    w.sut.restart_worker()
    settled = w.settle([run], timeout=30, quiet=0)
    observed = {"delivery_response": code, "comments": w.comments(run),
                "status": w.sut.status_of(run)}
    held = settled and observed["comments"] == 1
    notes = [] if held else [
        "GitHub does not retry a failed delivery on its own. The run is lost until a person "
        "redelivers it from the App's settings."]
    return Result("webhook-while-down",
                  "Is a failed run reported while the worker restarts lost?",
                  "the run is still triaged once the service is back", observed,
                  "held" if held else "broke", notes)


def model_outage(w: World, *, outage: float = 60.0) -> Result:
    """The provider answers 503 for a minute, then recovers."""
    run = w.new_run()
    w.model.fail_with, w.model.fail_until = 503, time.monotonic() + outage
    start = time.monotonic()
    deliver(w.sut, w.github, run)
    recovered_at = start + outage
    settled = w.settle([run], timeout=outage + 600, quiet=1)
    w.model.fail_with = None
    after = time.monotonic() - recovered_at
    observed = {
        "outage_seconds": outage,
        "refused_requests": w.model.refused(),
        "comments": w.comments(run),
        "seconds_from_recovery_to_comment": round(after, 1) if settled else None,
        "status": w.sut.status_of(run),
    }
    held = settled and observed["comments"] == 1
    return Result("model-outage-503", "After a minute of 503s, how long until the run is triaged?",
                  "triaged soon after the provider recovers", observed,
                  "held" if held else "broke")


def model_unreachable(w: World, *, outage: float = 30.0) -> Result:
    """The provider's host does not answer at all: connection refused."""
    run = w.new_run()
    w.model.cut()
    start = time.monotonic()
    deliver(w.sut, w.github, run)
    time.sleep(outage)
    w.model.restore()
    settled = w.settle([run], timeout=420, quiet=1)
    observed = {
        "outage_seconds": outage,
        "comments": w.comments(run),
        "seconds_from_recovery_to_comment": round(time.monotonic() - start - outage, 1)
        if settled else None,
        "status": w.sut.status_of(run),
    }
    held = settled and observed["comments"] == 1
    notes = [] if held else [
        "A connection error is not an HTTP status, so it is not recognised as an outage: the "
        "run is failed for good after 30 seconds of network trouble."]
    return Result("model-unreachable", "If the provider cannot be reached for 30 s, is the run lost?",
                  "the run is retried and triaged once the provider is back", observed,
                  "held" if held else "broke", notes)


#: Longer than the 60 s the OpenAI SDK will sleep through on its own for a
#: `retry-after`, so what is measured is the service's handling, not the SDK's.
QUOTA_WINDOW = 90.0


def model_quota(w: World) -> Result:
    """The provider answers 429 with `retry-after: 90`, and has quota again 90 s later."""
    run = w.new_run()
    start = time.monotonic()
    w.model.fail_with, w.model.fail_until = 429, start + QUOTA_WINDOW
    deliver(w.sut, w.github, run)
    settled = w.settle([run], timeout=QUOTA_WINDOW + 150, quiet=0)
    w.model.fail_with = None
    observed = {"quota_back_after_seconds": QUOTA_WINDOW, "comments": w.comments(run),
                "seconds_from_quota_back_to_comment":
                    round(time.monotonic() - start - QUOTA_WINDOW, 1) if settled else None,
                "status": w.sut.status_of(run), "refused_requests": w.model.refused()}
    held = settled and observed["comments"] == 1
    notes = [] if held else [
        "Not a failure as such: a 429 parks the run for 30 minutes whatever the provider's "
        "retry-after says, so a quota back after 90 s still costs the run half an hour."]
    return Result("model-quota-429",
                  "With quota back after 90 s (and retry-after saying so), is the run triaged "
                  "within the next 2.5 min?",
                  "triaged soon after the quota is back", observed,
                  "held" if held else "broke", notes)


def burst(w: World, *, runs: int = 30, delay: float = 0.5) -> Result:
    """Thirty failed runs reported in the same second."""
    w.model.delay = delay
    ids = [w.new_run() for _ in range(runs)]
    sent: dict[int, float] = {}
    first: dict[int, float] = {}
    before = w.model.served()

    def watch() -> None:
        while len(first) < runs:
            for r in ids:
                if r not in first and w.comments(r):
                    first[r] = time.monotonic()
            time.sleep(0.1)

    watcher = threading.Thread(target=watch, daemon=True)
    watcher.start()
    for r in ids:
        sent[r] = time.monotonic()
        deliver(w.sut, w.github, r)
    settled = w.settle(ids, timeout=runs * 30)
    w.model.delay = 0.0
    lat = sorted(first[r] - sent[r] for r in ids if r in first)
    observed = {
        "runs": runs,
        "model_delay_seconds": delay,
        "commented": sum(1 for r in ids if w.comments(r) >= 1),
        "double_commented": sum(1 for r in ids if w.comments(r) > 1),
        "model_requests": w.model.served() - before,
        "latency_p50": round(statistics.median(lat), 1) if lat else None,
        "latency_p95": round(lat[int(len(lat) * 0.95) - 1], 1) if lat else None,
        "latency_max": round(lat[-1], 1) if lat else None,
        "makespan_seconds": round(max(first.values()) - min(sent.values()), 1) if first else None,
    }
    held = settled and observed["double_commented"] == 0 and observed["commented"] == runs
    return Result("burst-30", "Thirty runs at once: all triaged once, and how fast?",
                  "30 comments, none doubled", observed, "held" if held else "broke")


SCENARIOS: dict[str, Callable[[World], Result]] = {
    "duplicate-webhooks": duplicate_webhooks,
    "kill-mid-triage": kill_mid_triage,
    "kill-after-comment": kill_after_comment,
    "webhook-while-down": webhook_while_down,
    "model-unreachable": model_unreachable,
    "model-quota-429": model_quota,
    "model-outage-503": model_outage,
    "burst-30": burst,
}


def run_scenario(sut_name: str, scenario: str, scratch: Path) -> Result:
    """Each scenario gets fresh fakes, a fresh service and an empty database."""
    workdir = Path(tempfile.mkdtemp(prefix=f"{sut_name}-{scenario}-", dir=scratch))
    github, model = FakeGitHub(), FakeModel()
    github.start()
    model.start()
    sut = SUTS[sut_name](github, model, workdir)
    sut.start()
    started = time.monotonic()
    try:
        result = SCENARIOS[scenario](World(sut, github, model))
    finally:
        sut.stop()
        model.cut()
        github.stop()
    result.seconds = round(time.monotonic() - started, 1)
    if result.verdict == "held":
        shutil.rmtree(workdir, ignore_errors=True)
    else:
        print(f"    logs kept in {workdir}", flush=True)
    return result


def report(sut_name: str, results: list[Result]) -> str:
    lines = [f"# Failure tests: {sut_name}", "",
             "| scenario | expected | held? | observed |", "| --- | --- | --- | --- |"]
    for r in results:
        obs = ", ".join(f"{k}={v}" for k, v in r.observed.items())
        lines.append(f"| `{r.scenario}` | {r.expected} | **{r.verdict}** | {obs} |")
    lines.append("")
    for r in results:
        if r.notes:
            lines.append(f"- `{r.scenario}`: " + " ".join(r.notes))
    return "\n".join(lines) + "\n"


def main(argv: list[str]) -> int:
    import argparse

    p = argparse.ArgumentParser(prog="python -m chaos")
    p.add_argument("--sut", default="sqlite-service", choices=sorted(SUTS))
    p.add_argument("--only", nargs="*", choices=sorted(SCENARIOS))
    p.add_argument("--scratch", type=Path, default=Path(tempfile.gettempdir()) / "ci-triage-chaos")
    p.add_argument("--out", type=Path, default=ROOT / "reports" / "chaos")
    args = p.parse_args(argv)
    args.scratch.mkdir(parents=True, exist_ok=True)
    args.out.mkdir(parents=True, exist_ok=True)

    results = []
    for name in args.only or list(SCENARIOS):
        print(f"--- {name}", flush=True)
        r = run_scenario(args.sut, name, args.scratch)
        print(f"    {r.verdict}: {json.dumps(r.observed)}  ({r.seconds}s)", flush=True)
        for n in r.notes:
            print(f"    note: {n}", flush=True)
        results.append(r)

    stamp = time.strftime("%Y-%m-%d")
    (args.out / f"{args.sut}-{stamp}.json").write_text(json.dumps(
        [r.__dict__ for r in results], indent=2))
    (args.out / f"{args.sut}-{stamp}.md").write_text(report(args.sut, results))
    print(f"wrote {args.out}/{args.sut}-{stamp}.md")
    return 0 if all(r.verdict == "held" for r in results) else 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main(sys.argv[1:]))
