# Run the service on the Mac for a month of live testing

Date: 2026-12-05 · Size: small change · Branch: `local-deploy` (off `main`)

## Why

The Azure for Students credits did not come through, and GCP needs a card
(ADR 0011). Both cloud deployments are written but cannot be applied. The goal
they served is still open: a month of live, dry-run triages on real failed
runs, plus the failure tests that need a running stack. The owner's Mac can
host that now; the cloud question is settled later. The Azure work stays on
`azure-deploy` (PR #6), untouched.

## Goals

- One command starts the whole stack on the Mac, and Ctrl-C stops all of it.
- Real failed runs on `yosrkharrat/ci-triage-demo` reach a `dry_run` verdict,
  readable at `http://127.0.0.1:8000/runs`.
- Closing the laptop delays triages, it does not lose them.

## Non-goals

- Reproductions (the sandbox). Off for now (`CI_TRIAGE_SANDBOX` unset). A
  GitHub Actions sandbox backend comes next, as its own change.
- Posting comments. `CI_TRIAGE_POST_COMMENTS` stays unset.
- An always-on public URL. The Action already serves as the public demo.
- Docker, a GitHub App, launchd auto-start, the Next.js dashboard.

## Anti-goals

- `/runs` (no authentication) reachable from the internet.
- A second copy of any secret: everything reads the existing `.env.local`.
- Running untrusted code on the Mac.

## Approaches

| | what | verdict |
|---|---|---|
| **Native processes + smee.io** | `temporal server start-dev`, `ci-triage serve --engine temporal` and `ci-triage worker` run with `uv`; `smee-client` forwards webhook POSTs from a smee.io channel to `/webhook` | **chosen** |
| Containers (Docker Desktop) | the same three, in compose | Docker is not installed; it costs ~2 GB of RAM on a 16 GB machine and several GB of a 31 GB-free disk, for no gain without the sandbox |
| Cloudflare quick tunnel | expose port 8000 publicly | puts the unauthenticated `/runs` and review endpoints on the internet |

The owner picked native processes, with the sandbox off for now (option A),
and a GitHub Actions sandbox later (option B).

## Design

- **Temporal**: `temporal server start-dev --headless --ip 127.0.0.1 --port 7233
  --db-filename .ci-triage/temporal.db --log-level warn`, as on the VM. The
  file database keeps run history across restarts, which is also what keeps
  `REJECT_DUPLICATE` rejecting a redelivered webhook for a finished run.
  Listening on 127.0.0.1 only.
- **Intake**: `ci-triage serve --engine temporal --host 127.0.0.1 --port 8000`.
- **Worker**: `ci-triage worker`, `CI_TRIAGE_CONCURRENCY=1` (the Groq free tier
  allows about ten triages a day; see the sweep-budget note).
- **Tunnel**: `npx smee-client --url $CI_TRIAGE_SMEE_URL --target
  http://127.0.0.1:8000/webhook`. The smee channel URL lives in `.env.local`.
  Anyone holding the URL can read payloads from a public repo and send forged
  ones; the existing `GITHUB_WEBHOOK_SECRET` signature check rejects the latter.
- **Webhook**: a repo webhook on `ci-triage-demo`, `workflow_run` events only,
  payload URL = the smee channel, secret = `GITHUB_WEBHOOK_SECRET`.
- **Catch-up**: smee drops events while no client is connected, and GitHub
  still records those deliveries as successful (smee.io answered 200), so
  GitHub's delivery status cannot say what was missed. On start, a step lists
  the repo hook's deliveries from the last 24 h (GitHub's
  `/repos/{o}/{r}/hooks/{id}/deliveries`) and replays each
  `workflow_run.completed` payload straight to the local intake, signed with
  `GITHUB_WEBHOOK_SECRET`. Runs already triaged answer `duplicate`. Needs a
  token that can read the repo's hooks (*Webhooks: read*), not write.
- **Supervisor**: `scripts/local-up.sh` refuses to start if port 7233 or 8000 is
  taken, starts the four processes in order (Temporal, waits for it; intake,
  waits for `/healthz`; worker; smee), runs the catch-up, writes each log to
  `.ci-triage/logs/`, and on Ctrl-C or any process exiting stops them all.
- **Docs**: `infra/local/README.md` (one-time setup: smee channel, repo
  webhook; daily use; what to check) and ADR 0012, "Run on the owner's Mac
  until a cloud is available".

## Done when

1. A failing push on `ci-triage-demo` reaches `dry_run` in `/runs`.
2. With the stack stopped, a second failing push; on `local-up.sh`, the
   catch-up redelivers it and it too reaches `dry_run`.
3. `curl` from outside to the smee channel with a bad signature is rejected
   (401/403 in the intake log).
4. A row in `docs/failure-log.md` for the first local deploy.

## Left to the builder

- Whether the catch-up is a CLI command (`ci-triage catch-up`) or part of the
  script; a CLI command is testable, and is the default.
- Which token the catch-up uses: if `GITHUB_TOKEN` cannot read hooks,
  say so and ask the owner for a fine-grained token scoped to
  `ci-triage-demo` with *Webhooks: read*.
