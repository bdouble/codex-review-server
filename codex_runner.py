"""Codex CLI subprocess management.

Spawns `codex exec` inside the target repository so Codex has the same
repo-aware capability as a manual run. Uses ChatGPT subscription auth
(via `codex login`), not API keys.

Two things here are easy to get wrong and are handled explicitly:

1. `codex exec` and `codex exec resume` do NOT share a flag set. `resume`
   rejects `--sandbox`, `--color`, and `-C/--cd`. Sandbox on a resume must go
   through `-c sandbox_mode=...` instead. Re-verified against codex-cli 0.180.0.

2. The prompt is fed via stdin (with `-` as the positional) rather than
   interpolated into an argv string. Task text routinely contains backticks and
   $() sequences; building a shell string around it is a command-injection bug
   waiting to happen. We never invoke a shell for codex at all.
"""

import glob
import json
import os
import re
import shutil
import signal
import subprocess
import threading
from contextlib import contextmanager

import models
from config import Config, subprocess_env


class CodexError(Exception):
    """Raised when Codex CLI execution fails."""


class CodexRateLimitError(CodexError):
    """Raised when Codex returns a rate limit error."""


class CodexNotFoundError(CodexError):
    """Raised when Codex CLI is not installed."""


class CodexAuthError(CodexError):
    """Raised when Codex CLI authentication has failed or expired."""


def find_codex_binary() -> str:
    """Find the codex CLI binary."""
    path = shutil.which("codex")
    if path is None:
        raise CodexNotFoundError(
            "Codex CLI not found. Install the standalone CLI with: "
            "curl -fsSL https://chatgpt.com/codex/install.sh | sh\n"
            "Then authenticate with: codex login"
        )
    return path


def build_env() -> dict:
    env = subprocess_env()
    env["CODEX_HOME"] = Config.CODEX_HOME
    return env


# Keyed by (binary path, mtime), so `codex update` is noticed without a restart.
_exec_help_cache: dict = {}


def _exec_help() -> str | None:
    """`codex exec --help`, which says what this CLI's flags are, or None if it
    cannot be read."""
    codex_bin = find_codex_binary()
    try:
        key = (codex_bin, os.stat(codex_bin).st_mtime)
    except OSError:
        key = (codex_bin, None)
    if key not in _exec_help_cache:
        try:
            result = subprocess.run(
                [codex_bin, "exec", "--help"], capture_output=True, text=True,
                # Colour codes, which CLICOLOR_FORCE turns on, would split flags.
                timeout=30, env={**build_env(), "NO_COLOR": "1"},
                stdin=subprocess.DEVNULL,
            )
            help_text = result.stdout if result.returncode == 0 else None
        except (subprocess.TimeoutExpired, OSError):
            help_text = None
        _exec_help_cache[key] = help_text
    return _exec_help_cache[key]


def supports_cyber_access_program() -> bool:
    """Whether this codex CLI can request a cyber program (codex-cli 0.161+).

    An older CLI rejects `--cyber-access-program` with exit 2 before any turn
    starts, so the server must not pass it there. When the help cannot be read,
    assume support: codex is then broken either way, and the job's own failure
    says why.
    """
    help_text = _exec_help()
    return help_text is None or "--cyber-access-program" in help_text


def _effort_args(effort: str) -> list[str]:
    """`--effort` where this codex CLI has it (0.180+), else the config key.

    0.180 deprecates passing the key with `-c`, and older CLIs reject the flag.
    When the help cannot be read, use the key, which every CLI so far takes.
    """
    # With the "<", because 0.180's help also mentions --effort in prose.
    if "--effort <" in (_exec_help() or ""):
        return ["--effort", effort]
    return ["-c", f'model_reasoning_effort="{effort}"']


