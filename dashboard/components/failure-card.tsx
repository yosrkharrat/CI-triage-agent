import Link from "next/link";

import { CategoryBadge, INK } from "@/components/ui";
import { type FixTone, fixState, headline, prNumber, timeAgo, when } from "@/lib/failures";
import { isMoving } from "@/lib/progress";
import type { Delegation, RunRecord } from "@/lib/types";

export const TONE: Record<FixTone, string> = {
  ok: "text-ok",
  warn: "text-warn",
  bad: "text-bad",
  active: "text-accent",
  muted: "text-muted",
};

/**
 * One failed run, as the feed lists it: what failed, why in one sentence, and
 * where its fix stands. The left edge carries the category's ink.
 */
export function FailureCard({ r, d, now }: { r: RunRecord; d?: Delegation; now: number }) {
  const s = r.run;
  const pr = prNumber(r);
  const fix = fixState(r, d);
  const moving = isMoving(r);
  const ink = r.verdict ? INK[r.verdict.category] : moving ? "var(--accent)" : "var(--line-strong)";
  const summary = r.review_edit?.summary ?? r.verdict?.summary;

  return (
    <Link
      href={`/runs/${r.run_id}`}
      className="group relative block overflow-hidden rounded-md border border-line bg-panel py-4 pr-5 pl-6 transition-colors hover:border-line-strong hover:bg-panel-hover"
    >
      <span aria-hidden className={`absolute inset-y-0 left-0 w-[4px] ${moving ? "animate-pulse" : ""}`} style={{ background: ink }} />
      <div className="flex flex-wrap items-baseline justify-between gap-x-4 gap-y-1">
        <p className="min-w-0 text-[15px]">
          <span className="text-muted">{r.repo.split("/")[1]}</span>
          {pr != null && <span className="text-muted"> · PR #{pr}</span>}
          <span className="text-faint"> · </span>
          <span className="font-medium text-fg">{headline(r)}</span>
        </p>
        <span className="shrink-0 text-[12.5px] tabular-nums text-faint">{timeAgo(when(r), now)}</span>
      </div>
      {s && (
        <p className="mt-1 truncate text-[12.5px] text-faint">
          {s.workflow}
          {s.failed_jobs.length > 0 && <> › {s.failed_jobs.join(", ")}</>}
          {s.branch && <span className="font-mono"> · {s.branch}</span>}
        </p>
      )}

      <div className="mt-3 flex items-start gap-3">
        {r.verdict ? <CategoryBadge category={r.verdict.category} /> : null}
        <p className="min-w-0 text-[14px] leading-snug text-fg/90">
          {summary ?? (moving ? "The agent is reading the logs…" : (r.error ?? r.reason ?? "No diagnosis."))}
        </p>
      </div>

      <p className="mt-2.5 flex min-w-0 items-baseline gap-2 text-[13px]">
        <span className="label shrink-0 text-[11.5px] text-faint">Fix</span>
        <span className={`shrink-0 font-medium ${TONE[fix.tone]}`}>{fix.label}</span>
        {fix.detail && <span className="truncate text-muted">{fix.detail}</span>}
      </p>
    </Link>
  );
}
