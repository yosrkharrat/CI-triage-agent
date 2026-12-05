# ci-triage sandbox

Keyless reproductions for [ci-triage](https://github.com/yosrkharrat/CI-triage-agent).
No secrets, ever.

When ci-triage diagnoses a failed CI run, it checks the diagnosis by running
the failed step again at the same commit. It does that here, as one run of
[`reproduce.yml`](.github/workflows/reproduce.yml) per reproduction:

1. Python 3.12 is set up.
2. The failing repository is fetched at the commit.
3. The failed job's earlier `run:` steps are replayed, then the failed step.
4. How it ended is uploaded as a `result` artifact (kept one day), which
   ci-triage downloads.

## Why a repository of its own

The code a reproduction runs is a stranger's, and the command may have been
chosen by a model. Running it next to ci-triage's keys is what this avoids. So:

- **No secrets, variables or environments here.** Nothing to steal.
- **`permissions: {}`.** The job's own token can read public data and nothing else.
- **Public.** It can only reproduce public repositories anyway (cloning a
  private one would need a token here), and a public repository's Actions
  minutes are free. Every reproduction's log is therefore public too.

## Setting it up

1. Create an empty **public** repository, for example `ci-triage-sandbox`.
2. Copy `reproduce.yml` to `.github/workflows/reproduce.yml` on its default
   branch (`main`), and this README alongside.
3. In ci-triage's `.env.local`:

   ```
   CI_TRIAGE_SANDBOX=gha
   CI_TRIAGE_SANDBOX_REPO=<owner>/ci-triage-sandbox
   ```

   The worker dispatches with `CI_TRIAGE_SANDBOX_TOKEN`, or `GITHUB_TOKEN` when
   that is unset: it needs *Actions: read and write* on this repository only.