def _reset_hint(text: str) -> str:
    """Extract when the quota resets, from either wording codex uses.

    Two shapes, both seen in the wild:

      structured  ..."reset_at": "2026-09-14T21:26:00Z"...
      prose       ...or try again at Sep 14th, 2026 9:26 PM.

    Matched against the original text rather than a lowercased copy, so the
    date is quoted back to the user the way codex wrote it.
    """
    match = re.search(
        r"resets?[_ ]at[\"']?\s*[:=]\s*[\"']?([^\"',}\s]+)", text, re.IGNORECASE
    )
    if match:
        return f" Quota resets at {match.group(1)}."

    match = re.search(r"try again (?:at|after|in)\s+(.+)", text, re.IGNORECASE)
    if match:
        hint = match.group(1)[:120]
        # Stop at a sentence boundary, but not at the period inside an
        # abbreviated date: a full stop only ends the sentence when a capital
        # follows it. "Sep. 14th" survives; "5pm. Contact support" does not.
        hint = re.split(r"\.\s+(?=[A-Z])", hint)[0]
        # turn_error arrives as a JSON blob, so the date is routinely followed
        # by `."}`. Left in, the hint reads `resets at Sep 14th, 2026 9:26 PM."}`.
        hint = re.sub(r'[\s"\'}\],]+$', "", hint).rstrip(".")
        if hint:
            return f" Quota resets at {hint}."

    return ""


def _match_failure(text: str) -> tuple[type[CodexError], str] | None:
    """Return the (error class, message) `text` describes, or None for neither."""
    lowered = text.lower()

    # Match 429 only in an HTTP-status context, not as a substring of token
    # counts, session ids, or line numbers.
    #
    # "usage limit" and "purchase more credits" are the prose wording codex-cli
    # 0.154.0 actually emits — "You've hit your usage limit. Visit ... to
    # purchase more credits or try again at <date>." The older machine-readable
    # `usage_limit_reached` never appears in it, so matching only that spelling
    # classified a plain out-of-quota run as an unknown failure and dropped the
    # advice the user needed.
    is_rate_limit = (
        "rate limit" in lowered
        or "rate_limit" in lowered
        or "usage limit" in lowered
        or "usage_limit_reached" in lowered
        or "insufficient_quota" in lowered
        or "purchase more credits" in lowered
        or re.search(
            r"(?:http|status|code)\s+429\b|429\s+too\s+many\s+requests", lowered
        ) is not None
    )
    if is_rate_limit:
        # Quota exhaustion and transient throttling need different responses:
        # one needs a different model or a wait until reset, the other a retry.
        exhausted = (
            "usage_limit_reached" in lowered
            or "insufficient_quota" in lowered
            or "usage limit" in lowered
            or "purchase more credits" in lowered
        )
        reset_hint = _reset_hint(text)
        return CodexRateLimitError, (
            ("Codex quota exhausted." if exhausted else "Codex rate limited.")
            + reset_hint
            + " Wait and retry, or delegate to a cheaper model "
              "(e.g. gpt-6-luna) or a lower effort."
        )

    # Anchored to an HTTP status or to codex's own remediation hint, rather
    # than the bare "unauthorized" / "authentication failed" / "please login"
    # substrings this used to accept — those fire on any stderr that merely
    # mentions the word, which is most of them.
    #
    # An expired login is prose with neither anchor (codex-cli 0.167.0
    # through 0.175.0): "Your access token could not be refreshed because your refresh
    # token was already used. Please log out and sign in again." Match codex's
    # own sentence, not "refresh token": MCP servers log failed token
    # refreshes of their own.
    is_auth_error = re.search(
        r"(?:http|status|code)\s+401\b|401\s+unauthorized|\bcodex\s+login\b"
        r"|access token could not be refreshed",
        lowered,
    ) is not None
    if is_auth_error:
        return CodexAuthError, (
            "Codex CLI authentication failed. Your session may have expired.\n"
            "Fix: run `codex login` to re-authenticate with your ChatGPT account."
        )

    # A CLI older than 0.161 has no --cyber-access-program and rejects the
    # argv outright (exit 2), before any turn starts. The server checks for
    # the flag before passing it, so this is reached only if the CLI was
    # downgraded between launch and run.
    if "unexpected argument '--cyber-access-program'" in lowered:
        return CodexError, (
            "This codex CLI cannot request Daybreak: --cyber-access-program "
            "needs codex-cli 0.161 or newer. Run `codex update`; until then, "
            "new jobs and follow-ups run without Daybreak."
        )

    # The backend's two refusals of a requested cyber program (codex-cli
    # 0.159.2, unchanged in 0.167.0): the account is not approved for it, or
    # the model does not offer it (its catalog entry then lists only
    # `standard`).
    if (
        "cyber access program is not authorized" in lowered
        or re.search(r"daybreak isn.t available for this model", lowered)
    ):
        return CodexError, (
            "Codex refused Daybreak for this model or account. The server "
            "requests it only when the live catalog offers it, so the "
            "account's access may have changed. Set CODEX_PREFER_DAYBREAK=false "
            "to run without Daybreak, or check codex_models. A follow-up keeps "
            "its thread's Daybreak setting whatever the preference; pass "
            "`model` to have it re-resolved."
        )

    if "not supported when using codex with a chatgpt account" in lowered:
        # A retired slug gets here when a stale catalog still lists it.
        replacement = next(
            (f" {hint}" for slug, hint in models.DEPRECATED_MODELS.items()
             if f"'{slug}'" in lowered), ""
        )
        return CodexError, (
            "Codex rejected the model. This usually means the slug is "
            "deprecated or unavailable on your plan, or newer than your "
            f"codex CLI (run `codex update`).{replacement}"
        )

    return None


