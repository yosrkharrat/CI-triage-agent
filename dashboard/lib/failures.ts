import { isMoving, runTrack } from "@/lib/progress";
import { type ConnectedRepo, type Delegation, OPEN_DELEGATION, type RunRecord } from "@/lib/types";

/**
 * How a failed run reads in the feed: what it was (its PR or commit), and
 * where its fix stands. Pure, from what the service reports.
 */

/** The run's PR title, else its commit's first line, else its number. */
export function headline(r: RunRecord): string {
  const s = r.run;
  return s?.title || s?.commit_message?.split("\n")[0] || `run #${r.run_id}`;
}

export function prNumber(r: RunRecord): number | null {
  return r.run?.pull_requests[0] ?? null;
}

export type FixTone = "ok" | "warn" | "bad" | "active" | "muted";

/** Where the fix stands, in a few words, and in which tone. */
export type FixState = { tone: FixTone; label: string; detail: string | null };

export function fixState(r: RunRecord, d: Delegation | undefined): FixState {
  if (isMoving(r) && !r.verdict) {
    const doing = runTrack(r).notes.findLast((n) => n !== null);
    return { tone: "active", label: "Investigating", detail: doing ?? null };
  }
  if (r.status === "failed") {
    // The card's sentence already carries the error.
    return { tone: "bad", label: "The triage stopped", detail: null };
  }
  if (d) {
    const pr = d.fix_pr ? `fix PR #${d.fix_pr}` : d.fix_branch;
    switch (d.status) {
      case "fixed":
        return { tone: "ok", label: "Fixed by Claude", detail: `${pr} · its CI is green` };
      case "dispatched":
      case "approved":
      case "retry":
        return { tone: "active", label: "Claude is fixing it", detail: `attempt ${d.attempt || 1} of ${d.max_attempts}` };
      case "proposed":
        return { tone: "warn", label: "A fix is ready for Claude", detail: "waiting for you to send it" };
      case "gave_up":
        return { tone: "bad", label: "Claude could not fix it", detail: d.closed_reason ?? d.error };
      default:
        return { tone: "muted", label: `Fix ${d.status.replace("_", " ")}`, detail: d.closed_reason };
    }
  }
  const fix = r.review_edit?.suggested_fix ?? r.verdict?.suggested_fix;
  if (r.status === "awaiting_review") {
    return {
      tone: "warn",
      label: fix ? "Fix suggested · waiting for you" : "Waiting for you",
      detail: r.evidence_ok === false ? "a quoted line is not in the log" : (fix ?? r.reason),
    };
  }
  if (fix) return { tone: "ok", label: "Fix suggested", detail: fix };
  if (r.verdict) {
    const hint = r.verdict.category === "flaky" || r.verdict.category === "infra" ? "re-running should clear it" : null;
    return { tone: "muted", label: "No code change needed", detail: hint };
  }
  return { tone: "muted", label: r.status.replace("_", " "), detail: r.reason };
}

/**
 * A run waits on a person: its verdict, or the fix it would hand to Claude.
 * Not once Claude's fix has landed: a re-run's verdict waiting then is about a
 * failure that is already gone.
 */
export function needsYou(r: RunRecord, d: Delegation | undefined): boolean {
  if (d?.status === "fixed") return false;
  return r.status === "awaiting_review" || d?.status === "proposed";
}

/** Each run's delegation, by the failed run it fixes. */
export function byOrigin(delegations: Delegation[]): Map<number, Delegation> {
  const out = new Map<number, Delegation>();
  for (const d of delegations) {
    const had = out.get(d.origin_run);
    // The open one wins over an older closed one on the same run.
    if (!had || (OPEN_DELEGATION.includes(d.status) && !OPEN_DELEGATION.includes(had.status))) {
      out.set(d.origin_run, d);
    }
  }
  return out;
}

export type RepoHealth = {
  repo: string;
  connected: boolean;
  failedToday: number;
  needsYou: number;
  fixed: number;
  last: RunRecord | null;
};

/** One card per repository: the connected ones, then any other seen in runs. */
export function repoHealth(
  repos: ConnectedRepo[],
  runs: RunRecord[],
  delegations: Map<number, Delegation>,
  now = Date.now(),
): RepoHealth[] {
  const names = [...repos.map((r) => r.repo)];
  for (const r of runs) if (!names.includes(r.repo)) names.push(r.repo);
  const connected = new Set(repos.map((r) => r.repo));
  return names.map((repo) => {
    const mine = runs.filter((r) => r.repo === repo);
    return {
      repo,
      connected: connected.has(repo),
      failedToday: mine.filter((r) => now - when(r) < 24 * 3600_000).length,
      needsYou: mine.filter((r) => needsYou(r, delegations.get(r.run_id))).length,
      fixed: mine.filter((r) => delegations.get(r.run_id)?.status === "fixed").length,
      last: mine[0] ?? null,
    };
  });
}

/** When the run failed: GitHub's time, else when the service heard of it. */
export function when(r: RunRecord): number {
  return Date.parse(r.run?.created_at ?? r.received_at);
}

export function timeAgo(t: number, now = Date.now()): string {
  const s = Math.max(0, Math.round((now - t) / 1000));
  if (s < 60) return "just now";
  const m = Math.round(s / 60);
  if (m < 60) return `${m} min ago`;
  const h = Math.round(m / 60);
  if (h < 24) return `${h} h ago`;
  const d = Math.round(h / 24);
  return d === 1 ? "yesterday" : `${d} days ago`;
}
