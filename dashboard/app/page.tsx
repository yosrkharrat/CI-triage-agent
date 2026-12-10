import Image from "next/image";
import Link from "next/link";

import { AutoRefresh } from "@/components/auto-refresh";
import { CatchUpButton, ConnectRepo } from "@/components/connect-repo";
import { CorpusPage } from "@/components/corpus-page";
import { FailureCard } from "@/components/failure-card";
import { ErrorPanel } from "@/components/ui";
import { AgentError, agentJson } from "@/lib/agent";
import { DEMO } from "@/lib/demo";
import { byOrigin, needsYou, type RepoHealth, repoHealth, timeAgo, when } from "@/lib/failures";
import { isMoving } from "@/lib/progress";
import { type ConnectedRepo, type Delegation, OPEN_DELEGATION, type RunRecord } from "@/lib/types";

/**
 * Home: the connected repositories and their failed runs, newest first, each
 * with its diagnosis and where its fix stands. The public demo, which runs no
 * service, keeps the corpus as its home.
 */
export default async function HomePage(props: PageProps<"/">) {
  if (DEMO) return <CorpusPage />;
  const { repo: only } = await props.searchParams;
  let runs: RunRecord[];
  let delegations: Delegation[];
  let repos: ConnectedRepo[];
  try {
    [runs, delegations, repos] = await Promise.all([
      agentJson<RunRecord[]>("/runs?limit=200"),
      agentJson<Delegation[]>("/delegations?limit=100").catch(() => []),
      // An older service cannot connect repos; the feed still works without it.
      agentJson<ConnectedRepo[]>("/repos").catch(() => []),
    ]);
  } catch (err) {
    return <ErrorPanel title="The service's runs could not be loaded" detail={(err as AgentError).message} />;
  }
  // Fix-branch checks belong to their delegation, not to the feed.
  runs = runs.filter((r) => r.kind !== "follow_up").sort((a, b) => when(b) - when(a));
  const fixes = byOrigin(delegations);
  // Rendered on the server per request, so "now" is the request's time.
  // eslint-disable-next-line react-hooks/purity
  const now = Date.now();
  const health = repoHealth(repos, runs, fixes, now);
  const selected = typeof only === "string" && health.some((h) => h.repo === only) ? only : null;
  const shown = selected ? runs.filter((r) => r.repo === selected) : runs;
  const waiting = shown.filter((r) => needsYou(r, fixes.get(r.run_id)));
  const rest = shown.filter((r) => !needsYou(r, fixes.get(r.run_id)));
  const live = runs.some(isMoving) || delegations.some((d) => OPEN_DELEGATION.includes(d.status));

  return (
    <div className="space-y-12">
      <AutoRefresh active={live} />
      <section className="relative -mt-10 ml-[calc(50%-50vw)] w-screen overflow-hidden border-b border-line">
        <Image
          src="/brand/hero.png"
          alt="An engraved porcelain bowl, its cracks being mended with gold; the unmended ones still glow red."
          fill
          priority
          sizes="100vw"
          className="object-cover object-[60%_center] sm:object-[88%_center]"
        />
        <div aria-hidden className="absolute inset-0 bg-gradient-to-r from-bg from-15% via-bg/80 via-40% to-transparent to-75%" />
        <div aria-hidden className="absolute inset-x-0 bottom-0 h-40 bg-gradient-to-t from-bg to-transparent" />
        <div className="relative mx-auto flex min-h-[min(74vh,640px)] max-w-6xl flex-col justify-center px-4 py-20">
          <p className="label flex items-center gap-2 text-[12px] text-muted">
            <span className={`size-1.5 rounded-full ${live ? "animate-pulse bg-accent" : "bg-gold"}`} />
            watching {health.filter((h) => h.connected).length || health.length} repos ·{" "}
            {health.reduce((n, h) => n + h.failedToday, 0)} red in 24 h ·{" "}
            {runs.filter((r) => needsYou(r, fixes.get(r.run_id))).length} need you
          </p>
          <h1 className="mt-5 max-w-[11ch] font-display text-[54px] leading-[0.95] text-balance sm:text-[76px]">
            Every red build, <span className="font-pixel text-[0.8em] text-gold">mended</span> in gold.
          </h1>
          <p className="mt-6 max-w-[46ch] text-[16px] leading-relaxed text-muted">
            When CI fails in a connected repo, kintsugi reads the logs and the diff, names the cause, proves it with
            the very lines of the log, and proposes the fix. Nothing to press: it shows up here.
          </p>
        </div>
      </section>

      <section aria-label="Repositories" className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
        {health.map((h) => (
          <RepoCard key={h.repo} h={h} selected={selected === h.repo} now={now} />
        ))}
        <div className="rounded-md border border-dashed border-line-strong p-4">
          <ConnectRepo />
        </div>
      </section>

      {runs.length === 0 ? (
        <EmptyState />
      ) : (
        <>
          {selected && (
            <p className="-mb-6 text-[13.5px] text-muted">
              Showing {selected} only ·{" "}
              <Link href="/" className="text-accent hover:underline">
                show every repo
              </Link>
            </p>
          )}
          {waiting.length > 0 && (
            <Feed title={`Needs you (${waiting.length})`} runs={waiting} fixes={fixes} now={now} />
          )}
          <Feed
            title={waiting.length > 0 ? "Everything else" : "Failed runs"}
            runs={rest}
            fixes={fixes}
            now={now}
            empty="Nothing else."
          />
        </>
      )}
    </div>
  );
}

