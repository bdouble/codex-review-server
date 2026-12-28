# Leftover fixes from the v2.10.0 review

Three small items found while reviewing PR #13 and left out of it. None affects
normal jobs, and none is worth a release on its own: pick them up with the next
change to this repo. Line numbers are as of v2.10.0.

## 1. `test_ids_are_unique` fails by chance (about 5 min)

**Where:** `tests/test_jobs.py:46`, testing `jobs.new_job_id` (`jobs.py:43`).

**Problem:** the test makes 200 ids within about a millisecond, so they share a
timestamp and differ only by a 24-bit random suffix. Two of them match about once
in 800 runs. It happened once during the PR #13 review. Real jobs are created one
at a time, so they are not affected.

**Fix:** make fewer ids. Twenty in one millisecond would collide about once in
88,000 runs. Don't lengthen the suffix: `_JOB_ID_RE` fixes it at six hex digits,
and existing job records use that shape.

**Done when:** the test still fails if the random suffix is removed from
`new_job_id`.

## 2. No advice when a managed config blocks a model (about 10 min)

**Where:** `_match_failure` in `codex_runner.py:151`.

**Problem:** a legacy `managed_config.toml` that sets `daybreak = true` outranks
the `-c daybreak=false` the server passes. Codex then refuses to start a model
Daybreak doesn't cover, the default `gpt-6.2-sol` included:

    Error: Daybreak is unavailable for model gpt-6.2-sol; turn it off or choose a compatible model

The job fails with that text and no advice, and "turn it off" is not something
the user can do. The existing pattern (`codex_runner.py:230`) matches only the
backend's wording, "Daybreak isn't available for this model".

**Fix:** match this wording separately. The existing message is wrong for it,
because it suggests `CODEX_PREFER_DAYBREAK=false`, which changes nothing here. Say
that a managed codex config is forcing Daybreak on, and to use a model whose
`cyber_access_programs` lists `daybreak_blue`, or ask whoever manages the config.

**Done when:** a test in `TestDaybreakRefusals` feeds that line in on stderr with
exit code 1 and gets the new message.

## 3. `/codex:review` gaps (about 5 min)

**Where:** `commands/review.md`.

**Problem:**

- Line 49 says to read `verification` only on a `--fix` run. A read-only review
  can also carry a `read_only_respected: fail` or a `cyber_access_program: warn`,
  and a reader following this command would miss both.
- The `--effort` hint on line 3 lists `high|xhigh|max|ultra`. `low`, `medium` and
  `persistent` also work.

**Fix:** read `verification` on every run, and keep the `git diff` advice for
`--fix` runs. Decide on the hint before changing it: the command recommends `high`
or more for reviews, so leaving out `low` and `medium` may be deliberate.

**Done when:** step 4 covers both kinds of run, and the hint either lists every
level or is left alone on purpose.
