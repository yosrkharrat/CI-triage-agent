"""A fake GitHub and a fake model, for driving the real service from outside.

The failure harness runs the system under test as it runs in production (its
own processes, its own database) and replaces only the two things it talks to.
Every outcome is read off these fakes rather than out of the service: how many
comments landed on each pull request, and how many model requests were paid
for. That is what lets the same scenarios score the SQLite service and its
Temporal rebuild without either one marking its own homework.

Both fakes run in the harness process, each on its own uvicorn server in a
thread, so a scenario can change their behaviour mid-run (slow the model, make
it answer 503, close its port) and wait on what they saw.
"""

from __future__ import annotations

import io
import json
import socket
import threading
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, RedirectResponse, Response
from starlette.routing import Route

FIXTURE = Path(__file__).resolve().parent.parent / "fixtures" / "sweep__30005725094"
OWNER, REPO = "acme", "widgets"
FIRST_RUN_ID = 7_000_000_000

#: The two citations a verdict on this fixture's log can rest on. Both are
#: verified by `verify_evidence`, so a verdict carrying them is postable.
EVIDENCE = [
    {
        "job_name": "build (ubuntu-22.04)",
        "log_path": "2_build (ubuntu-22.04).txt",
        "line_start": 1994,
        "line_end": 1994,
        "quote": "Couldn't find release with tag v0.1.0. Creating one.",
        "why": "tauri-action tried to create a release because none existed for the tag.",
    },
    {
        "job_name": "build (ubuntu-22.04)",
        "log_path": "2_build (ubuntu-22.04).txt",
        "line_start": 1995,
        "line_end": 1995,
        "quote": "##[error]Resource not accessible by integration - "
        "https://docs.github.com/rest/releases/releases#create-a-release",
        "why": "The API refused the release: the workflow token lacks permission.",
    },
]

VERDICT = {
    "category": "infra",
    "confidence": 0.9,
    "summary": "The release step was refused: the workflow token cannot create releases.",
    "reasoning": "The only error is a 403 from the releases API, right after the action "
    "decided to create a release. Nothing in the diff touches the build.",
    "evidence": EVIDENCE,
    "suggested_fix": None,
}


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _Server:
    """A uvicorn server in a thread that can be stopped and started again on
    the same port, which is how the harness cuts the model off the network."""

    def __init__(self, app: Starlette, port: int):
        self.app, self.port = app, port
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> None:
        config = uvicorn.Config(self.app, host="127.0.0.1", port=self.port, log_level="warning",
                                lifespan="off")
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(target=self._server.run, daemon=True)
        self._thread.start()
        deadline = time.monotonic() + 10
        while not self._server.started:
            if time.monotonic() > deadline:
                raise RuntimeError(f"fake server on {self.port} did not start")
            time.sleep(0.02)

    def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
            assert self._thread is not None
            self._thread.join(timeout=10)
            self._server = None


# --------------------------------------------------------------------------
# GitHub
# --------------------------------------------------------------------------


def _logs_zip() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in sorted((FIXTURE / "logs").rglob("*.txt")):
            zf.write(path, path.relative_to(FIXTURE / "logs").as_posix())
    return buf.getvalue()


@dataclass
class Comment:
    id: int
    pr: int
    body: str
    edits: int = 0


