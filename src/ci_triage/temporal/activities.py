"""The triage workflow's side effects, one activity per step.

Activities are where everything non-deterministic lives: GitHub, the model,
the clock, the disk. Each one takes and returns a model from `contracts`, and
none of them raises anything but a typed `ApplicationError` whose `type` is a
`FailureKind`. The retry policies in `workflow.py` decide on that type alone,
so "is this worth retrying" has one answer, in `failures.classify`.
"""

from __future__ import annotations

import asyncio
import functools
import logging
from collections.abc import Awaitable, Callable
from pathlib import Path

from temporalio import activity
from temporalio.exceptions import ApplicationError

from ci_triage.failures import classify
from ci_triage.github import load_fixture, save_fixture
from ci_triage.service import GitHubPipeline, Settings
from ci_triage.temporal.contracts import (
    Capture,
    CitationCheck,
    Citations,
    DiagnoseRequest,
    Diagnosis,
    Posted,
    PostRequest,
    ReproduceRequest,
    Reproduction,
    RunRef,
    VerifyRequest,
)

log = logging.getLogger("ci_triage.temporal")

#: How often a long activity tells the server it is alive. The workflow's
#: heartbeat timeout is a few times this: a worker killed mid-triage is noticed
#: after that long, not after the whole start-to-close budget.
HEARTBEAT_EVERY = 5.0
#: Every activity heartbeats, short ones included. Without it a worker that dies
#: mid-post is noticed only when the step's start-to-close timeout runs out:
#: the chaos harness measured 122 s for a comment GitHub already had.


def typed[**P, R](fn: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R]]:
    """Turn whatever an activity raises into one typed, classified failure."""

    @functools.wraps(fn)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        try:
            return await fn(*args, **kwargs)
        except ApplicationError:
            raise
        except Exception as exc:
            f = classify(exc)
            log.warning("%s failed: %s", fn.__name__, f)
            raise ApplicationError(
                str(f),
                f,
                type=f.kind.value,
                non_retryable=not f.retryable,
                next_retry_delay=f.retry_after,
            ) from exc

    return wrapper


async def _with_heartbeat[R](fn: Callable[[], R]) -> R:
    """Run blocking work on a thread, heartbeating while it runs."""
    task = asyncio.ensure_future(asyncio.to_thread(fn))
    while True:
        done, _ = await asyncio.wait({task}, timeout=HEARTBEAT_EVERY)
        if done:
            return task.result()
        activity.heartbeat()


class Activities:
    """Bound to one service configuration; registered with the worker as methods."""

    def __init__(self, settings: Settings, pipeline: GitHubPipeline | None = None):
        self.settings = settings
        self.pipeline = pipeline or GitHubPipeline(settings)

    def _capture_dir(self, ref: RunRef) -> Path:
        # Keyed on the attempt: a re-run must never overwrite the capture an
        # earlier attempt's verdict was checked against.
        return self.settings.capture_root / f"attempt-{ref.run_attempt}"

    @activity.defn(name="capture")
    @typed
    async def capture(self, ref: RunRef) -> Capture:
        owner, repo = ref.owner_repo

        def fetch() -> Path:
            with self.pipeline._client(ref) as client:
                return save_fixture(client, owner, repo, ref.run_id, root=self._capture_dir(ref),
                                    overwrite=True)

        fixture = await _with_heartbeat(fetch)
        run, _, _ = load_fixture(fixture)
        return Capture(ref=ref, fixture=str(fixture), run=run)

    @activity.defn(name="diagnose")
    @typed
    async def diagnose(self, req: DiagnoseRequest) -> Diagnosis:
        from ci_triage.agent import triage
        from ci_triage.sandbox import make_sandbox

        s = self.settings
        sandbox = (make_sandbox(s.sandbox, image=s.sandbox_image)
                   if req.sandbox and s.sandbox else None)
        result = await _with_heartbeat(
            lambda: triage(req.capture.fixture, model=req.model, trace=s.trace, sandbox=sandbox)
        )
        u = result.usage
        return Diagnosis(
            verdict=result.verdict,
            route=result.route,
            route_reason=result.route_reason,
            trail=list(result.trail),
            cached=result.cached,
            requests=u.requests if u else None,
            input_tokens=u.input_tokens if u else None,
            output_tokens=u.output_tokens if u else None,
        )

    @activity.defn(name="verify_citations")
    @typed
    async def verify_citations(self, req: VerifyRequest) -> Citations:
        """Look every quote up in the captured log. Never cached, never skipped:
        this is what decides whether a comment may be posted."""
        from ci_triage.agent import check_evidence
        from ci_triage.tools import TriageContext

        checks = check_evidence(TriageContext(Path(req.fixture)), req.verdict)
        return Citations(checks=[CitationCheck(evidence=c.evidence, ok=c.ok, reason=c.reason)
                                 for c in checks])

    @activity.defn(name="reproduce")
    @typed
    async def reproduce(self, req: ReproduceRequest) -> Reproduction:
        """Rerun the failing step at the run's commit, in the sandbox."""
        from ci_triage.sandbox import make_sandbox
        from ci_triage.tools import TriageContext

        s = self.settings
        if not s.sandbox:
            return Reproduction(ran=False, summary="no sandbox configured")
        ctx = TriageContext(Path(req.capture.fixture))
        command = req.command or ctx.failing_command()
        if not command:
            return Reproduction(ran=False, summary="the failing step ran an action, not a script")
        # The failing job's earlier steps, replayed first: they install what
        # the failing command needs. Only for the job's own failing command.
        setup = "" if req.command else ctx.failing_setup()
        sandbox = make_sandbox(s.sandbox, image=s.sandbox_image)
        run = req.capture.run
        r = await _with_heartbeat(lambda: sandbox.run(
            f"https://github.com/{run.repository.full_name}", run.head_sha, command,
            setup=setup))
        return Reproduction(ran=r.ran, reproduced=r.ran and not r.passed, summary=r.outcome())

    @activity.defn(name="find_pulls")
    @typed
    async def find_pulls(self, capture: Capture) -> list[int]:
        return await _with_heartbeat(
            lambda: self.pipeline.pulls(capture.ref, capture.run))  # type: ignore[arg-type]

    @activity.defn(name="post_comment")
    @typed
    async def post_comment(self, req: PostRequest) -> Posted:
        """Upsert the comment on every PR. Safe to retry: the marker turns a
        second attempt into an edit of the comment the first one left."""
        urls: list[str] = []
        for n in req.pulls:
            post = functools.partial(self.pipeline.post, req.ref, n, req.body, req.marker)
            urls.append(await _with_heartbeat(post))
        return Posted(urls=urls)

    def all(self) -> list[Callable]:
        return [self.capture, self.diagnose, self.verify_citations, self.reproduce,
                self.find_pulls, self.post_comment]
