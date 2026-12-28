# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What This Is

An MCP server + Claude Code plugin that delegates **any** task to OpenAI's Codex
CLI — engineering, research, writing — so Claude Code can orchestrate Codex like
a subagent. Codex runs as a full agent inside the target repository (not against
a diff blob), using ChatGPT subscription auth — no API keys.

Cross-model code review is still here; it's now one job type among many.

Every task is a background job: tools return a `job_id` immediately, and the
caller waits with `codex_status(wait=True)`, which Claude Code backgrounds and
turns into a completion notification. Nine tools: `codex_delegate`, `codex_follow_up`, `codex_status`,
`codex_result`, `codex_cancel`, `codex_models`, `codex_review`,
`codex_review_and_fix`, `codex_fix`.

## Project Structure

- **`server.py`** — FastMCP server. Registers the nine tools, validates requests,
  spawns workers, formats JSON responses. Runs via stdio transport.
- **`codex_runner.py`** — Builds codex argv and prompts; runs codex while
  streaming its `--json` event log. Owns supervision, event handling and
  failure classification. Typed errors (`CodexError`, `CodexRateLimitError`,
  `CodexNotFoundError`, `CodexAuthError`).
- **`models.py`** — Live model catalog from `codex debug models` (5-min cache,
  static fallback) plus per-model effort validation.
- **`jobs.py`** — On-disk job store: atomic writes, prefix resolution, pruning,
  and reconciliation of jobs whose worker died.
- **`worker.py`** — Detached per-job worker. Daemonizes, runs codex, verifies,
  records the terminal state.
- **`verify.py`** — Git-grounded verification, the `verify_command` runner,
  and the rollout check that codex sent the cyber program the job requested,
  or none.
- **`config.py`** — Live-reloaded config via `classproperty`, plus
  `subprocess_env()`.
- **`.claude-plugin/`, `commands/`, `skills/`** — plugin packaging. The MCP
  server is declared inline in `plugin.json`; a root `.mcp.json` would be
  loaded as *project* config, where `${CLAUDE_PLUGIN_ROOT}` does not expand.
- **`tests/`** — pytest suite. No Codex calls; the CLI is stubbed.

## Development Commands

```bash
# Set up
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt

# Test (fast, offline)
.venv/bin/python3 -m pytest tests/ -q

# Server smoke test
.venv/bin/python3 -c "from server import server; print(server.name, '— OK')"

# Full MCP handshake over stdio
printf '%s\n' \
  '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"t","version":"1"}}}' \
  '{"jsonrpc":"2.0","method":"notifications/initialized"}' \
  '{"jsonrpc":"2.0","id":2,"method":"tools/list"}' | ./scripts/run-server.sh

# Check the live model catalog
codex debug models | python3 -m json.tool | head -40

# Register with Claude Code (global)
claude mcp add --scope user codex-delegate -- $(pwd)/.venv/bin/python3 $(pwd)/server.py
```

## Architecture Notes

- **Everything is a job.** Tools validate, write a job record, spawn a detached
  worker, and return a `job_id`. Reads go through the job store. Long
  `max`/`ultra` runs therefore never block the MCP client, and fan-out is free.
- **Workers detach to init** (`worker._daemonize`). This is correctness, not
  tidiness: an unreaped zombie child still answers `kill(pid, 0)`, so a crashed
  worker would pin its job at `running` forever. Reparenting makes PID liveness
  truthful for `jobs.reconcile()`, which settles dead-worker jobs at read time.
- **`codex_status` is the only `async` tool**, and its wait must stay
  non-blocking. FastMCP runs sync tools on the event loop, so a sync wait
  stalls every other call in the session — exactly when Claude Code has
  backgrounded the wait and the agent has moved on to other codex calls.
- **Codex leads its own process group**, and everything that stops it signals
  that group rather than the bare pid. This is what makes `CODEX_TIMEOUT`
  mean anything: codex spawns MCP servers and shells, they inherit its stdout
  pipe, and killing codex alone leaves them holding the write end open — the
  reader never sees EOF, so the watchdog fires and `run_codex` blocks on
  anyway, job pinned at `running` with its deadline long past. Reaping the
  group closes the pipe. `codex_cancel` reaches codex through
  `reap_orphan_codex` (which targets codex's own pgid, and recognizes codex by
  the job id in its argv or by the start-time token recorded at spawn), and
  the worker's SIGTERM handler unwinds into `codex_runner.supervise`'s cleanup,
  so both paths still cover it.
