"""Tests for the MCP tool surface.

The worker spawn is stubbed throughout — these cover validation, job wiring,
and response shape, not real Codex runs.
"""

import asyncio
import inspect
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import config
import jobs
import models
import server as server_module
import verify
from server import (
    codex_cancel,
    codex_delegate,
    codex_fix,
    codex_follow_up,
    codex_models,
    codex_result,
    codex_review,
    codex_review_and_fix,
    codex_status,
)


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_STATE_DIR", str(tmp_path / "state"))
    # Server-tool tests must assert the documented defaults, not inherit the
    # developer's live .env (which may intentionally select another model).
    monkeypatch.setattr(config, "_ENV_FILE", tmp_path / ".env")
    monkeypatch.setattr(config, "_overridden", {})
    for key in (
        "CODEX_MODEL", "CODEX_EFFORT", "CODEX_REVIEW_MODEL",
        "CODEX_REVIEW_REASONING", "CODEX_TIMEOUT", "CODEX_PREFER_DAYBREAK",
    ):
        monkeypatch.delenv(key, raising=False)
    # Pin the catalog to the static fallback. The live one differs per account
    # (only some list Daybreak), and the default model depends on it.
    models._cache.clear()
    monkeypatch.setattr(models, "_query_catalog", lambda codex_home=None: None)
    monkeypatch.setattr(server_module, "_spawn_worker", lambda job_id: None)
    monkeypatch.setattr(server_module, "find_codex_binary", lambda: "/usr/bin/codex")
    # Never probe the developer's real codex CLI; tests that need an old one
    # say so.
    monkeypatch.setattr(server_module, "supports_cyber_access_program", lambda: True)
    # Tests simulate a live worker with their own pid; let the identity check
    # accept it (see tests/test_jobs.py for the same shim).
    monkeypatch.setattr(
        jobs, "_is_our_worker", lambda pid, job_id="", token="": pid == os.getpid()
    )
    yield


@pytest.fixture
def project(tmp_path):
    """A real git repository — what a delegation target normally is."""
    path = tmp_path / "proj"
    path.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    return str(path)


@pytest.fixture
def plain_dir(tmp_path):
    """An ordinary unversioned directory, e.g. a notes folder."""
    path = tmp_path / "notes"
    path.mkdir()
    return str(path)


def _call(fn, **kwargs):
    out = fn(**kwargs)
    if inspect.iscoroutine(out):
        out = asyncio.run(out)
    return json.loads(out)


class TestDelegateValidation:
    def test_empty_task_rejected(self, project):
        result = _call(codex_delegate, task="  ", project_dir=project)
        assert result["error"] == "invalid_request"

    def test_missing_project_dir_rejected(self):
        result = _call(codex_delegate, task="do x", project_dir="")
        assert result["error"] == "invalid_request"

    def test_nonexistent_project_dir_rejected(self):
        result = _call(codex_delegate, task="do x", project_dir="/no/such/dir")
        assert result["error"] == "invalid_request"
        assert "does not exist" in result["message"]

    def test_deprecated_model_rejected_before_spawning(self, project):
        result = _call(
            codex_delegate, task="do x", project_dir=project, model="gpt-5.3-codex"
        )
        assert result["error"] == "invalid_model"

    def test_effort_unsupported_by_model_rejected(self, project):
        # Catching this here saves a doomed run rather than failing 20 min in.
        result = _call(
            codex_delegate, task="do x", project_dir=project,
            model="gpt-5.6-luna", effort="ultra",
        )
        assert result["error"] == "invalid_model"
        assert "not supported" in result["message"]

    def test_negative_timeout_rejected(self, project):
        result = _call(
            codex_delegate, task="do x", project_dir=project, timeout=-5
        )
        assert result["error"] == "invalid_request"