def _classify_failure(stderr: str, turn_error: str, exit_code: int) -> None:
    """Raise a typed error for a known failure pattern.

    Only called when codex exited non-zero. Two rules, both learned the hard
    way:

    turn_error is read first because it is codex's own structured account of
    why the turn died, while stderr is a channel we merely share: the MCP
    servers in the user's codex config log their own failures into it, on
    successful runs too. Preferring stderr — as `stderr or turn_error` did,
    and stderr is almost never empty — collected the model's real reason and
    then discarded it in favour of somebody else's noise.

    The raw text is then appended to whatever we raise. No pattern can be
    trusted to attribute a line of a shared stream to codex rather than to a
    bystander: an MCP server logging `HTTP 401 Unauthorized` at startup reads
    exactly like an expired session. So a classification is a hint about what
    to try, never a replacement for the evidence — the failure we hid used to
    be the one the user actually needed to see.
    """
    detail = " | ".join(
        part.strip() for part in (turn_error, stderr) if part and part.strip()
    )

    # One source decides, and it is turn_error whenever codex produced one —
    # not merely when turn_error happens to match something we recognise.
    # Falling through on an unrecognised turn_error hands the verdict straight
    # back to the bystanders: codex reporting an unknown model slug, plus a
    # notion MCP server's routine token refresh 401, classifies as auth_error
    # and sends the user to `codex login` for a typo. Recognising nothing is
    # not the same as having nothing to go on.
    source = turn_error if (turn_error and turn_error.strip()) else stderr
    matched = _match_failure(source) if (source and source.strip()) else None

    if matched is not None:
        error_class, message = matched
        raise error_class(
            f"{message}\n\nCodex reported (exit {exit_code}): {detail[:1500]}"
        )

    raise CodexError(f"Codex CLI failed (exit {exit_code}): {detail[:2000]}")


def build_command(
    model: str,
    effort: str,
    sandbox: str,
    output_file: str,
    schema_file: str | None = None,
    resume_thread_id: str | None = None,
    cyber_access_program: str | None = None,
) -> list[str]:
    """Build the codex argv.

    `exec` and `exec resume` accept different flags; see the module docstring.
    """
    codex_bin = find_codex_binary()

    if resume_thread_id:
        cmd = [codex_bin, "exec", "resume", resume_thread_id]
        # resume has no --sandbox flag; the config override is the only route.
        cmd += ["-c", f'sandbox_mode="{sandbox}"']
    else:
        cmd = [codex_bin, "exec"]
        cmd += ["--sandbox", sandbox]
        # resume rejects --color, so it is only ever set on a fresh exec.
        cmd += ["--color", "never"]

    cmd += ["--model", model]
    cmd += _effort_args(effort)
    cmd += ["--skip-git-repo-check", "--json"]
    cmd += ["-o", output_file]

    if schema_file:
        cmd += ["--output-schema", schema_file]

    # Per turn, on resume too: the flag does not carry over from the thread's
    # earlier turns.
    if cyber_access_program:
        cmd += ["--cyber-access-program", cyber_access_program]
    else:
        # `/daybreak` in the interactive CLI saves `daybreak = true` as the
        # config.toml default, and a thread started under it keeps it on
        # resume. Left to apply here, it would put jobs under Daybreak that
        # report none, and codex refuses to start a model that Daybreak does
        # not cover, our default included.
        cmd += ["-c", "daybreak=false"]

    # Read the prompt from stdin rather than argv.
    cmd.append("-")
    return cmd