- **`codex exec` only, never `codex app-server`.** The app-server protocol is
  experimental and versioned. `exec` is stable and supports `--output-schema`
  despite the published config reference claiming otherwise. Daybreak used to
  need app-server; since 0.161 `exec --cyber-access-program` requests it per
  turn, and the worker verifies from the rollout that codex sent it.
- **Prompts go over stdin (`-`), never argv.** Task text routinely contains
  backticks and `$()`. No shell is invoked for codex.
- **Config is live-reloaded**: `Config` re-reads `.env` on every property access,
  so changes apply on the next tool call without a restart.
- **`subprocess_env()` strips this server's venv** from children, so
  `verify_command` sees the target project's environment, not ours.
- **Verification is git-grounded.** `verify.py` snapshots before, compares after,
  and never trusts Codex's account of what it changed.

## Codex CLI Gotchas

Re-verified against codex-cli 0.180.0 on 2026-12-27. These contradict parts of
the published docs — trust the CLI, and re-verify with `codex exec --help`
before assuming.

- **`codex exec resume` has a different flag set than `codex exec`.** It rejects
  `--sandbox`, `--color`, and `-C/--cd`. Sandbox on a resume must go through
  `-c sandbox_mode="..."`.
- **`-c` values are parsed as TOML**, so strings need quotes:
  `-c sandbox_mode='"read-only"'`. An unknown key fails the run (codex-cli
  0.175+; older ones ignore it), so check a new key against the CLI first. The
  help text calls `-c` deprecated, but it still works, and a resume's sandbox
  has no flag. Re-check both on each upgrade.
- **Effort goes through `--effort` where the CLI has it** (0.180+), else
  `-c model_reasoning_effort`, which 0.180 warns about. Older CLIs reject the
  flag, so `_exec_help` probes `codex exec --help`, once per process: once per
  job in the worker.