class TestDelegateLaunch:
    def test_defaults_to_read_only(self, project):
        result = _call(codex_delegate, task="do x", project_dir=project)
        assert result["status"] == "started"
        assert result["sandbox"] == "read-only"

    def test_write_opts_into_workspace_write(self, project):
        result = _call(codex_delegate, task="do x", project_dir=project, write=True)
        assert result["sandbox"] == "workspace-write"

    def test_uses_configured_default_model(self, project):
        result = _call(codex_delegate, task="do x", project_dir=project)
        assert result["model"] == "gpt-6.2-sol"
        assert result["effort"] == "high"

    def test_model_override(self, project):
        result = _call(
            codex_delegate, task="do x", project_dir=project,
            model="gpt-5.6-sol", effort="ultra",
        )
        assert result["model"] == "gpt-5.6-sol"
        assert result["effort"] == "ultra"

    def test_job_is_persisted_with_request(self, project):
        result = _call(
            codex_delegate, task="do x", project_dir=project,
            verify_command="pytest -q", context="ctx",
        )
        record = jobs.read_job(result["job_id"])
        assert record["request"]["task"] == "do x"
        assert record["request"]["verify_command"] == "pytest -q"
        assert record["request"]["context"] == "ctx"
        assert record["status"] == "queued"

    def test_project_dir_is_absolutised(self, project, monkeypatch):
        monkeypatch.chdir(os.path.dirname(project))
        result = _call(
            codex_delegate, task="do x", project_dir=os.path.basename(project)
        )
        assert result["project_dir"] == project

    def test_result_schema_is_stored(self, project):
        schema = {"type": "object", "properties": {"a": {"type": "string"}}}
        result = _call(
            codex_delegate, task="do x", project_dir=project, result_schema=schema
        )
        record = jobs.read_job(result["job_id"])
        assert record["request"]["result_schema"] == schema

    def test_next_step_names_the_job(self, project):
        result = _call(codex_delegate, task="do x", project_dir=project)
        assert result["job_id"] in result["next_step"]


class TestRepoLock:
    def _running(self, project, write):
        started = _call(
            codex_delegate, task="first", project_dir=project, write=write
        )
        jobs.update_job(started["job_id"], status="running", worker_pid=os.getpid())
        return started["job_id"]

    def test_second_writer_is_rejected(self, project):
        first = self._running(project, write=True)
        result = _call(codex_delegate, task="second", project_dir=project, write=True)
        assert result["error"] == "repo_busy"
        assert result["blocking_job_id"] == first
        assert "corrupt each other" in result["message"]

    def test_reader_rejected_while_a_writer_runs(self, project):
        self._running(project, write=True)
        result = _call(codex_delegate, task="second", project_dir=project)
        assert result["error"] == "repo_busy"

    def test_writer_rejected_while_a_reader_runs(self, project):
        self._running(project, write=False)
        result = _call(codex_delegate, task="second", project_dir=project, write=True)
        assert result["error"] == "repo_busy"

    def test_two_readers_are_allowed(self, project):
        self._running(project, write=False)
        result = _call(codex_delegate, task="second", project_dir=project)
        assert result["status"] == "started"

    def test_other_repos_are_unaffected(self, project, tmp_path):
        other = tmp_path / "other"
        other.mkdir()
        self._running(project, write=True)
        result = _call(codex_delegate, task="second", project_dir=str(other), write=True)
        assert result["status"] == "started"

    def test_lock_releases_when_the_job_finishes(self, project):
        first = self._running(project, write=True)
        jobs.update_job(first, status="completed", worker_pid=None)
        result = _call(codex_delegate, task="second", project_dir=project, write=True)
        assert result["status"] == "started"

    def test_review_and_fix_takes_the_write_lock(self, project):
        self._running(project, write=False)
        result = _call(codex_review_and_fix, project_dir=project)
        assert result["error"] == "repo_busy"

    def test_message_names_the_remedies(self, project):
        self._running(project, write=True)
        result = _call(codex_delegate, task="second", project_dir=project, write=True)
        assert "codex_status" in result["message"]
        assert "codex_cancel" in result["message"]

    def test_no_job_is_created_when_rejected(self, project):
        self._running(project, write=True)
        _call(codex_delegate, task="second", project_dir=project, write=True)
        # The rejected launch must not leave a phantom record behind.
        assert len(jobs.list_jobs()) == 1


class TestFollowUp:
    def test_unknown_job_rejected(self):
        result = _call(codex_follow_up, job_id="nope", task="more")
        assert result["error"] == "job_not_found"

    def test_job_without_thread_id_is_not_resumable(self, project):
        started = _call(codex_delegate, task="do x", project_dir=project)
        jobs.update_job(started["job_id"], status="failed", thread_id=None)
        result = _call(codex_follow_up, job_id=started["job_id"], task="more")
        assert result["error"] == "not_resumable"

    def test_active_job_cannot_take_a_follow_up(self, project):
        started = _call(codex_delegate, task="do x", project_dir=project)
        jobs.update_job(
            started["job_id"], status="running", thread_id="t-1",
            worker_pid=os.getpid(),
        )
        result = _call(codex_follow_up, job_id=started["job_id"], task="more")
        assert result["error"] == "job_active"

    def test_resumes_thread_and_inherits_settings(self, project):
        started = _call(
            codex_delegate, task="do x", project_dir=project, model="gpt-5.6-sol"
        )
        jobs.update_job(
            started["job_id"], status="completed", thread_id="thread-xyz",
            worker_pid=None,
        )
        result = _call(codex_follow_up, job_id=started["job_id"], task="more")
        assert result["status"] == "started"
        record = jobs.read_job(result["job_id"])
        assert record["request"]["resume_thread_id"] == "thread-xyz"
        assert record["request"]["model"] == "gpt-5.6-sol"
        assert record["request"]["parent_job_id"] == started["job_id"]

    def test_empty_task_rejected(self, project):
        result = _call(codex_follow_up, job_id="x", task="")
        assert result["error"] == "invalid_request"


