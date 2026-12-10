import Image from "next/image";
import Link from "next/link";

import { AutoRefresh } from "@/components/auto-refresh";
import { DelegationChain } from "@/components/delegation-chain";
import { Pipeline } from "@/components/pipeline";
import { LogExcerpt } from "@/components/log-excerpt";
import { ReviewForm } from "@/components/review-form";
import { CategoryBadge, ErrorPanel, StatusBadge } from "@/components/ui";
import { AgentError, agentJson } from "@/lib/agent";
import { DEMO, getRecordedRun } from "@/lib/demo";
import { isMoving, runTrack } from "@/lib/progress";
import { type CheckedVerdict, type Delegation, OPEN_DELEGATION, type RunRecord, shortModel } from "@/lib/types";

export default async function RunPage(props: PageProps<"/runs/[id]">) {
  const { id } = await props.params;
  let r: RunRecord;
  let parent: Delegation | null = null;
  let checked: CheckedVerdict | null = null;
  if (DEMO) {
    // The demo runs no service: it shows a chain recorded on ci-triage-demo.
    const recorded = getRecordedRun(id);
    if (!recorded) {
      return (
        <ErrorPanel
          title={`No recorded chain ${id}`}
          detail="This demo replays recorded runs and runs no service. The recorded fix chains are listed under Fix chains."
        />
      );
    }
    r = recorded.run;
    checked = recorded.verdict;
  } else {
    try {
      r = await agentJson<RunRecord>(`/runs/${encodeURIComponent(id)}`);
    } catch (err) {
      return <ErrorPanel title={`Run ${id} could not be loaded`} detail={(err as AgentError).message} />;
    }
    parent =
      r.kind === "follow_up" && r.delegation != null
        ? await agentJson<Delegation>(`/delegations/${r.delegation}`).catch(() => null)
        : null;
    // Re-checked against the capture, so a reviewer sees which citation failed,
    // not only that one did. Missing when the capture has since been removed.
    checked = r.verdict ? await agentJson<CheckedVerdict>(`/api/runs/${r.id}/verdict`).catch(() => null) : null;
  }
  // A live capture is not in the demo's corpus, so it gets no link there.
  const fixture = DEMO ? undefined : r.fixture?.split("/").pop();
  const track = runTrack(r);
  // The page follows the run, and the fix it handed to Claude, until both land.
  const live = !DEMO && (isMoving(r) || (r.delegations ?? []).some((d) => OPEN_DELEGATION.includes(d.status)));
  const s = r.run;
  const pr = s?.pull_requests[0] ?? null;
  const v = r.verdict;
  const summary = r.review_edit?.summary ?? v?.summary;
  const fix =
    r.review_edit?.suggested_fix !== undefined ? r.review_edit.suggested_fix || null : (v?.suggested_fix ?? null);
  const evidence = checked?.verdict.evidence ?? v?.evidence ?? [];
  const found = checked ? checked.checks.filter((c) => c.ok).length : null;
  // The picture tells the state: a shard while it is broken, the whole bowl
  // once a fix has landed and its CI is green.
  const mended = (r.delegations ?? []).some((d) => d.status === "fixed");

  return (
    <div className="space-y-8">
      <AutoRefresh active={live} />
      <header className="relative -mx-4 overflow-hidden bg-black px-4 py-6 sm:mx-0 sm:rounded-md sm:border sm:border-line sm:px-7 sm:py-8">
        <div
          aria-hidden
          className="absolute inset-y-0 right-0 w-full opacity-40 [mask-image:linear-gradient(to_right,transparent,black_35%)] sm:w-[min(560px,55%)] sm:opacity-100"
        >
          <Image
            src={mended ? "/brand/whole.png" : "/brand/shard.png"}
            alt=""
            fill
            priority
            sizes="560px"
            className="scale-[1.6] object-cover object-center"
          />
        </div>
        <span
          className={`label absolute right-6 bottom-4 hidden text-[11px] sm:block ${mended ? "text-gold" : "text-ember"}`}
        >
          {mended ? "mended" : "still broken"}
        </span>
        <div className="relative sm:max-w-[58%]">
          <Link href={DEMO ? "/runs" : "/"} className="text-xs text-muted hover:text-fg">
            {DEMO ? "← Fix chains" : "← Your CI"}
          </Link>
          <p className="mt-3 text-[14px] text-muted">
            {r.repo}
            {pr != null && (
              <>
                {" · "}
                <a
                  href={`https://github.com/${r.repo}/pull/${pr}`}
                  target="_blank"
                  rel="noreferrer"
                  className="text-accent hover:underline"
                >
                  PR #{pr}
                </a>
              </>
            )}
            {s?.branch && <span className="font-mono text-[13px]"> · {s.branch}</span>}
          </p>
          <h1 className="mt-1 max-w-[30ch] text-[28px] font-semibold leading-tight text-balance">
            {s?.title || s?.commit_message?.split("\n")[0] || `Run #${r.run_id}`}
          </h1>
          <div className="mt-3 flex flex-wrap items-center gap-x-3 gap-y-2 text-[13.5px]">
            <StatusBadge status={r.status} />
            {s && (
              <span className="text-muted">
                {s.workflow} failed
                {s.failed_jobs.length > 0 && <>: {s.failed_jobs.join(", ")}</>}
                {s.sha && <span className="font-mono text-[12.5px]"> at {s.sha.slice(0, 7)}</span>}
                {s.actor && <> · pushed by @{s.actor}</>}
              </span>
            )}
            <a href={r.html_url} target="_blank" rel="noreferrer" className="text-accent hover:underline">
              run on GitHub ↗
            </a>
            {fixture && (
              <Link href={`/fixtures/${fixture}`} className="text-accent hover:underline">
                open capture
              </Link>
            )}
          </div>
          {DEMO && (
            <p className="mt-2 max-w-2xl text-sm text-muted">
              A recording of a real run on the public ci-triage-demo repository, from failed CI to the fix&apos;s
              outcome, shown as the service recorded it. Nothing here runs live.
            </p>
          )}
          {r.kind === "follow_up" && (
            <p className="mt-2 text-sm text-muted">
              A CI run on a fix branch, checked against{" "}
              {parent ? (
                <Link href={`/runs/${parent.origin_run}`} className="text-accent hover:underline">
                  delegation {parent.id}
                </Link>
              ) : (
                `delegation ${r.delegation}`
              )}{" "}
              rather than triaged on its own.
            </p>
          )}
        </div>
      </header>

      {r.kind !== "follow_up" && (
        <div className="rounded-md border border-line bg-bg px-5 py-5">
          <Pipeline states={track.states} notes={track.notes} category={track.category} terminus={track.terminus} />
        </div>
      )}

      {!v && (
        <Step n={1} title="What broke">
          <p className={`text-[15px] ${r.status === "failed" ? "text-bad" : "text-muted"}`}>
            {r.status === "failed"
              ? `The triage stopped: ${r.error ?? r.reason}`
              : isMoving(r)
                ? "The agent is reading the logs and the diff. This page updates by itself."
                : (r.reason ?? "No diagnosis.")}
          </p>
        </Step>
      )}

      {v && (
        <Step n={1} title="What broke" aside={<CategoryBadge category={v.category} />}>
          <p className="max-w-[70ch] text-[20px] font-medium leading-snug text-balance">{summary}</p>
          <p className="mt-3 max-w-[75ch] text-[14.5px] leading-relaxed text-muted">{v.reasoning}</p>
          <p className="mt-3 text-[13px] text-faint">
            {Math.round(v.confidence * 100)}% confident
            {checked && ` · ${shortModel(checked.model)}`}
            {r.review_edit && " · words edited by the reviewer"}
          </p>
        </Step>
      )}

      {v && evidence.length > 0 && (
        <Step
          n={2}
          title="The proof"
          aside={
            found != null && (
              <span className={`text-[13px] tabular-nums ${found === evidence.length ? "text-ok" : "text-bad"}`}>
                {found} of {evidence.length} quoted lines found in the log
              </span>
            )
          }
        >
          <p className="mb-3 max-w-[75ch] text-[13.5px] text-muted">
            Every line the agent quotes is looked up in the real log at the line it names. A verdict resting on a line
            that is not there is never posted.
          </p>
          <div className="space-y-3">
            {evidence.map((ev, i) => (
              <LogExcerpt key={i} ev={ev} ok={checked?.checks[i]?.ok} context={checked?.context?.[i]} />
            ))}
          </div>
        </Step>
      )}

      {v && (
        <Step n={3} title="The fix">
          {fix ? (
            <pre className="max-w-[90ch] rounded-md border border-line bg-sunken p-4 font-mono text-[13px] leading-relaxed whitespace-pre-wrap">
              {fix}
            </pre>
          ) : (
            <p className="text-[15px] text-muted">
              {v.category === "flaky" || v.category === "infra"
                ? "No code change: this looks like a flake or an infrastructure hiccup. Re-running the job should clear it."
                : "The agent proposed no code change."}
            </p>
          )}
          {r.delegation_reason && !r.delegations?.length && (
            <p className="mt-3 text-[13.5px] text-muted">
              Not handed to Claude: {r.delegation_reason.replace(/^not delegated:\s*/i, "")}
            </p>
          )}
          {!DEMO && r.status === "awaiting_review" && (
            <div className="mt-5 rounded-md border border-warn/40 bg-warn-bg p-4">
              <p className="mb-3 text-[14px] text-fg">
                Waiting for you: {r.reason}. Approve to post this on the pull request, or reject it.
              </p>
              <ReviewForm id={r.id} canApprove={r.evidence_ok === true} verdict={r.verdict} />
            </div>
          )}
          {r.reviewed_by && (
            <p className="mt-3 text-[13.5px] text-muted">
              Reviewed by @{r.reviewed_by}
              {r.review_note ? ` — “${r.review_note}”` : ""}
            </p>
          )}
        </Step>
      )}

      {(r.delegations?.length ?? 0) > 0 && (
        <Step n={4} title="Where the fix is">
          <div className="space-y-4">
            {r.delegations!.map((d) => (
              <DelegationChain key={d.id} d={d} verdict={r.verdict} />
            ))}
          </div>
        </Step>
      )}

      {(r.comment || (r.trail?.length ?? 0) > 0) && (
        <section className="space-y-2">
          {r.trail && r.trail.length > 0 && (
            <Disclosure title="How the agent worked it out">
              <ol className="list-decimal space-y-0.5 pl-5 text-sm text-muted">
                {r.trail.map((t, i) => (
                  <li key={i}>{t}</li>
                ))}
              </ol>
            </Disclosure>
          )}
          {/* The comment says every quote was found in the log; only show it where that is true. */}
          {r.comment && r.evidence_ok && (
            <Disclosure
              title={r.status === "posted" ? "The comment posted on the PR" : "The comment it would post on the PR"}
              aside={
                r.comment_url && (
                  <a
                    href={r.comment_url.split(" ")[0]}
                    target="_blank"
                    rel="noreferrer"
                    className="text-[13px] text-accent hover:underline"
                  >
                    open on GitHub ↗
                  </a>
                )
              }
            >
              <pre className="log max-h-[36rem] rounded-md bg-sunken p-4 whitespace-pre-wrap">{r.comment}</pre>
            </Disclosure>
          )}
        </section>
      )}
    </div>
  );
}

function Step({
  n,
  title,
  aside,
  children,
}: {
  n: number;
  title: string;
  aside?: React.ReactNode;
  children: React.ReactNode;
}) {
  return (
    <section className="grid gap-4 sm:grid-cols-[3rem_minmax(0,1fr)]">
      <span aria-hidden className="font-display text-[34px] leading-none text-faint tabular-nums">
        {n}
      </span>
      <div className="min-w-0 rounded-md border border-line bg-panel p-5">
        <div className="mb-3 flex flex-wrap items-center justify-between gap-3">
          <h2 className="label text-[17px] font-semibold text-fg">{title}</h2>
          {aside}
        </div>
        {children}
      </div>
    </section>
  );
}

function Disclosure({ title, aside, children }: { title: string; aside?: React.ReactNode; children: React.ReactNode }) {
  return (
    <details className="group rounded-md border border-line bg-panel">
      <summary className="flex cursor-pointer list-none items-center justify-between gap-3 px-5 py-3">
        <span className="label text-[14px] text-muted group-open:text-fg">
          <span className="mr-2 inline-block transition-transform group-open:rotate-90">›</span>
          {title}
        </span>
        {aside}
      </summary>
      <div className="border-t border-line p-5">{children}</div>
    </details>
  );
}