- **Daybreak needs codex-cli ≥ 0.161** for `--cyber-access-program` (from
  codex's source; run live here from 0.167). An older CLI rejects the argv with
  exit 2, so the server checks the same probe (`supports_cyber_access_program`)
  and runs jobs without Daybreak there, with a launch `warning`. The request keeps
  `wanted_cyber_access_program`, so follow-ups regain Daybreak after
  `codex update`. GPT-6.1 Sol needs ≥ 0.159, and GPT-6 Sol and Luna ≥ 0.156:
  older CLIs don't list them. GPT-6.2 Sol and Astra are listed from
  0.167.0; nothing older was checked. GPT-6.3 Astra is listed from 0.177.4 but
  not on 0.175.0 (0.176 was not checked).
- **Effort support is per-model.** Luna (5.6 and 6) has no `ultra`. Codex
  does not enforce this itself (6 Luna at `ultra` exits 0), so our up-front
  check is the only guard. Efforts are open-ended strings taken from the
  catalog, never a fixed list here: 6.3 Astra added `persistent`, and it
  worked with no code change. `codex debug models` is the authority, and it
  is per-account.
- **Daybreak is an access program, requested per turn.** The catalog's
  `available_access_programs.cyber` lists the programs each model allows on
  this account, and `daybreak_availability` beside it says why Daybreak is
  missing: `enrollment_required` or `unavailable_for_model`.
  `exec` and `exec resume` both take
  `--cyber-access-program daybreak_blue` (marked experimental). It applies to
  that turn only: a resume without it runs as `standard`, unless codex's own
  `daybreak` setting is on (next item). A resume also needs `--model`, or it
  runs on config.toml's default model rather than the thread's. There is no
  `-c cyber_access_program` key. Never route Daybreak Red automatically: it is a
  separate, offensive-security approval.
- **Codex's own `daybreak` setting must not reach our jobs.** `/daybreak` in
  the TUI saves `daybreak = true` to `config.toml`, and a thread started under
  it keeps it on resume. With it on, codex exits 1 before the turn on a model
  Daybreak doesn't cover (`gpt-6.2-sol`: "Daybreak is unavailable for model"),
  and runs a covered one under Daybreak even if the job reports none. So
  `build_command` passes `-c daybreak=false` whenever it requests no program.
  Don't replace `--cyber-access-program` with `-c daybreak=true`: the flag names
  Blue explicitly, and the boolean leaves the choice of program to codex. Nor
  replace `-c daybreak=false` with `--cyber-access-program standard`: codex
  sends the flag without checking that the provider and model take a program.
  The cost is that a legacy `managed_config.toml` (file or MDM), the only layer
  that outranks `-c`, can still turn Daybreak on. An uncovered model then fails
  to start, and verification adds a `warn` for a covered one.
- **The rollout records the request, not the grant.** Nothing in `--json`
  echoes the program; the rollout's `turn_context.cyber_access_program` is the
  only record, so verification reads it (exec gives only the thread id, so the
  file is found by `sessions/*/*/*/rollout-*-<thread_id>.jsonl` under the
  home codex ran in). A resumed thread keeps one rollout, so only turns logged
  after the job started count. A pass therefore proves the request, not the grant.
  Every refusal of the flag seen so far has been a 403, retried, then a failed
  turn with exit 1. The catalog is not an exact predictor either: on 0.167.0 the
  alternate home's catalog lists only `standard` for `gpt-6-sol`, yet a
  Daybreak request there succeeded. After a CLI upgrade, run a real Daybreak
  job and confirm its `cyber_access_program` check passes.
- **The live catalog outranks `DEPRECATED_MODELS`.** Check it first. A slug the
  account can use must never be blocked by a constant in this repo — that is
  the bug that made `gpt-5.3-codex-spark` unreachable while the CLI listed it.
- **Bare `gpt-5.6` fails under ChatGPT auth** — full slugs only.
- **`gpt-5.3-codex` / `gpt-5.2` / `gpt-5.4*` / `gpt-5.3-codex-spark` /
  `gpt-5.5` / `gpt-daybreak-blue-latest` are gone**: an HTTP 400, or "not
  supported when using Codex with a ChatGPT account". OpenAI retired
  `gpt-daybreak-red-latest` too; its error was never seen here.
- **`--json` emits config warnings as `item.completed` items of type
  `error`** (e.g. "Codex is ignoring N unrecognized configuration settings")
  on successful runs. They are not failures.
- **stderr carries noise on successful runs** (other MCP servers in the user's
  codex config log auth errors there). Only classify errors when the exit code
  is non-zero.
- **An expired login is prose too, and it fakes a catalog.** The turn fails
  with "Your access token could not be refreshed … Please log out and sign in
  again": no 401, no `codex login`. `codex login status` still says logged in,
  and `codex debug models` still exits 0, printing the binary's bundled list:
  no `available_access_programs`, plus slugs the account can't run (`gpt-5.5`).
- **Out-of-quota is prose, not a code.** 0.154.0 says "You've hit your usage
  limit … or try again at `<date>`" — no `usage_limit_reached`, no 429. Match
  the wording, and re-check it after a CLI upgrade.
- `--json` emits `thread.started` (the id for resume), `turn.completed` (token
  usage), `turn.failed`, and a standalone `error` event that is sometimes the
  only structured account of a failure.

## Environment Variables

All optional; configured in `.env` (see `.env.example`). The older
`CODEX_REVIEW_*` names still work as a fallback.

| Variable | Default | Notes |
|----------|---------|-------|
| `CODEX_MODEL` | `gpt-6.2-sol` | Validated against the live catalog |
| `CODEX_PREFER_DAYBREAK` | `true` | Run any model under Daybreak Blue when the account's live catalog offers it for that model |
| `CODEX_EFFORT` | `high` | `low`/`medium`/`high`/`xhigh`/`max`/`ultra`/`persistent` (per-model) |
| `CODEX_TIMEOUT` | `4500` | Seconds; repo-aware work takes 10-20 min, `ultra` longer |
| `CODEX_FOCUS` | `all` | `bugs`/`security`/`performance`/`all` |
| `CODEX_HOME_DIR` | `~/.codex` | Codex CLI credentials directory |
| `CODEX_STATE_DIR` | `~/.codex-review-server` | Job records |
| `CODEX_MAX_JOBS` | `50` | Retained job records before pruning |