class TestStatus:
    def test_unknown_job(self):
        assert _call(codex_status, job_id="nope")["error"] == "job_not_found"

    def test_lists_all_jobs_when_id_omitted(self, project):
        _call(codex_delegate, task="a", project_dir=project)
        _call(codex_delegate, task="b", project_dir=project)
        result = _call(codex_status)
        assert result["count"] == 2

    def test_reports_phase_and_log(self, project):
        started = _call(codex_delegate, task="do x", project_dir=project)
        jobs.append_log(started["job_id"], "phase → editing")
        result = _call(codex_status, job_id=started["job_id"])
        assert result["status"] == "queued"
        assert any("editing" in line for line in result["log_tail"])

    def test_terminal_job_suggests_result(self, project):
        started = _call(codex_delegate, task="do x", project_dir=project)
        jobs.update_job(started["job_id"], status="completed", worker_pid=None)
        result = _call(codex_status, job_id=started["job_id"], wait=True)
        assert "codex_result" in result["next_step"]

    def test_prefix_lookup_works(self, project):
        started = _call(codex_delegate, task="do x", project_dir=project)
        result = _call(codex_status, job_id=started["job_id"][:14])
        assert result["job_id"] == started["job_id"]

    def test_wait_leaves_server_free_for_other_calls(self, project, monkeypatch):
        # Claude Code backgrounds a long wait=True call and keeps working, so
        # the agent's next codex tool call must not queue behind the wait.
        # Reconciling a running record forks `ps` (here: a slow stub), and
        # that must happen off the event loop.
        monkeypatch.setattr(server_module, "_POLL_SECONDS", 0.05)
        started = _call(codex_delegate, task="do x", project_dir=project)
        job_id = started["job_id"]
        jobs.update_job(job_id, status="running", worker_pid=os.getpid())

        def slow_worker_check(pid, job_id="", token=""):
            time.sleep(0.5)
            return pid == os.getpid()

        monkeypatch.setattr(jobs, "_is_our_worker", slow_worker_check)

        async def scenario():
            waiter = asyncio.create_task(server_module.server.call_tool(
                "codex_status",
                {"job_id": job_id, "wait": True, "timeout_seconds": 30},
            ))
            t0 = time.monotonic()
            await asyncio.sleep(0.1)
            loop_stall = time.monotonic() - t0
            await server_module.server.call_tool("codex_status", {})
            listed_while_waiting = not waiter.done()
            jobs.update_job(job_id, status="completed", worker_pid=None)
            await asyncio.wait_for(waiter, 10)
            return loop_stall, listed_while_waiting

        loop_stall, listed_while_waiting = asyncio.run(scenario())
        assert loop_stall < 0.4
        assert listed_while_waiting

    def test_wait_expiry_says_to_wait_again(self, project, monkeypatch):
        monkeypatch.setattr(server_module, "_POLL_SECONDS", 0.01)
        started = _call(codex_delegate, task="do x", project_dir=project)
        result = _call(codex_status, job_id=started["job_id"], wait=True,
                       timeout_seconds=1)
        assert f"codex_status('{started['job_id']}', wait=True)" in result["note"]

    def test_wait_is_capped_under_claude_codes_idle_limit(self, project, monkeypatch):
        started = _call(codex_delegate, task="do x", project_dir=project)
        # Each clock read jumps 1000s, so the wait ends on its first recheck.
        clock = iter(range(0, 10**6, 1000))
        monkeypatch.setattr(server_module.time, "time", lambda: next(clock))
        monkeypatch.setattr(server_module, "_POLL_SECONDS", 0)
        result = _call(codex_status, job_id=started["job_id"], wait=True,
                       timeout_seconds=3600)
        assert "after 1500s" in result["note"]