# Test/lint/build runners, matched as invocations rather than as bare words.
_VERIFY_COMMAND_PATTERN = (
    r"(?:^|[;&|]\s*|\s)(?:pytest|jest|vitest|ruff|eslint|tsc|mypy|rspec|phpunit)\b"
    r"|\b(?:npm|pnpm|yarn|bun)\s+(?:run\s+)?(?:test|lint|build|typecheck)\b"
    r"|\b(?:make|cargo|go|dotnet|mvn|gradle)\s+(?:test|build|check|lint)\b"
    r"|\bpython\s+-m\s+(?:pytest|unittest|mypy)\b"
)


def _phase_for_item(item: dict, current: str) -> str:
    """Map a Codex event item to a coarse progress phase."""
    item_type = item.get("type")

    if item_type == "file_change":
        return "editing"
    if item_type == "command_execution":
        command = str(item.get("command", ""))
        # Match real test/lint invocations only. A bare \btest\b would fire on
        # things like `rg --files -g '*test*'`, which is exploration, not
        # verification — and mislabelling that had the phase jump to
        # "verifying" three seconds into a read-only run.
        if re.search(_VERIFY_COMMAND_PATTERN, command, re.IGNORECASE):
            return "verifying"
        # Don't downgrade editing back to investigating on an incidental command.
        return current if current in ("editing", "verifying") else "investigating"
    if item_type in ("web_search", "mcp_tool_call"):
        return "researching"
    if item_type == "reasoning":
        return current if current != "starting" else "thinking"
    return current


def new_run_state() -> dict:
    """What a run learns from codex's event stream."""
    return {"thread_id": None, "usage": None, "phase": "starting", "timed_out": False,
            "turn_error": None, "stream_error": None}


def apply_event(event: dict, state: dict) -> None:
    """Fold one `codex exec --json` event into the run state."""
    event_type = event.get("type")
    if event_type == "thread.started":
        state["thread_id"] = event.get("thread_id")
    elif event_type == "turn.completed":
        state["usage"] = event.get("usage")
    elif event_type == "turn.failed":
        state["turn_error"] = json.dumps(event.get("error", {}))[:500]
    elif event_type == "error":
        # A standalone `error` event. Codex usually emits one alongside
        # turn.failed, but not always — and when it is the only structured
        # account of the failure, the alternative is classifying off stderr,
        # which belongs to every MCP server codex loaded rather than to codex.
        # Kept separate so a real turn.failed still outranks it.
        state["stream_error"] = str(event.get("message", ""))[:500]
    elif event_type == "item.completed":
        item = event.get("item", {})
        state["phase"] = _phase_for_item(item, state["phase"])


def terminate_group(proc: subprocess.Popen, sig: int) -> None:
    """Signal codex *and its descendants*.

    Killing the direct child is not enough, and this is the whole bug: codex
    spawns MCP servers and shells, they inherit the stdout pipe, and killing
    only codex leaves them holding its write end open. The reader then never
    sees EOF, so the watchdog fires, codex dies, and the run blocks on
    regardless — the job pinned at `running` with its deadline long gone and
    CODEX_TIMEOUT guaranteeing nothing. Reaping the group closes the pipe.
    """
    try:
        os.killpg(os.getpgid(proc.pid), sig)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except OSError:
            pass


@contextmanager
def supervise(proc: subprocess.Popen, timeout: int, state: dict):
    """Enforce the timeout on a codex process and never leave it behind.

    `proc` must lead its own process group (start_new_session=True), so it can
    be signalled together with everything it spawns without taking this worker
    down too — see terminate_group, which is the only reason the timeout is
    enforceable at all.
    """
    def _kill():
        # Nothing to time out if it already finished. The timer can fire in
        # the gap between the reader draining and watchdog.cancel() landing,
        # and setting the flag there would report a completed run — output
        # and all — as a timeout.
        if proc.poll() is not None:
            return
        state["timed_out"] = True
        terminate_group(proc, signal.SIGKILL)

    watchdog = threading.Timer(timeout, _kill)
    watchdog.start()
    try:
        yield
    finally:
        watchdog.cancel()
        if proc.stdout:
            proc.stdout.close()
        # If we leave this block by an exception — on_event raising because a
        # job write failed, or SIGTERM becoming SystemExit in the worker —
        # codex is still running, and would carry on editing files and burning
        # quota with nobody reading its output. Never leave it, or its
        # children, behind.
        if proc.poll() is None:
            terminate_group(proc, signal.SIGKILL)
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass


