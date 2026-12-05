# Running the service on a Mac

Until there is a cloud to deploy to ([ADR 0012](../../docs/adr/0012-run-on-the-mac-until-a-cloud-is-available.md)),
the whole service runs on the owner's Mac, fed by real webhooks from one repo.

```
GitHub ──webhook──▶ smee.io channel ◀──SSE── smee client ──POST──▶ intake :8000 ──▶ Temporal :7233
                                              (on the Mac)            │                 ▲
                                                                      └── /runs        worker ──▶ GitHub, model
```

Everything on the Mac listens on 127.0.0.1. GitHub never reaches the Mac
directly: the smee client holds an outbound connection to smee.io and replays
each webhook to the intake, so `/runs` (no login unless a review token is set)
is not on the internet.

Not running here: comments on PRs (every verdict is a dry run). Reproductions
never run on the Mac; with the setup below they run as GitHub Actions jobs in a
keyless repository ([ADR 0013](../../docs/adr/0013-reproductions-as-github-actions-jobs.md)).

## One-time setup

1. **A smee channel.** Open <https://smee.io/new> and copy the URL it lands on.
2. **`.env.local`**, next to the existing keys:

   ```
   CI_TRIAGE_SMEE_URL=https://smee.io/<your channel>
   CI_TRIAGE_WATCH_REPO=yosrkharrat/ci-triage-demo
   ```

3. **The repo webhook**, on the watched repo: Settings → Webhooks → Add webhook.
   - Payload URL: the smee channel URL
   - Content type: `application/json`
   - Secret: the value of `GITHUB_WEBHOOK_SECRET` in `.env.local`
   - Events: *Let me select individual events* → **Workflow runs** only
4. **The token.** The worker reads runs with `GITHUB_TOKEN`. The catch-up also
   reads the webhook's stored deliveries, which needs **Webhooks: read** on the
   watched repo (fine-grained token), or `read:repo_hook` (classic). Check with
   `uv run ci-triage catch-up --hours 1` once the stack is up: a
   "Webhooks: read" message means the token cannot.

## Daily use

```bash
uv run python scripts/local_up.py     # starts everything; Ctrl-C stops everything
```

It refuses to start if port 7233 or 8000 is taken (a stack already running), if
either variable above is missing, if `CI_TRIAGE_SANDBOX` is set to anything
but `gha` (reproductions must not run here) or is `gha` without
`CI_TRIAGE_SANDBOX_REPO`, or if `TEMPORAL_ADDRESS` points anywhere but this Mac. It
then starts, in order: Temporal, a one-off that keeps its history for 30 days
(the dev server's default is one day), the intake, the worker, the smee client,
and `ci-triage catch-up` once. If any long-running one exits, it stops the rest
and says which one, and where its log is. Ctrl-C or closing the terminal window
stops everything.

If it was killed outright (`kill -9`, a crash) and the next start says a port
is in use, find what is left and stop it:
`ps -axo pid,command | grep -E "temporal server|ci-triage|smee-client" | grep -v grep`.

**After the laptop was closed:** smee keeps nothing for a client that is not
connected, and GitHub still records those deliveries as delivered (smee
answered). The catch-up reads the last 24 hours of the webhook's deliveries
from GitHub and replays each failed-run event to the intake, signed with the
webhook secret. Runs already triaged come back as duplicates and change
nothing. To look further back: `uv run ci-triage catch-up --hours 72`. GitHub
keeps a webhook's deliveries for about three days, so a laptop closed for
longer than that loses what came before. If GitHub is not reachable yet (just
after waking), the catch-up says so; run it again once the network is back.

## Reproductions

Optional. A verified `regression` or `flaky` verdict is then checked: the
failed job's earlier `run:` steps and the failed step are run again at the
commit, as one run of a GitHub Actions workflow in a separate public repository
that holds no secrets.

1. Create the repository from [`sandbox/github/`](../../sandbox/github/README.md):
   public, `reproduce.yml` at `.github/workflows/`, nothing else.
2. Add to `.env.local`:

   ```
   CI_TRIAGE_SANDBOX=gha
   CI_TRIAGE_SANDBOX_REPO=<owner>/ci-triage-sandbox
   ```

The run waits for it before going to review, usually a few minutes (up to 25),
so a reviewer sees the result. `/runs/<owner>/<repo>/<run>/<attempt>` shows it
under `reproduction`: `reproduced` (the command failed again; not necessarily
the same way), not reproduced (it passed), or why it could not run (`setup
failed at setup`, `command-not-found`, `private-repo`, `github-api`, a timeout). Each run's log is public, in the sandbox
repository's Actions tab. Only public repositories can be reproduced.

## Reading verdicts

```bash
curl -s http://127.0.0.1:8000/runs -H "Authorization: Bearer $CI_TRIAGE_REVIEW_TOKEN"
```

The header is needed only when `CI_TRIAGE_REVIEW_TOKEN` is set; load it from
`.env.local` into the shell (`set -a; source .env.local; set +a`) rather than
typing it.

## What to check

- **Logs:** `.ci-triage/logs/{temporal,retention,intake,worker,smee,catch-up}.log`.
- **State:** Temporal's history is `.ci-triage/temporal.db`, kept 30 days;
  captures are under `.ci-triage/runs/`. A run older than that leaves `/runs`.
  Deleting the database forgets which runs were triaged, so the next catch-up
  triages the last 24 hours again.
- **Model quota:** the default model is on Groq's free tier, about ten triages
  a day, and its 8k-token per-request cap is too small for some large runs.
  A run that hits the quota waits and retries; one over the cap fails.
- **Memory:** four small processes, a few hundred MB together. Still one stack
  at a time.
