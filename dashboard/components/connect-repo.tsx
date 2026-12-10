"use client";

import { useState, useTransition } from "react";

import { catchUp, connectRepo } from "@/app/actions";

/**
 * Connect a repository by name. The service creates the webhook that sends its
 * failed runs here; ticking the box also triages the last day's failures,
 * which happened before the webhook existed.
 */
export function ConnectRepo({ suggestions = [] }: { suggestions?: string[] }) {
  const [repo, setRepo] = useState("");
  const [past, setPast] = useState(true);
  const [msg, setMsg] = useState<{ ok: boolean; text: string } | null>(null);
  const [pending, start] = useTransition();

  function submit(e: React.FormEvent) {
    e.preventDefault();
    setMsg(null);
    start(async () => {
      const r = await connectRepo(repo, past);
      if (!r.ok) return setMsg({ ok: false, text: r.error });
      setRepo("");
      const hook = r.created ? "Webhook created" : "Webhook already there";
      const queued = past ? ` · ${r.queued} past failure${r.queued === 1 ? "" : "s"} sent to the agent` : "";
      setMsg({ ok: true, text: `${r.repo} connected. ${hook}${queued}.` });
    });
  }

  return (
    <form onSubmit={submit} className="flex h-full flex-col gap-3">
      <label className="label text-[13px] text-fg" htmlFor="connect-repo">
        Connect a repo
      </label>
      <input
        id="connect-repo"
        value={repo}
        onChange={(e) => setRepo(e.target.value)}
        placeholder="owner/name"
        list="connect-repo-suggestions"
        autoComplete="off"
        spellCheck={false}
        className="rounded-sm border border-line bg-sunken px-3 py-2 font-mono text-sm outline-none focus:border-accent"
      />
      <datalist id="connect-repo-suggestions">
        {suggestions.map((s) => (
          <option key={s} value={s} />
        ))}
      </datalist>
      <label className="flex items-start gap-2 text-[13px] leading-snug text-muted">
        <input type="checkbox" checked={past} onChange={(e) => setPast(e.target.checked)} className="mt-0.5 accent-[var(--accent)]" />
        Also diagnose its failures from the last 24 hours (up to 3)
      </label>
      <button
        type="submit"
        disabled={pending || !/^[\w.-]+\/[\w.-]+$/.test(repo.trim().replace(/^https?:\/\/github\.com\//, ""))}
        className="mt-auto rounded-sm bg-fg px-4 py-2 font-pixel text-[14px] uppercase tracking-[0.02em] text-bg transition-opacity hover:opacity-90 disabled:opacity-40"
      >
        {pending ? "Connecting…" : "Connect"}
      </button>
      {msg && <p className={`text-[13px] leading-snug ${msg.ok ? "text-ok" : "text-bad"}`}>{msg.text}</p>}
    </form>
  );
}

/** Diagnose a connected repo's failures of the last day that no webhook reported. */
export function CatchUpButton({ repo }: { repo: string }) {
  const [msg, setMsg] = useState<string | null>(null);
  const [pending, start] = useTransition();
  return (
    <span className="inline-flex flex-wrap items-center gap-2">
      <button
        type="button"
        disabled={pending}
        onClick={() =>
          start(async () => {
            const r = await catchUp(repo);
            setMsg(
              !r.ok
                ? r.error
                : r.queued
                  ? `${r.queued} sent to the agent`
                  : r.duplicate
                    ? "already diagnosed"
                    : "no failures in the last 24 h",
            );
          })
        }
        className="text-[12.5px] text-accent hover:underline disabled:opacity-50"
      >
        {pending ? "Looking…" : "Diagnose the last 24 h"}
      </button>
      {msg && <span className="text-[12.5px] text-muted">{msg}</span>}
    </span>
  );
}