def finish_run(state: dict, exit_code: int, output_file: str, stderr_file: str,
               schema_file: str | None, timeout: int) -> dict:
    """Turn a finished run into the result dict, or raise its typed error.

    A non-zero exit_code means the turn failed; its cause is classified from
    the structured error first, then from stderr.
    """
    output = ""
    if os.path.exists(output_file):
        with open(output_file) as handle:
            output = handle.read()

    stderr = ""
    if os.path.exists(stderr_file):
        with open(stderr_file) as handle:
            stderr = handle.read()

    if state["timed_out"]:
        # Always report a timeout as a timeout. Salvage partial work when there
        # is any — a long task that produced a usable answer before the
        # deadline is still worth reading — but an empty one is the same event
        # and must not be reported as a generic failure just because nothing
        # happened to be written yet.
        return {
            "thread_id": state["thread_id"],
            "usage": state["usage"],
            "output": output or (
                f"Codex timed out after {timeout}s with no output. "
                f"Increase CODEX_TIMEOUT, lower the effort, or narrow the task."
            ),
            "structured_output": _parse_structured(output, schema_file),
            "timed_out": True,
            "exit_code": exit_code,
        }

    if exit_code != 0:
        codex_error = state["turn_error"] or state["stream_error"] or ""
        _classify_failure(stderr, codex_error, exit_code)

    return {
        "thread_id": state["thread_id"],
        "usage": state["usage"],
        "output": output,
        "structured_output": _parse_structured(output, schema_file),
        "timed_out": False,
        "exit_code": exit_code,
    }


def run_codex(
    project_dir: str,
    prompt: str,
    model: str,
    effort: str,
    sandbox: str,
    output_file: str,
    prompt_file: str,
    stderr_file: str,
    timeout: int,
    schema_file: str | None = None,
    resume_thread_id: str | None = None,
    cyber_access_program: str | None = None,
    on_event=None,
    on_spawn=None,
) -> dict:
    """Run codex, streaming its JSONL events.

    Returns {thread_id, usage, output, structured_output, timed_out, exit_code,
    rollout_path}. Raises the typed Codex errors on a recognized failure.

    rollout_path is the thread's on-disk record, or None if there is none. The
    caller reads from it which cyber program codex sent.

    on_spawn(pid) is called as soon as codex starts, so the caller can record
    the pid and reap it later if this process dies without cleaning up.
    """
    cmd = build_command(
        model=model,
        effort=effort,
        sandbox=sandbox,
        output_file=output_file,
        schema_file=schema_file,
        resume_thread_id=resume_thread_id,
        cyber_access_program=cyber_access_program,
    )

    with open(prompt_file, "w") as handle:
        handle.write(prompt)

    state = new_run_state()
    # Built once: the rollout is looked up in the home codex ran under, not in
    # whatever CODEX_HOME_DIR says by the time it finishes.
    env = build_env()

    # stderr goes to a file rather than a second pipe: draining only stdout
    # while stderr fills its pipe buffer would deadlock on a chatty run.
    with open(prompt_file, "rb") as stdin_handle, open(stderr_file, "w") as err_handle:
        proc = subprocess.Popen(
            cmd,
            cwd=project_dir,
            env=env,
            stdin=stdin_handle,
            stdout=subprocess.PIPE,
            stderr=err_handle,
            text=True,
            # Codex leads its own process group; see supervise.
            start_new_session=True,
        )

        if on_spawn:
            on_spawn(proc.pid)

        with supervise(proc, timeout, state):
            for line in proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue

                apply_event(event, state)
                if on_event:
                    on_event(event, state)
            proc.wait()

    result = finish_run(state, proc.returncode, output_file, stderr_file,
                        schema_file, timeout)
    result["rollout_path"] = find_rollout(state["thread_id"], env["CODEX_HOME"])
    return result