function RepoCard({ h, selected, now }: { h: RepoHealth; selected: boolean; now: number }) {
  const [owner, name] = h.repo.split("/");
  return (
    <div
      className={`flex flex-col rounded-md border bg-panel p-4 ${selected ? "border-accent" : "border-line"}`}
    >
      <div className="flex items-start justify-between gap-2">
        <Link href={selected ? "/" : `/?repo=${encodeURIComponent(h.repo)}`} className="min-w-0 hover:underline">
          <span className="block truncate text-[12px] text-faint">{owner}</span>
          <span className="block truncate text-[17px] font-semibold">{name}</span>
        </Link>
        <a
          href={`https://github.com/${h.repo}/actions`}
          target="_blank"
          rel="noreferrer"
          className="shrink-0 text-[12px] text-accent hover:underline"
        >
          Actions ↗
        </a>
      </div>
      <dl className="mt-3 grid grid-cols-3 gap-2 text-center">
        <Stat label="red 24h" value={h.failedToday} tone={h.failedToday ? "text-bad" : "text-fg"} />
        <Stat label="need you" value={h.needsYou} tone={h.needsYou ? "text-warn" : "text-fg"} />
        <Stat label="fixed" value={h.fixed} tone={h.fixed ? "text-ok" : "text-fg"} />
      </dl>
      <p className="mt-3 text-[12px] text-faint">
        {h.last ? `last failure ${timeAgo(when(h.last), now)}` : "no failures yet"}
        {!h.connected && " · webhook set by hand"}
      </p>
      {h.connected && (
        <div className="mt-1">
          <CatchUpButton repo={h.repo} />
        </div>
      )}
    </div>
  );
}

function Stat({ label, value, tone }: { label: string; value: number; tone: string }) {
  return (
    <div className="rounded-sm bg-sunken px-1 py-2">
      <dd className={`font-display text-[24px] leading-none tabular-nums ${tone}`}>{value}</dd>
      <dt className="label mt-1.5 whitespace-nowrap text-[10px] text-faint">{label}</dt>
    </div>
  );
}

function Feed({
  title,
  runs,
  fixes,
  now,
  empty,
}: {
  title: string;
  runs: RunRecord[];
  fixes: Map<number, Delegation>;
  now: number;
  empty?: string;
}) {
  return (
    <section>
      <h2 className="label mb-3 text-[15px] font-semibold text-fg">{title}</h2>
      {runs.length === 0 ? (
        <p className="text-sm text-muted">{empty}</p>
      ) : (
        <div className="space-y-2.5">
          {runs.map((r) => (
            <FailureCard key={r.workflow_id ?? r.id} r={r} d={fixes.get(r.run_id)} now={now} />
          ))}
        </div>
      )}
    </section>
  );
}

/** Nothing broken: the whole bowl, its old seams in gold. */
function EmptyState() {
  return (
    <section className="flex flex-col items-center py-6 text-center">
      <Image src="/brand/whole.png" alt="" width={560} height={315} className="h-auto w-[min(560px,90vw)]" />
      <p className="-mt-6 font-display text-[30px]">Nothing broken.</p>
      <p className="mt-2 max-w-[44ch] text-[15px] text-muted">
        Connect a repo above. Its next red CI run shows up here within a minute or two, diagnosed.
      </p>
    </section>
  );
}
