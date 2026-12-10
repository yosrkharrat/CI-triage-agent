import { STAGES, type StageState, type Terminus } from "@/components/pipeline";
import type { Category, RunRecord, RunStatus } from "@/lib/types";

/**
 * Where a webhook run is on the line, from what the service reports about it.
 *
 * The Temporal engine reports the workflow's current `step`; the SQLite
 * engine only its status, so a run there is "investigating" until it lands.
 * The stations and termini are the live tracker's own (`live-triage.tsx`), so
 * a run reads the same on the fixture page and on its own page.
 */

/** The station each workflow step is at. */
const STATION: Record<string, number> = {
  queued: 0,
  capture: 0,
  diagnose: 1,
  verify: 3,
  reproduce: 3,
  delegate: 4,
  review: 4,
  post: 4,
  done: 4,
};

const DOING: Record<string, string> = {
  queued: "waiting for a worker",
  capture: "fetching logs and diff",
  diagnose: "investigating",
  verify: "checking each quote",
  reproduce: "reproducing in the sandbox",
  // Eligibility first: a run is often not handed over, and says why.
  delegate: "deciding whether to hand it to Claude",
  post: "posting the comment",
};

/** Statuses a run leaves by itself, without a person. */
const MOVING: RunStatus[] = ["queued", "running", "approved"];

export function isMoving(r: RunRecord): boolean {
  return MOVING.includes(r.status);
}

export type RunTrack = {
  states: StageState[];
  notes: (string | null)[];
  category: Category | null;
  terminus: Terminus | null;
};

export function runTrack(r: RunRecord): RunTrack {
  const states: StageState[] = STAGES.map(() => "idle");
  const notes: (string | null)[] = STAGES.map(() => null);
  const v = r.verdict;
  const category = v?.category ?? null;
  const moving = isMoving(r);
  const step = r.step ?? (r.status === "queued" ? "queued" : moving ? "diagnose" : "done");
  // An approved run is on its way to the PR: at Route, posting.
  const at = r.status === "approved" ? 4 : moving || r.status === "failed" ? (STATION[step] ?? 1) : 4;

  for (let i = 0; i < at; i++) states[i] = "done";
  if (v) {
    states[1] = states[2] = "done";
    notes[2] = `${v.category} · ${Math.round(v.confidence * 100)}%`;
  }
  if (r.evidence_ok != null && at >= 3) {
    states[3] = r.evidence_ok ? "done" : "failed";
    notes[3] = r.evidence_ok ? "every quote found" : "a quote not found";
  }

  if (r.status === "failed") {
    states[at] = "failed";
    notes[at] = "stopped";
    return { states, notes, category, terminus: null };
  }
  if (moving) {
    states[at] = "active";
    notes[at] = DOING[r.status === "approved" ? "post" : step] ?? null;
    return { states, notes, category, terminus: null };
  }

  // Landed.
  if (r.evidence_ok === false) {
    states[4] = "failed";
    return { states, notes, category, terminus: "blocked" };
  }
  states[4] = "done";
  if (r.status === "posted") return { states, notes, category, terminus: "posted" };
  if (r.status === "awaiting_review") return { states, notes, category, terminus: "held" };
  if (r.status === "rejected") {
    notes[4] = r.reviewed_by ? `rejected by @${r.reviewed_by}` : "rejected";
    return { states, notes, category, terminus: "held" };
  }
  // Bound for the PR but not posted: none open, or posting is off.
  notes[4] = r.status === "no_pr" ? "no open pull request" : r.status === "dry_run" ? "posting is off" : null;
  return { states, notes, category, terminus: null };
}