def find_rollout(thread_id: str | None, codex_home: str) -> str | None:
    """The rollout file codex wrote for a thread, or None if there is none.

    exec reports only the thread id. Codex names each rollout
    `sessions/YYYY/MM/DD/rollout-<timestamp>-<thread_id>.jsonl` under
    CODEX_HOME, and a resumed thread appends to the file it started in.
    """
    if not thread_id:
        return None
    pattern = os.path.join(
        codex_home, "sessions", "*", "*", "*",
        f"rollout-*-{glob.escape(thread_id)}.jsonl",
    )
    matches = sorted(glob.glob(pattern))
    return matches[-1] if matches else None


def _parse_structured(output: str, schema_file: str | None) -> dict | None:
    """Parse the final message as JSON when a schema was requested."""
    if not schema_file or not output.strip():
        return None
    try:
        return json.loads(output)
    except json.JSONDecodeError:
        return None


# ---------------------------------------------------------------------------
# Prompt construction
# ---------------------------------------------------------------------------

_FOLLOW_THROUGH = """<follow_through>
Keep working until the task is genuinely complete. Do not stop at the first
plausible answer, and do not hand back a plan when the task asked for the work
itself. If an approach fails, try another before giving up.

If the task is ambiguous, choose the most reasonable interpretation, state it
explicitly, and proceed. You are running non-interactively — nobody can answer
a clarifying question mid-run.
</follow_through>"""

_GROUNDING = """<grounding>
Ground every claim in files you actually opened. Never describe code you have
not read, and never invent a file path, function, or test result. Cite the
files you relied on.
</grounding>"""

_VERIFICATION = """<verification>
Verify your own work before finishing:
- Re-read every region you changed and confirm it is correct in context.
- If a test suite exists, run the relevant tests and report the real output.
- Report only results you actually observed. "Should work" is not verification.
- If you could not verify something, say so plainly and explain why.
</verification>"""

_REPORT_CONTRACT = """<output_contract>
End with exactly this structure:

## Summary
What you did, in 2-3 sentences.

## Changes
Every file you modified and why. Write "None" if you changed nothing.

## Verification
Commands you ran and their actual results. Write "None run" if you ran none.

## Confidence
high / medium / low — and what would raise it.

## Open questions
Anything that needs a human decision. Write "None" if there are none.
</output_contract>"""


def _sandbox_block(write: bool) -> str:
    if write:
        return """<constraints>
You may modify files in this workspace.
- Make the minimal change the task requires. Touch nothing unrelated.
- Match the surrounding code's existing style and conventions.
- Do NOT create git commits unless the task explicitly asks — leave changes in
  the working tree so they can be reviewed.
- Do NOT amend history, force-push, or touch the git remote.
</constraints>"""
    return """<constraints>
This is a READ-ONLY task. Do not modify, create, or delete any file. The
sandbox enforces this — attempting a write will fail and waste the run.
Investigate and report; do not try to fix anything.
</constraints>"""


def build_delegate_prompt(
    task: str,
    project_dir: str,
    write: bool,
    context: str = "",
    has_schema: bool = False,
) -> str:
    """Build the prompt for an arbitrary delegated task."""
    context_block = f"\n<context>\n{context}\n</context>\n" if context else ""

    # With --output-schema, Codex's final message must be JSON matching the
    # schema, so the prose report contract would directly conflict with it.
    closing = (
        """<output_contract>
Your final message must be a single JSON object matching the provided schema.
No prose, no markdown fences — just the JSON.
</output_contract>"""
        if has_schema
        else _REPORT_CONTRACT
    )

    return f"""<task>
{task}
</task>
{context_block}
<working_agreement>
You are a delegated agent working in {project_dir}. You have full read access
to this repository — explore it before acting. Prefer reading the real code
over assuming how it works.
</working_agreement>

{_sandbox_block(write)}

{_FOLLOW_THROUGH}

{_GROUNDING}

{_VERIFICATION}

{closing}"""


