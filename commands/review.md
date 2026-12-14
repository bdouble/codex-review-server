---
description: Cross-model code review of the current branch by Codex (optionally auto-fixing clear findings)
argument-hint: "[base-branch] [--fix] [--focus bugs|security|performance|all] [--model astra|sol|terra|luna|daybreak] [--effort high|xhigh|max|ultra]"
allowed-tools: mcp__plugin_codex-delegate_codex-delegate__codex_review, mcp__plugin_codex-delegate_codex-delegate__codex_review_and_fix, mcp__plugin_codex-delegate_codex-delegate__codex_status, mcp__plugin_codex-delegate_codex-delegate__codex_result, Read, Grep, Glob, Bash(git diff:*), Bash(git status:*), Bash(git log:*), Bash(git branch:*)
---

# Codex Cross-Model Review

A second model reads the same code with none of your assumptions. That is the
whole value — so do not defend the code, and do not dismiss findings because
you wrote it.

## Arguments

$ARGUMENTS

## How to run this

**1. Resolve the base branch.** Use the first positional argument if given.
Otherwise infer it (`main` by default; check `git branch` if unsure). Confirm
there are actually changes to review — `git diff <base>...HEAD --stat`. If the
diff is empty, say so and stop rather than launching a run that finds nothing.

**2. Pick the mode.**

- Default → `codex_review` (read-only, findings only).
- `--fix` → `codex_review_and_fix` (auto-fixes only clear-cut P0-P2; anything
  ambiguous comes back as a question).

`--model` takes the same aliases as `/codex:delegate`: `astra` → `gpt-6.3-astra`,
`sol` → `gpt-6.2-sol`, `luna` → `gpt-6-luna`, `terra` → `gpt-6.1-terra`,
`daybreak` → `gpt-6-sol`, which runs under Daybreak Blue where the account has
it. A full slug also works (e.g. `gpt-6.2-astra`, `gpt-daybreak-blue-latest`).

Reviews are worth real reasoning budget. Use `high` for a routine diff and
`xhigh` for a substantial one; save `max` for a large or high-stakes diff.
This matches the `codex-delegation` skill's routing table. Pass `verify_command` on `--fix` runs when the repo
has tests.

**3. Report the job id, then wait** with `codex_status(job_id, wait=True)`.
Claude Code moves it to the background after two minutes and notifies you when
the review finishes; if it returns still running, call it again.

**4. Triage the findings — do not just relay them.** For each one, read the
cited code yourself. A cross-model reviewer without your context produces both
genuine catches and confident misreads, and you cannot tell which from the
prose alone. For each finding, state whether you agree, and why.

On a `--fix` run, read `verification` before the summary. If `verified` is
false, lead with that. Check `git diff` to see what actually changed rather
than trusting the narration.

**5. Present.** Group by priority (P0 → P3). Separate:

- **Fixed** — with the real diff and test results
- **Needs a decision** — Codex's question plus your recommendation
- **Disagree** — findings you assessed as wrong, with your reasoning

Then ask the user what to fix. Use `/codex:follow-up` to continue in the same
thread; it still has the whole review in context.
