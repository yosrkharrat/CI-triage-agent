"use server";

import { refresh } from "next/cache";

import { AgentError, agentJson } from "@/lib/agent";
import type { ConnectedRepo } from "@/lib/types";

export type ConnectResult =
  | { ok: true; repo: string; created: boolean; queued: number; duplicate: number }
  | { ok: false; error: string };

/** How many past failures one click may triage: each spends about 19k tokens. */
const CATCH_UP_LIMIT = 3;

/**
 * Connect a repository: the service creates its webhook (or finds it), so its
 * next failed run arrives by itself. With `catchUp`, its failures of the last
 * day, which no webhook reported, are triaged too, a few at most.
 */
export async function connectRepo(repo: string, catchUp: boolean): Promise<ConnectResult> {
  const name = repo
    .trim()
    .replace(/^https?:\/\/github\.com\//, "")
    .replace(/\.git$/, "")
    .replace(/\/$/, "");
  try {
    const row = await agentJson<ConnectedRepo & { created: boolean }>("/repos", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ repo: name }),
    });
    const caught = catchUp ? await catchUpRepo(row.repo) : { queued: 0, duplicate: 0 };
    refresh();
    return { ok: true, repo: row.repo, created: row.created, ...caught };
  } catch (err) {
    return { ok: false, error: (err as AgentError).message };
  }
}

export type CatchUpResult = { ok: true; queued: number; duplicate: number } | { ok: false; error: string };

/** Triage a connected repo's failures of the last day, up to a few. */
export async function catchUp(repo: string): Promise<CatchUpResult> {
  try {
    const r = await catchUpRepo(repo);
    refresh();
    return { ok: true, ...r };
  } catch (err) {
    return { ok: false, error: (err as AgentError).message };
  }
}

async function catchUpRepo(repo: string): Promise<{ queued: number; duplicate: number }> {
  const [owner, name] = repo.split("/");
  const r = await agentJson<{ queued: string[]; duplicate: string[] }>(
    `/repos/${encodeURIComponent(owner)}/${encodeURIComponent(name)}/catch-up`,
    {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ hours: 24, limit: CATCH_UP_LIMIT }),
    },
  );
  return { queued: r.queued.length, duplicate: r.duplicate.length };
}