def build_follow_up_prompt(task: str, write: bool) -> str:
    """Build a follow-up prompt for an existing thread.

    The thread already carries the original task, constraints, and everything
    Codex learned — so this stays deliberately thin. Re-sending the full
    preamble would just burn context re-establishing what it already knows.
    """
    return f"""<follow_up>
{task}
</follow_up>

{_sandbox_block(write)}

{_VERIFICATION}

{_REPORT_CONTRACT}"""


def _review_preamble(base_branch: str, focus: str, context: str) -> str:
    focus_line = ""
    if focus and focus != "all":
        focus_line = f"\nPay special attention to {focus} issues."
    context_block = f"\n## Additional Context\n{context}" if context else ""
    return f"""Run `git diff {base_branch}...HEAD --stat` to see what changed, then
`git diff {base_branch}...HEAD` for the actual changes.

For each changed file, read the FULL file to understand context — not just the
diff hunks. Explore related files, imports, callers, and tests to understand
impact.{focus_line}{context_block}"""


_PRIORITY_SCHEME = """- **P0**: Critical — security vulnerabilities, data loss, crashes, auth bypass
- **P1**: High — significant bugs, logic errors, race conditions, missing error handling
- **P2**: Medium — edge cases, potential issues under specific conditions, incomplete validation
- **P3**: Low — minor improvements, style suggestions, documentation gaps"""


def build_review_prompt(base_branch: str, focus: str, context: str) -> str:
    """Review-only: findings, no changes."""
    return f"""Review the code changes on the current branch compared to {base_branch}.

{_review_preamble(base_branch, focus, context)}

Produce prioritized findings:
{_PRIORITY_SCHEME}

For each finding report:
- Priority (P0/P1/P2/P3)
- Category (bug/security/performance/logic/edge-case)
- File and line number
- Description with evidence from the code
- Suggested fix
- Confidence (0-1)
- Any questions or ambiguity about the right fix approach

{_GROUNDING}

Do NOT modify any files. This is a review-only pass."""


def build_review_and_fix_prompt(base_branch: str, focus: str, context: str) -> str:
    """Review + auto-fix clear-cut P0-P2."""
    return f"""Review and fix the code changes on the current branch compared to {base_branch}.

## Step 1: Review

{_review_preamble(base_branch, focus, context)}

## Step 2: Produce Prioritized Findings

{_PRIORITY_SCHEME}

## Step 3: Auto-Fix (P0-P2 only, when clear-cut)

For each P0, P1, and P2 finding, decide:
- **If the fix is clear-cut** (you are confident, there is one obvious correct
  fix, no ambiguity): apply the fix directly. Make the minimal change needed.
  Run tests after each fix if a test suite exists.
- **If you have ANY questions or uncertainty** (multiple valid approaches,
  unclear intent, needs human context, trade-off involved): do NOT fix it.
  Report it with your specific question so the developer can decide.

NEVER auto-fix a finding if you are unsure about the right approach. When in
doubt, report and ask.

P3 findings: NEVER fix. Report only.

Do NOT create git commits — leave changes in the working tree for review.

{_GROUNDING}

## Step 4: Report

### Auto-Fixed (P0-P2, clear-cut)
For each fix applied: priority, description, file(s) changed, what you changed
and why, test results.

### Needs Human Decision (P0-P2, has questions)
For each item NOT fixed: priority, description, file and line, your specific
question or the trade-off, your recommended approach.

### For Awareness (P3)
Description, file and line, why it's low priority.

### Summary
- Total findings: N (X auto-fixed, Y need human decision, Z for awareness)
- Files modified: [list]
- Tests run: pass/fail"""


def build_fix_prompt(findings: str, context: str) -> str:
    """Targeted fix pass for approved findings."""
    guidance = f"\n## Guidance\n{context}\n" if context else ""
    return f"""Fix the following specific issues in this repository.

## Approved Findings to Fix
{findings}
{guidance}
Rules:
- Fix ONLY the issues listed above — nothing else
- Make the minimal change needed for each fix
- Read the full file and related files for context before making changes
- Run tests after each fix if a test suite exists
- If a fix would require a large refactor, explain what's needed instead of
  applying it
- One logical change per fix — do not combine unrelated changes
- Do NOT create git commits — leave changes in the working tree for review

{_GROUNDING}

After fixing, report:
- What you changed for each finding
- Files modified
- Test results"""
