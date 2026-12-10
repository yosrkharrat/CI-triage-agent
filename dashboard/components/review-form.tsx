"use client";

import { useState, useTransition } from "react";

import { review } from "@/app/runs/actions";
import type { Verdict, VerdictEdit } from "@/lib/types";

/** The agent's own limit on a summary, which an edit keeps. */
const SUMMARY_MAX = 400;

export function ReviewForm({
  id,
  canApprove,
  target = "runs",
  approveLabel = "Approve and post",
  verdict = null,
}: {
  id: number;
  canApprove: boolean;
  target?: "runs" | "delegations";
  approveLabel?: string;
  /** Given for a run: its words can be edited before they are posted. */
  verdict?: Verdict | null;
}) {
  const [reviewer, setReviewer] = useState("");
  const [note, setNote] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [pending, startTransition] = useTransition();
  const [editing, setEditing] = useState(false);
  const [summary, setSummary] = useState(verdict?.summary ?? "");
  const [fix, setFix] = useState(verdict?.suggested_fix ?? "");
  const editable = target === "runs" && canApprove && verdict != null;
  const edit = editing && verdict ? changes(verdict, summary, fix) : undefined;
  const summaryBad = editing && (!summary.trim() || summary.trim().length > SUMMARY_MAX);

  function act(action: "approve" | "reject") {
    setError(null);
    startTransition(async () => {
      const r = await review(id, action, reviewer, note, target, action === "approve" ? edit : undefined);
      if (!r.ok) setError(r.error);
    });
  }

  return (
    <div className="space-y-3">
      <div className="grid gap-2 sm:grid-cols-[12rem_minmax(0,1fr)]">
        <input
          value={reviewer}
          onChange={(e) => setReviewer(e.target.value)}
          placeholder="your GitHub login"
          className="rounded-md border border-line bg-panel px-3 py-1.5 font-mono text-sm outline-none focus:border-accent"
        />
        <input
          value={note}
          onChange={(e) => setNote(e.target.value)}
          placeholder={`note (optional, kept with the ${target === "runs" ? "run" : "delegation"})`}
          className="rounded-md border border-line bg-panel px-3 py-1.5 text-sm outline-none focus:border-accent"
        />
      </div>
      {editable && (
        <div>
          <button
            type="button"
            onClick={() => setEditing((e) => !e)}
            aria-expanded={editing}
            className="text-xs text-accent hover:underline"
          >
            {editing ? "Keep the agent's words" : "Edit the words before posting"}
          </button>
          {editing && (
            <div className="mt-2 space-y-2">
              <label className="block text-xs text-muted">
                Summary{" "}
                <span className={summary.trim().length > SUMMARY_MAX ? "text-bad" : ""}>
                  ({summary.trim().length}/{SUMMARY_MAX})
                </span>
                <textarea
                  value={summary}
                  onChange={(e) => setSummary(e.target.value)}
                  rows={3}
                  className="mt-1 block w-full rounded-md border border-line bg-panel px-3 py-1.5 text-sm text-fg outline-none focus:border-accent"
                />
              </label>
              <label className="block text-xs text-muted">
                Suggested fix (leave empty to post none)
                <textarea
                  value={fix}
                  onChange={(e) => setFix(e.target.value)}
                  rows={3}
                  className="mt-1 block w-full rounded-md border border-line bg-panel px-3 py-1.5 font-mono text-xs text-fg outline-none focus:border-accent"
                />
              </label>
              <p className="text-xs text-muted">
                The evidence and the category stay the agent&apos;s. The comment says you edited it.
              </p>
            </div>
          )}
        </div>
      )}
      <div className="flex flex-wrap items-center gap-2">
        <button
          onClick={() => act("approve")}
          disabled={pending || !reviewer.trim() || !canApprove || summaryBad}
          className="rounded-sm bg-ok px-3.5 py-1.5 font-display text-sm font-semibold uppercase tracking-[0.06em] text-bg disabled:opacity-40"
          title={canApprove ? undefined : "A citation failed verification; this can only be rejected"}
        >
          {edit ? "Post with edits" : approveLabel}
        </button>
        <button
          onClick={() => act("reject")}
          disabled={pending || !reviewer.trim()}
          className="rounded-md border border-line px-3.5 py-1.5 text-sm font-medium disabled:opacity-40"
        >
          Reject
        </button>
        {!canApprove && (
          <span className="text-xs text-bad">
            A quote in this verdict is not in the log. It can be rejected, not posted.
          </span>
        )}
      </div>
      {error && <p className="rounded-md bg-bad-bg px-3 py-2 text-sm text-bad">{error}</p>}
    </div>
  );
}

/** What the reviewer actually changed; undefined when nothing was. */
function changes(v: Verdict, summary: string, fix: string): VerdictEdit | undefined {
  const out: VerdictEdit = {};
  if (summary.trim() !== v.summary) out.summary = summary.trim();
  if (fix.trim() !== (v.suggested_fix ?? "")) out.suggested_fix = fix.trim();
  return Object.keys(out).length ? out : undefined;
}