class TestResult:
    def test_active_job_says_not_ready(self, project):
        started = _call(codex_delegate, task="do x", project_dir=project)
        jobs.update_job(started["job_id"], status="running", worker_pid=os.getpid())
        result = _call(codex_result, job_id=started["job_id"])
        assert "still running" in result["message"]
        assert "output" not in result

    def test_completed_job_returns_output_and_verification(self, project):
        started = _call(codex_delegate, task="do x", project_dir=project)
        jobs.update_job(
            started["job_id"], status="completed", worker_pid=None,
            output="done!", verification={"verified": True, "checks": []},
            usage={"output_tokens": 5},
        )
        result = _call(codex_result, job_id=started["job_id"])
        assert result["output"] == "done!"
        assert result["verification"]["verified"] is True
        assert result["usage"]["output_tokens"] == 5

    def test_timeout_job_flags_partial_output(self, project):
        started = _call(codex_delegate, task="do x", project_dir=project)
        jobs.update_job(
            started["job_id"], status="timeout", worker_pid=None, output="partial"
        )
        result = _call(codex_result, job_id=started["job_id"])
        assert "partial" in result["message"]

    def test_defaults_to_latest_job(self, project):
        _call(codex_delegate, task="a", project_dir=project)
        second = _call(codex_delegate, task="b", project_dir=project)
        jobs.update_job(second["job_id"], status="completed", worker_pid=None)
        assert _call(codex_result)["job_id"] == second["job_id"]

    def test_no_jobs_at_all(self):
        assert _call(codex_result)["error"] == "job_not_found"


class TestCancel:
    def test_unknown_job(self):
        assert _call(codex_cancel, job_id="nope")["error"] == "job_not_found"

    def test_terminal_job_is_a_no_op(self, project):
        started = _call(codex_delegate, task="do x", project_dir=project)
        jobs.update_job(started["job_id"], status="completed", worker_pid=None)
        result = _call(codex_cancel, job_id=started["job_id"])
        assert "already finished" in result["message"]

    def test_cancel_signals_the_live_worker_tree(self, project, monkeypatch):
        killed = []
        monkeypatch.setattr(
            jobs, "terminate_tree", lambda record: killed.append(record["worker_pid"])
        )
        monkeypatch.setattr(jobs, "reap_orphan_codex", lambda record: False)
        started = _call(codex_delegate, task="do x", project_dir=project)
        # A live pid: the only case where there is anything to signal.
        jobs.update_job(started["job_id"], status="running", worker_pid=os.getpid())
        _call(codex_cancel, job_id=started["job_id"])
        assert killed == [os.getpid()]
        assert jobs.is_cancel_requested(started["job_id"])

    def test_cancel_of_dead_worker_reports_settled_state(self, project, monkeypatch):
        killed = []
        monkeypatch.setattr(jobs, "terminate_tree", lambda pid: killed.append(pid))
        started = _call(codex_delegate, task="do x", project_dir=project)
        jobs.update_job(started["job_id"], status="running", worker_pid=999999)
        result = _call(codex_cancel, job_id=started["job_id"])
        # Reconcile settles a dead-worker job on read, so there is nothing left
        # to signal — cancelling it is a no-op report, not a kill.
        assert killed == []
        assert result["status"] in jobs.TERMINAL_STATUSES
        assert "already finished" in result["message"]


class TestReviewTools:
    def test_review_is_read_only(self, project):
        result = _call(codex_review, project_dir=project)
        assert result["sandbox"] == "read-only"
        assert result["kind"] == "review"

    def test_review_and_fix_is_write(self, project):
        result = _call(codex_review_and_fix, project_dir=project)
        assert result["sandbox"] == "workspace-write"

    def test_review_passes_base_branch_and_focus(self, project):
        result = _call(
            codex_review, project_dir=project, base_branch="develop", focus="security"
        )
        record = jobs.read_job(result["job_id"])
        assert record["request"]["base_branch"] == "develop"
        assert record["request"]["focus"] == "security"

    def test_fix_requires_findings(self, project):
        assert _call(codex_fix, project_dir=project, findings="")["error"] == (
            "invalid_request"
        )

    def test_fix_is_write(self, project):
        result = _call(codex_fix, project_dir=project, findings="P1: bug in x")
        assert result["sandbox"] == "workspace-write"


class TestModelsTool:
    def test_lists_models_and_configured_default(self):
        result = _call(codex_models)
        assert "gpt-6.2-sol" in result["models"]
        assert result["configured_default"]["model"] == "gpt-6.2-sol"
        assert "gpt-5.3-codex" in result["deprecated"]

    def test_configured_default_reports_its_daybreak_program(
        self, daybreak_account, monkeypatch
    ):
        monkeypatch.setenv("CODEX_MODEL", "gpt-5.6-sol")
        result = _call(codex_models)
        assert result["configured_default"]["model"] == "gpt-5.6-sol"
        assert result["configured_default"]["cyber_access_program"] == "daybreak_blue"


