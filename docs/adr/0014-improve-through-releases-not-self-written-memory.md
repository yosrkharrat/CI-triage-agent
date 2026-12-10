# 0014. The agent improves through versioned releases, never by writing its own memory

Date: 2026-12-10 · Status: accepted

## Context

A common reference design for agent harnesses gives the agent three kinds of
memory that persist across runs: procedural (skills, often a `SKILL.md` the
agent writes for itself), semantic (durable facts distilled from past chats by
an auxiliary model), and episodic (past runs, searchable). Beside it sits an
LLMOps loop: trace every run, evaluate, diagnose, gate, then release a new
prompt or config.

We compared ci-triage against that design. The loop is all here: one trace per
run (0008), a deterministic citation check and human labels in place of an
LLM judge, a gate on a confidence interval (0005), the failure log and these
records for diagnosis. The memory is mostly absent. The only thing carried
across runs is `test_history`, which is GitHub's record of the workflow, not
the agent's own.

That design was drawn for a personal assistant that talks to one trusted user.
Two facts about ci-triage make its memory half a poor fit here:

- **The input is written by strangers.** Logs come from any pull request,
  forks included. Today a prompt injection in a log lasts one run, cannot
  forge a citation (quotes must match the log byte for byte), and is fenced
  as data wherever it is shown. A memory distilled from logs would keep it
  and replay it into every later triage of that repo.
- **The eval has to compare like with like.** The verdict cache key hashes
  everything the model is shown, and the gate compares a sweep with a
  committed baseline. An agent whose memory changes after every run is a
  different agent on every fixture, so neither the cache nor the baseline
  would mean anything.

Separately, nothing recorded which agent a result came from. An eval report
named the model, but not the prompt or the code. A drop at the gate could not
be tied to a change, and a trace could not be matched to a release.

## Decision

1. **No self-written memory.** The agent does not write skills, facts or notes
   that a later run reads. Nothing a model produces from a log becomes input
   to another run without a person in between.
2. **Anything carried between runs comes from reviewed decisions.** If memory
   is added, its source is the review gate (0004): verdicts a person approved
   or rejected, with their notes. It is read through a tool, so it shows in
   the trail and counts against the request budget. Its rendered text goes
   into the cache key, as every tool's output already does. It is kept only
   if an eval sweep with it beats one without (0001). It is not built yet.
3. **Improvements ship as releases, and every result names its release.**
   `src/ci_triage/version.py` gives two identifiers:
   - `prompt`: a hash of what the model is shown before it reads a log. That
     covers the instructions, each tool's name, description and argument
     schema, the output schema, and the loop limits (`REQUEST_LIMIT`,
     `RETRIES`, `MAX_REPAIRS`).
   - `code`: the commit, from `CI_TRIAGE_VERSION` in a built image (set by
     `deploy.yml`) or from git in a checkout. It ends in `-dirty` when
     `src/ci_triage/` has uncommitted changes.

   Both go into every eval report (`versions`) and onto every span, as
   `service.version` and `ci_triage.prompt_version`. The gate prints them and
   says whether the prompt changed since the baseline. A baseline can record
   its `prompt_version`.

## Alternatives

- **The reference design's full memory**, with an auxiliary model that
  consolidates chats into facts and an agent that writes its own skills.
  Rejected for the two reasons above.
- **Semantic memory a person curates**: per-repo facts such as "this suite is
  known to be flaky on macOS runners", kept in the repo. Not rejected. It is a
  form of point 2 and would also go through the cache key and an A/B sweep.
  Nobody has needed it yet.
- **A version only from git.** That fails in a built image, which has no
  `.git`, and it changes on edits that cannot change a verdict. The prompt
  hash is what says the model was shown something different.
- **Failing the gate when the prompt differs from the baseline's.** Rejected:
  a changed prompt is exactly what the gate exists to judge. It is named, and
  is never a reason to fail.

## Consequences

- A gate result, an eval report and a trace can each be matched to a prompt
  and a commit. Reports written before this have no `versions`, and the gate
  says so instead of guessing.
- The committed baseline has no `prompt_version`. Its sweep (2026-11-14)
  predates the hash, and the hash of that agent cannot be rebuilt honestly.
  The next recorded baseline will carry one.
- **The verdict cache key carries the prompt version.** Before, the key
  hashed `INSTRUCTIONS` and every tool's output, but not the tools'
  descriptions, the output schema or the loop limits. A change to one of those
  was scored with verdicts the old agent gave, under the new version's name.
  Adding the prompt version to the key closed that, and changed every key once
  (2026-12-10): none of the 43 fixtures had a cached verdict after it, and a
  full re-sweep costs about 43 triages, four to five days of the free tier.
  The old entries stay in `.triage-cache` (under 300 KB) and are no longer
  read. The CI gate is off until its corpus bucket is configured, so nothing
  in CI broke. Once it is on, a cold cache shows as a sweep stopped early,
  which the gate fails. It resumes from the saved cache on the next run.
- In the GitHub Action the code version is `unknown`. The action is downloaded
  without `.git` and nothing sets `CI_TRIAGE_VERSION` there. The action never
  turns tracing on, so for now the version appears nowhere in its output.
- Self-improvement is slower than in the reference design: a person reviews,
  edits a prompt, runs a sweep and merges. That is the point.