@dataclass
class FakeGitHub:
    """Serves one failed run under as many run ids as a scenario asks for."""

    port: int = field(default_factory=free_port)
    #: Seconds to sit on a comment write *after* recording it, before answering.
    #: Opens a window in which the comment exists on GitHub but the service has
    #: not heard back, which is the window a kill scenario aims at.
    comment_delay: float = 0.0

    def __post_init__(self) -> None:
        self._lock = threading.Lock()
        self._run_template = json.loads((FIXTURE / "run.json").read_text())
        self._jobs_template = json.loads((FIXTURE / "jobs.json").read_text())
        self._diff = (FIXTURE / "diff.patch").read_text()
        self._zip = _logs_zip()
        self.comments: list[Comment] = []
        self.comment_posts = 0  # POSTs that created a comment
        self.comment_edits = 0  # PATCHes to an existing one
        self.requests = 0
        self.comment_written = threading.Event()
        routes = [Route("/{path:path}", self._dispatch, methods=["GET", "POST", "PATCH"])]
        self._server = _Server(Starlette(routes=routes), self.port)

    @property
    def url(self) -> str:
        return self._server.url

    def start(self) -> None:
        self._server.start()

    def stop(self) -> None:
        self._server.stop()

    # -- what a scenario reads ---------------------------------------------

    @staticmethod
    def pr_of(run_id: int) -> int:
        return run_id - FIRST_RUN_ID + 1

    @staticmethod
    def sha_of(run_id: int) -> str:
        return f"{run_id:040x}"

    def comments_on(self, run_id: int) -> list[Comment]:
        with self._lock:
            return [c for c in self.comments if c.pr == self.pr_of(run_id)]

    def run_payload(self, run_id: int, attempt: int = 1) -> dict:
        run = json.loads(json.dumps(self._run_template))
        sha = self.sha_of(run_id)
        run.update(
            id=run_id,
            run_attempt=attempt,
            head_sha=sha,
            head_branch=f"feature-{run_id}",
            html_url=f"https://github.com/{OWNER}/{REPO}/actions/runs/{run_id}",
            url=f"{self.url}/repos/{OWNER}/{REPO}/actions/runs/{run_id}",
            pull_requests=[],
        )
        run["repository"] = {
            **run.get("repository", {}),
            "name": REPO,
            "full_name": f"{OWNER}/{REPO}",
            "owner": {**run.get("repository", {}).get("owner", {}), "login": OWNER},
        }
        run["head_commit"] = {**run.get("head_commit", {}), "id": sha}
        return run

    # -- the API -----------------------------------------------------------

    async def _dispatch(self, request: Request) -> Response:
        with self._lock:
            self.requests += 1
        path = "/" + request.path_params["path"]
        parts = path.strip("/").split("/")
        method = request.method
        prefix = ["repos", OWNER, REPO]
        if parts[:3] != prefix:
            if parts[:1] == ["_blob"]:
                return Response(self._zip, media_type="application/zip")
            return JSONResponse({"message": f"fake: no route for {path}"}, 404)
        rest = parts[3:]

        if rest[:2] == ["actions", "runs"] and len(rest) >= 3:
            run_id = int(rest[2])
            if len(rest) == 3:
                return JSONResponse(self.run_payload(run_id))
            if rest[3] == "jobs":
                jobs = json.loads(json.dumps(self._jobs_template))
                for j in jobs["jobs"]:
                    j.update(run_id=run_id, head_sha=self.sha_of(run_id))
                return JSONResponse(jobs)
            if rest[3] == "logs":
                return RedirectResponse(f"{self.url}/_blob/{run_id}.zip", 302)
            if rest[3] == "attempts":
                return JSONResponse(self.run_payload(run_id, int(rest[4])))
        if rest == ["actions", "runs"]:
            return JSONResponse({"total_count": 0, "workflow_runs": []})
        if rest[:2] == ["actions", "workflows"]:
            return JSONResponse({"total_count": 0, "workflow_runs": []})
        if rest[:1] == ["commits"] and len(rest) == 2:
            return PlainTextResponse(self._diff)
        if rest[:1] == ["commits"] and rest[2:] == ["pulls"]:
            run_id = int(rest[1], 16)
            return JSONResponse([{"number": self.pr_of(run_id), "state": "open"}])
        if rest[:1] == ["issues"] and rest[2:] == ["comments"]:
            pr = int(rest[1])
            if method == "GET":
                with self._lock:
                    found = [{"id": c.id, "body": c.body} for c in self.comments if c.pr == pr]
                return JSONResponse(found)
            body = (await request.json())["body"]
            with self._lock:
                c = Comment(id=len(self.comments) + 1, pr=pr, body=body)
                self.comments.append(c)
                self.comment_posts += 1
            return await self._answer_comment(c)
        if rest[:2] == ["issues", "comments"] and method == "PATCH":
            body = (await request.json())["body"]
            with self._lock:
                c = next(c for c in self.comments if c.id == int(rest[2]))
                c.body, c.edits = body, c.edits + 1
                self.comment_edits += 1
            return await self._answer_comment(c)
        return JSONResponse({"message": f"fake: no route for {method} {path}"}, 404)

    async def _answer_comment(self, c: Comment) -> Response:
        import asyncio

        self.comment_written.set()
        if self.comment_delay:
            await asyncio.sleep(self.comment_delay)
        url = f"https://github.com/{OWNER}/{REPO}/pull/{c.pr}#issuecomment-{c.id}"
        return JSONResponse({"id": c.id, "html_url": url, "body": c.body})