def _live_catalog(*slugs, daybreak=()):
    """A live catalog; slugs in `daybreak` are offered the Daybreak program."""
    return {
        slug: {
            "efforts": ["low", "medium", "high", "xhigh", "max", "ultra"],
            "default_effort": "medium",
            "display_name": slug,
            "description": "",
            "cyber_access_programs": (
                ["standard", "daybreak_blue"] if slug in daybreak else ["standard"]
            ),
        }
        for slug in slugs
    }


@pytest.fixture
def daybreak_account(monkeypatch):
    """An account approved for Daybreak Blue, as its live catalog shows it."""
    models._cache.clear()
    monkeypatch.setattr(
        models, "_query_catalog",
        lambda codex_home=None: _live_catalog(
            "gpt-6.2-sol", "gpt-6.2-astra", "gpt-6.1-sol", "gpt-6-astra",
            "gpt-6-sol", "gpt-5.6-sol",
            daybreak=("gpt-6-sol", "gpt-5.6-sol"),
        ),
    )


class TestDaybreakProgram:
    """A model runs under Daybreak Blue when the account's catalog offers it.

    The model itself never changes: Daybreak is a program requested for the
    turn, not a slug.
    """

    def test_model_runs_as_itself_under_the_program(self, project, daybreak_account):
        result = _call(
            codex_delegate, task="do x", project_dir=project, model="gpt-5.6-sol"
        )
        assert result["model"] == "gpt-5.6-sol"
        assert result["cyber_access_program"] == "daybreak_blue"

    def test_configured_model_gets_it_too(
        self, project, daybreak_account, monkeypatch
    ):
        monkeypatch.setenv("CODEX_MODEL", "gpt-5.6-sol")
        result = _call(codex_review, project_dir=project)
        assert result["model"] == "gpt-5.6-sol"
        assert result["cyber_access_program"] == "daybreak_blue"

    def test_default_gpt6_2_sol_is_not_downgraded(self, project, daybreak_account):
        result = _call(codex_delegate, task="do x", project_dir=project)
        assert result["model"] == "gpt-6.2-sol"

    def test_gpt6_sol_runs_as_itself_under_daybreak_blue(
        self, project, daybreak_account
    ):
        # The program is requested on gpt-6-sol's own turns.
        result = _call(
            codex_delegate, task="do x", project_dir=project, model="gpt-6-sol"
        )
        assert result["model"] == "gpt-6-sol"
        assert result["cyber_access_program"] == "daybreak_blue"
        record = jobs.read_job(result["job_id"])
        assert record["request"]["cyber_access_program"] == "daybreak_blue"
        status = _call(codex_status, job_id=result["job_id"])
        assert status["cyber_access_program"] == "daybreak_blue"

    def test_default_gpt6_2_sol_requests_no_program(self, project, daybreak_account):
        # Daybreak on 6.2 Sol needs Daybreak Red, so its catalog lists only
        # `standard`.
        assert _call(codex_delegate, task="do x", project_dir=project)[
            "cyber_access_program"] is None

    def test_the_retired_daybreak_alias_is_rejected_with_its_replacement(
        self, project, daybreak_account
    ):
        result = _call(
            codex_delegate, task="do x", project_dir=project,
            model="gpt-daybreak-blue-latest",
        )
        assert result["error"] == "invalid_model"
        assert "gpt-6-sol" in result["message"]

    def test_a_thread_from_the_retired_alias_continues_on_its_replacement(
        self, project, daybreak_account
    ):
        # A follow-up inherits its thread's model, so a job from before the
        # retirement is refused until the caller names a live one.
        job_id = self._finished_job(project, "gpt-6-sol")
        jobs.update_job(job_id, model="gpt-daybreak-blue-latest")
        refused = _call(codex_follow_up, job_id=job_id, task="more")
        assert refused["error"] == "invalid_model"
        assert "gpt-6-sol" in refused["message"]
        result = _call(
            codex_follow_up, job_id=job_id, task="more", model="gpt-6-sol"
        )
        assert result["model"] == "gpt-6-sol"
        assert result["cyber_access_program"] == "daybreak_blue"

    def test_gpt6_sol_on_an_unapproved_account_gets_no_program(
        self, project, monkeypatch
    ):
        models._cache.clear()
        monkeypatch.setattr(
            models, "_query_catalog",
            lambda codex_home=None: _live_catalog("gpt-6-sol"),
        )
        result = _call(
            codex_delegate, task="do x", project_dir=project, model="gpt-6-sol"
        )
        assert result["cyber_access_program"] is None

    def test_configured_default_reports_the_program(
        self, daybreak_account, monkeypatch
    ):
        monkeypatch.setenv("CODEX_MODEL", "gpt-6-sol")
        result = _call(codex_models)
        assert result["configured_default"]["cyber_access_program"] == "daybreak_blue"

    def test_models_the_catalog_offers_no_daybreak_for_are_untouched(
        self, project, daybreak_account
    ):
        result = _call(
            codex_delegate, task="do x", project_dir=project, model="gpt-6-astra"
        )
        assert result["model"] == "gpt-6-astra"
        assert result["cyber_access_program"] is None

    def test_account_without_daybreak_gets_no_program(self, project, monkeypatch):
        models._cache.clear()
        monkeypatch.setattr(
            models, "_query_catalog",
            lambda codex_home=None: _live_catalog("gpt-6-sol", "gpt-5.6-sol"),
        )
        result = _call(
            codex_delegate, task="do x", project_dir=project, model="gpt-5.6-sol"
        )
        assert result["model"] == "gpt-5.6-sol"
        assert result["cyber_access_program"] is None

    def test_fallback_catalog_never_selects_daybreak(self, project):
        # The fallback carries no programs; guessing would send an unapproved
        # account a request codex refuses.
        result = _call(
            codex_delegate, task="do x", project_dir=project, model="gpt-6-sol"
        )
        assert result["model"] == "gpt-6-sol"
        assert result["cyber_access_program"] is None

    def test_can_be_turned_off(self, project, daybreak_account, monkeypatch):
        monkeypatch.setenv("CODEX_PREFER_DAYBREAK", "false")
        result = _call(
            codex_delegate, task="do x", project_dir=project, model="gpt-5.6-sol"
        )
        assert result["model"] == "gpt-5.6-sol"
        result = _call(
            codex_delegate, task="do x", project_dir=project, model="gpt-6-sol"
        )
        assert result["cyber_access_program"] is None

    def _finished_job(self, project, model):
        started = _call(codex_delegate, task="do x", project_dir=project, model=model)
        jobs.update_job(
            started["job_id"], status="completed", thread_id="t-1", worker_pid=None,
        )
        return started["job_id"]

    def test_follow_up_keeps_the_original_jobs_model(
        self, project, daybreak_account, monkeypatch
    ):
        # A thread started on the base model (swap off, or before this account
        # was approved) must not silently change model when it is resumed.
        monkeypatch.setenv("CODEX_PREFER_DAYBREAK", "false")
        job_id = self._finished_job(project, "gpt-5.6-sol")
        monkeypatch.delenv("CODEX_PREFER_DAYBREAK")
        result = _call(codex_follow_up, job_id=job_id, task="more")
        assert result["model"] == "gpt-5.6-sol"

    def test_follow_up_keeps_the_original_jobs_program(
        self, project, daybreak_account, monkeypatch
    ):
        # A Daybreak thread stays Daybreak, even if the preference changed
        # since, just as its model stays put.
        job_id = self._finished_job(project, "gpt-6-sol")
        monkeypatch.setenv("CODEX_PREFER_DAYBREAK", "false")
        result = _call(codex_follow_up, job_id=job_id, task="more")
        assert result["model"] == "gpt-6-sol"
        assert result["cyber_access_program"] == "daybreak_blue"

    def test_follow_up_with_a_new_model_re_resolves_the_program(
        self, project, daybreak_account
    ):
        job_id = self._finished_job(project, "gpt-6-sol")
        result = _call(
            codex_follow_up, job_id=job_id, task="more", model="gpt-6.1-sol"
        )
        assert result["model"] == "gpt-6.1-sol"
        assert result["cyber_access_program"] is None

    def test_old_cli_runs_without_daybreak_and_says_so(
        self, project, daybreak_account, monkeypatch
    ):
        # A pre-0.167 CLI rejects --cyber-access-program outright, which would
        # fail jobs that run fine without it.
        monkeypatch.setattr(server_module, "supports_cyber_access_program",
                            lambda: False)
        result = _call(
            codex_delegate, task="do x", project_dir=project, model="gpt-6-sol"
        )
        assert result["status"] == "started"
        assert result["cyber_access_program"] is None
        assert "codex update" in result["warning"]
        request = jobs.read_job(result["job_id"])["request"]
        assert request["cyber_access_program"] is None
        assert request["wanted_cyber_access_program"] == "daybreak_blue"

    def test_no_warning_when_daybreak_applies(self, project, daybreak_account):
        result = _call(
            codex_delegate, task="do x", project_dir=project, model="gpt-6-sol"
        )
        assert "warning" not in result

    def test_daybreak_returns_to_a_thread_after_codex_update(
        self, project, daybreak_account, monkeypatch
    ):
        # Old CLI: the first follow-up of a Daybreak thread runs without it...
        job_id = self._finished_job(project, "gpt-6-sol")
        monkeypatch.setattr(server_module, "supports_cyber_access_program",
                            lambda: False)
        degraded = _call(codex_follow_up, job_id=job_id, task="more")
        assert degraded["cyber_access_program"] is None
        jobs.update_job(degraded["job_id"], status="completed", thread_id="t-1",
                        worker_pid=None)
        # ...and the next one, after `codex update`, gets it back.
        monkeypatch.setattr(server_module, "supports_cyber_access_program",
                            lambda: True)
        restored = _call(codex_follow_up, job_id=degraded["job_id"], task="more")
        assert restored["cyber_access_program"] == "daybreak_blue"

    def test_follow_up_of_a_pre_260_record_inherits_its_program(
        self, project, daybreak_account
    ):
        job_id = self._finished_job(project, "gpt-6-sol")
        record = jobs.read_job(job_id)
        request = {k: v for k, v in record["request"].items()
                   if k != "wanted_cyber_access_program"}
        jobs.update_job(job_id, request=request)
        result = _call(codex_follow_up, job_id=job_id, task="more")
        assert result["cyber_access_program"] == "daybreak_blue"

    def test_models_tool_warns_on_an_old_cli(
        self, daybreak_account, monkeypatch
    ):
        monkeypatch.setenv("CODEX_MODEL", "gpt-6-sol")
        monkeypatch.setattr(server_module, "supports_cyber_access_program",
                            lambda: False)
        default = _call(codex_models)["configured_default"]
        assert default["cyber_access_program"] is None
        assert "codex update" in default["warning"]

    def test_follow_up_resolves_an_explicit_models_program(
        self, project, daybreak_account
    ):
        job_id = self._finished_job(project, "gpt-6.1-sol")
        result = _call(
            codex_follow_up, job_id=job_id, task="more", model="gpt-5.6-sol"
        )
        assert result["model"] == "gpt-5.6-sol"
        assert result["cyber_access_program"] == "daybreak_blue"


