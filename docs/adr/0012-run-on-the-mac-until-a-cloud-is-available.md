# 0012. Run on the owner's Mac until a cloud is available

Date: 2026-12-05 · Status: accepted. Does not supersede 0011 (Azure for
Students, on the `azure-deploy` branch, PR #6): that stays the cloud plan, one
apply away, should credits or a card turn up.

## Context

Neither cloud deployment can be applied. GCP needs a billing account, and a
billing account needs a card (0010). The Azure for Students credits that 0011
relied on were not granted. What the deployment was for is still wanted: a
month of live, dry-run triages on real failed runs, and the failure tests that
need a running stack. The owner's Mac (16 GB of RAM, about 30 GB of free disk)
can host that, while the cloud question stays open.

## Decision

- **Native processes, no containers.** The Temporal dev server (SQLite in
  `.ci-triage/temporal.db`), `ci-triage serve --engine temporal` and
  `ci-triage worker` run directly, started and stopped together by
  `scripts/local_up.py`. Everything binds to 127.0.0.1.
- **Webhooks through smee.io.** A repo webhook posts to a smee channel; the
  smee client on the Mac holds an outbound connection and replays each
  delivery to the intake. Only webhook POSTs reach the Mac.
- **Reproductions off.** `CI_TRIAGE_SANDBOX` unset. The sandbox runs untrusted
  code, and the Mac holds the keys. It returns as a GitHub Actions job in a
  throwaway repo, as a separate change.
- **Catch-up by local replay.** smee drops what arrives while no client is
  connected, and still answers GitHub 200, so GitHub's delivery status cannot
  say what was missed. On start, `ci-triage catch-up` reads the webhook's
  stored deliveries from the last 24 hours and replays each failed-run payload
  to the intake, signed with the webhook secret. The intake's workflow id is
  the run attempt and duplicates are refused, so a run already triaged is not
  triaged again. Asking GitHub to redeliver instead would need write access to
  the hook and would depend on smee being up at that moment.

## Alternatives

- **Docker Compose.** Docker is not installed. Docker Desktop costs about 2 GB
  of RAM and several GB of disk, for nothing while the sandbox is off.
- **A Cloudflare quick tunnel.** No card needed, but it publishes the whole
  port: `/runs` and the review endpoints, not just `/webhook`.
- **A free host without a card** (for example a Hugging Face Docker Space).
  Always on, but its disk is wiped on restart and it sleeps when idle, so
  Temporal's history, which is also the duplicate guard, would not survive.

## Consequences

- Triages happen only while the Mac is awake and the stack is running. A
  closed laptop delays them; the catch-up recovers up to 24 hours by default,
  further with `--hours`, up to the three days or so GitHub keeps a webhook's
  deliveries.
- The dev server keeps closed workflows for one day by default. The
  supervisor sets the namespace's retention to 30 days on every start, since
  the duplicate guard and `/runs` both read that history.
- The smee channel URL is a capability: whoever holds it can read deliveries
  from a public repo, and can send forged ones, which the intake rejects on
  the signature.
- The catch-up needs a token that can read the repo's webhooks (*Webhooks:
  read*). Nothing new is needed to write.
- One repo is watched (`CI_TRIAGE_WATCH_REPO`). More would mean a webhook and a
  catch-up per repo, or a GitHub App.
- No public URL. The GitHub Action remains the public demo.