# --------------------------------------------------------------------------
# The model
# --------------------------------------------------------------------------


@dataclass
class ModelCall:
    at: float
    outcome: str  # "tool:get_logs", "final", "503", ...


@dataclass
class FakeModel:
    """An OpenAI-compatible chat model that triages the fixture in two turns:
    it reads the logs, then answers with `VERDICT`.

    `delay` is per request. `fail_with` answers every request with that HTTP
    status until `fail_until` (a `time.monotonic()` instant), which is how a
    scenario stages a provider outage or an exhausted quota. `cut()` closes the
    port altogether: the model is not slow or refusing, it is unreachable.
    """

    port: int = field(default_factory=free_port)
    delay: float = 0.0
    fail_with: int | None = None
    fail_until: float = 0.0

    def __post_init__(self) -> None:
        self._lock = threading.Lock()
        self.calls: list[ModelCall] = []
        self.request_seen = threading.Event()
        routes = [Route("/v1/chat/completions", self._complete, methods=["POST"]),
                  Route("/chat/completions", self._complete, methods=["POST"])]
        self._server = _Server(Starlette(routes=routes), self.port)

    @property
    def url(self) -> str:
        return f"{self._server.url}/v1"

    def start(self) -> None:
        self._server.start()

    def cut(self) -> None:
        self._server.stop()

    def restore(self) -> None:
        self._server.start()

    def served(self) -> int:
        """Requests answered with a completion: the ones a real provider bills."""
        with self._lock:
            return sum(1 for c in self.calls if not c.outcome.isdigit())

    def refused(self) -> int:
        with self._lock:
            return sum(1 for c in self.calls if c.outcome.isdigit())

    def _record(self, outcome: str) -> int:
        with self._lock:
            self.calls.append(ModelCall(time.monotonic(), outcome))
            index = len(self.calls) - 1
        self.request_seen.set()
        return index

    async def _complete(self, request: Request) -> Response:
        import asyncio

        body = await request.json()
        if self.fail_with is not None and time.monotonic() < self.fail_until:
            self._record(str(self.fail_with))
            message = "rate limit reached" if self.fail_with == 429 else "service unavailable"
            # Like Groq and OpenAI, a 429 says when the bucket refills.
            headers = ({"retry-after": str(max(1, round(self.fail_until - time.monotonic())))}
                       if self.fail_with == 429 else None)
            return JSONResponse({"error": {"message": f"fake: {message}", "type": "fake"}},
                                self.fail_with, headers=headers)
        mine = self._record("pending")
        if self.delay:
            await asyncio.sleep(self.delay)

        tools = [t["function"]["name"] for t in body.get("tools") or []]
        has_read = any(m.get("role") == "tool" for m in body.get("messages", []))
        if not has_read and "get_logs" in tools:
            name, args = "get_logs", {}
        else:
            name = next(t for t in tools if t not in {"get_logs", "get_diff", "test_history",
                                                        "reproduce"})
            args = VERDICT
        with self._lock:
            self.calls[mine] = ModelCall(self.calls[mine].at, f"tool:{name}")
        return JSONResponse({
            "id": f"chatcmpl-{len(self.calls)}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": body.get("model", "fake"),
            "choices": [{
                "index": 0,
                "finish_reason": "tool_calls",
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [{
                        "id": f"call_{len(self.calls)}",
                        "type": "function",
                        "function": {"name": name, "arguments": json.dumps(args)},
                    }],
                },
            }],
            "usage": {"prompt_tokens": 6000, "completion_tokens": 400, "total_tokens": 6400},
        })