class TestErrorClassification:
    def test_error_type_reaches_the_caller(self, project):
        # The worker records why a job failed, but _summarize used to omit the
        # field — so a caller could not tell a quota wall from a bad slug
        # without pattern-matching prose, and the documented response to each
        # is different. Every read path must carry it.
        started = _call(codex_delegate, task="do x", project_dir=project)
        jobs.update_job(
            started["job_id"],
            status="failed",
            phase="failed",
            error="Codex quota exhausted. Wait and retry...",
            error_type="rate_limit",
            completed_at=1.0,
            worker_pid=None,
        )
        for tool in (codex_status, codex_result):
            payload = _call(tool, job_id=started["job_id"])
            assert payload["error_type"] == "rate_limit", tool.__name__

    def test_error_type_is_absent_on_a_healthy_job(self, project):
        started = _call(codex_delegate, task="do x", project_dir=project)
        assert _call(codex_status, job_id=started["job_id"])["error_type"] is None


class TestVerifyTimeout:
    def test_default_is_recorded_so_the_worker_can_read_it(self, project):
        # Regression: worker.run read verify_timeout from the request, but no
        # tool ever wrote it — so the knob was unreachable and every
        # verify_command was pinned to 900s, a fifth of the job timeout.
        started = _call(
            codex_delegate, task="do x", project_dir=project,
            verify_command="pytest -q",
        )
        record = jobs.read_job(started["job_id"])
        assert record["request"]["verify_timeout"] == verify.DEFAULT_VERIFY_TIMEOUT

    def test_caller_value_reaches_the_request(self, project):
        started = _call(
            codex_delegate, task="do x", project_dir=project,
            verify_command="pytest -q", verify_timeout=3600,
        )
        record = jobs.read_job(started["job_id"])
        assert record["request"]["verify_timeout"] == 3600

    def test_negative_is_rejected(self, project):
        result = _call(
            codex_delegate, task="do x", project_dir=project,
            verify_command="pytest -q", verify_timeout=-1,
        )
        assert result["error"] == "invalid_request"

    @pytest.mark.parametrize("tool,extra", [
        ("codex_review_and_fix", {}),
        ("codex_fix", {"findings": "P1: fix the thing"}),
    ])
    def test_exposed_on_every_tool_that_takes_a_verify_command(self, project, tool, extra):
        fn = getattr(server_module, tool)
        started = _call(
            fn, project_dir=project, verify_command="pytest -q",
            verify_timeout=1234, **extra,
        )
        record = jobs.read_job(started["job_id"])
        assert record["request"]["verify_timeout"] == 1234


class TestGitRequiredKinds:
    def test_review_outside_a_repo_is_refused(self, plain_dir):
        # Both review kinds build their prompt around `git diff <base>...HEAD`.
        # Outside a repo that command fails, so codex has no diff to read.
        result = _call(codex_review, project_dir=plain_dir)
        assert result["error"] == "not_a_repo"
        assert "codex_delegate" in result["message"]

    def test_review_and_fix_outside_a_repo_is_refused(self, plain_dir):
        # The sharp one: with no diff to justify them, it would still edit
        # unversioned files under workspace-write, unrecoverably.
        result = _call(server_module.codex_review_and_fix, project_dir=plain_dir)
        assert result["error"] == "not_a_repo"
        assert jobs.list_jobs() == []

    def test_delegate_outside_a_repo_still_works(self, plain_dir):
        # The case --skip-git-repo-check exists for: writing and research in an
        # ordinary directory. Refusing this would remove the point of the flag.
        result = _call(
            codex_delegate, task="draft the note", project_dir=plain_dir, write=True
        )
        assert result["status"] == "started"

    def test_fix_outside_a_repo_still_works(self, plain_dir):
        result = _call(
            server_module.codex_fix, project_dir=plain_dir, findings="P1: typo"
        )
        assert result["status"] == "started"

    def test_review_inside_a_repo_is_allowed(self, project):
        assert _call(codex_review, project_dir=project)["status"] == "started"

    def test_review_from_a_subdirectory_of_a_repo_is_allowed(self, project):
        sub = Path(project) / "src"
        sub.mkdir()
        assert _call(codex_review, project_dir=str(sub))["status"] == "started"


class TestUnsafeProjectDir:
    def test_write_at_home_is_refused(self, tmp_path, monkeypatch):
        # The realistic accident: /Users/brian instead of
        # /Users/brian/Documents/second-brain. workspace-write scopes codex to
        # everything below project_dir, so this is the whole home directory.
        monkeypatch.setenv("HOME", str(tmp_path))
        result = _call(
            codex_delegate, task="tidy my notes",
            project_dir=str(tmp_path), write=True,
        )
        assert result["error"] == "unsafe_project_dir"
        assert jobs.list_jobs() == []

    def test_write_at_filesystem_root_is_refused(self):
        result = _call(codex_delegate, task="do x", project_dir="/", write=True)
        assert result["error"] == "unsafe_project_dir"

    def test_denied_roots_are_matched_through_symlinks(self):
        # /tmp is a symlink to /private/tmp on macOS; comparing raw strings
        # would let the alias straight through.
        result = _call(codex_delegate, task="do x", project_dir="/tmp", write=True)
        assert result["error"] == "unsafe_project_dir"

    def test_read_only_at_home_is_also_refused(self, tmp_path, monkeypatch):
        # Same typo, different bad outcome: read-only destroys nothing but
        # still reads the whole home directory and sends it upstream. The
        # guard covers both rather than only the loud one.
        monkeypatch.setenv("HOME", str(tmp_path))
        result = _call(codex_delegate, task="what is here", project_dir=str(tmp_path))
        assert result["error"] == "unsafe_project_dir"

    def test_read_only_below_home_is_unaffected(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        notes = tmp_path / "Documents" / "second-brain"
        notes.mkdir(parents=True)
        result = _call(codex_delegate, task="what is here", project_dir=str(notes))
        assert result["status"] == "started"

    def test_write_below_home_is_unaffected(self, tmp_path, monkeypatch):
        # Membership is by equality, not containment: every real project lives
        # inside one of these roots and must stay unaffected.
        monkeypatch.setenv("HOME", str(tmp_path))
        notes = tmp_path / "Documents" / "second-brain"
        notes.mkdir(parents=True)
        result = _call(
            codex_delegate, task="draft the note",
            project_dir=str(notes), write=True,
        )
        assert result["status"] == "started"

    def test_review_and_fix_at_home_is_refused_even_if_home_is_a_repo(
        self, tmp_path, monkeypatch
    ):
        # Versioned dotfiles make ~ a git repo, so the not_a_repo check would
        # pass it. Most of ~ is still untracked, so the blast radius argument
        # is unchanged — the two guards are deliberately independent.
        monkeypatch.setenv("HOME", str(tmp_path))
        subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
        result = _call(codex_review_and_fix, project_dir=str(tmp_path))
        assert result["error"] == "unsafe_project_dir"
