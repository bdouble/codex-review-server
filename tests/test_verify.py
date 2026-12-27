"""Tests for git-grounded verification."""

import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import verify


def _git(args, cwd):
    subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    )


@pytest.fixture
def repo(tmp_path):
    _git(["init", "-q"], tmp_path)
    _git(["config", "user.email", "t@t.co"], tmp_path)
    _git(["config", "user.name", "Test"], tmp_path)
    (tmp_path / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    _git(["add", "-A"], tmp_path)
    _git(["commit", "-qm", "init"], tmp_path)
    return tmp_path


class TestParsePorcelain:
    # Input here is `git status --porcelain -z`: entries are NUL-terminated
    # rather than newline-separated, and paths are never quoted or escaped.

    def test_unstaged_modification_keeps_full_path(self):
        # Regression: `git status --porcelain` puts status in the first two
        # columns, so an unstaged edit starts with a space. Stripping the raw
        # output shifted the parse and turned "calc.py" into "alc.py".
        entries = verify._parse_porcelain(" M calc.py\0")
        assert entries == {"calc.py": " M"}

    def test_untracked_file(self):
        assert verify._parse_porcelain("?? new.py\0") == {"new.py": "??"}

    def test_staged_and_modified(self):
        assert verify._parse_porcelain("MM calc.py\0") == {"calc.py": "MM"}

    def test_rename_uses_new_path(self):
        # -z puts the source path in its own field after the entry, rather
        # than rendering "old -> new" inline.
        entries = verify._parse_porcelain("R  new.py\0old.py\0")
        assert entries == {"new.py": "R "}

    def test_rename_source_is_not_parsed_as_its_own_entry(self):
        # Regression: failing to consume the source field parses "old.py" as
        # an entry with status "ol" and path "y".
        entries = verify._parse_porcelain("R  new.py\0old-name.py\0 M calc.py\0")
        assert entries == {"new.py": "R ", "calc.py": " M"}

    def test_non_ascii_path_is_not_escaped(self):
        # Regression: without -z git C-quotes this as "caf\303\251.py", a name
        # that matches nothing on disk — so its hash read <absent> before and
        # after and a real edit to it was invisible to every signal.
        entries = verify._parse_porcelain(" M caf\u00e9.py\0")
        assert entries == {"caf\u00e9.py": " M"}

    def test_path_with_spaces(self):
        assert verify._parse_porcelain("?? my notes.md\0") == {"my notes.md": "??"}

    def test_multiple_entries(self):
        entries = verify._parse_porcelain(" M calc.py\0?? test_calc.py\0A  x.py\0")
        assert entries == {"calc.py": " M", "test_calc.py": "??", "x.py": "A "}

    def test_ignores_blank_and_short_entries(self):
        assert verify._parse_porcelain("\0\0x\0") == {}


class TestGitHelper:
    def test_git_returns_unstripped_stdout(self, repo):
        (repo / "calc.py").write_text("changed\n")
        ok, out = verify._git(["status", "--porcelain"], str(repo))
        assert ok
        # The leading status column must survive.
        assert out.startswith(" M")


class TestSnapshot:
    def test_detects_non_repo(self, tmp_path):
        assert verify.snapshot(str(tmp_path))["is_repo"] is False

    def test_clean_repo(self, repo):
        snap = verify.snapshot(str(repo))
        assert snap["is_repo"] is True
        assert snap["entries"] == {}
        assert len(snap["head"]) == 40


class TestVerify:
    def test_read_only_task_with_no_changes_passes(self, repo):
        before = verify.snapshot(str(repo))
        report = verify.verify(str(repo), before, write=False)
        assert report["verified"] is True
        assert report["git"]["files_changed"] == []

    def test_read_only_violation_fails(self, repo):
        before = verify.snapshot(str(repo))
        (repo / "calc.py").write_text("mutated\n")
        report = verify.verify(str(repo), before, write=False)
        assert report["verified"] is False
        check = next(c for c in report["checks"] if c["name"] == "read_only_respected")
        assert check["status"] == "fail"

    def test_write_task_reports_changed_files_correctly(self, repo):
        before = verify.snapshot(str(repo))
        (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n# edit\n")
        (repo / "new.py").write_text("x = 1\n")
        report = verify.verify(str(repo), before, write=True)
        # Regression guard for the truncated-path bug.
        assert report["git"]["files_changed"] == ["calc.py", "new.py"]
        assert report["verified"] is True

    def test_write_task_with_no_changes_warns_but_does_not_fail(self, repo):
        before = verify.snapshot(str(repo))
        report = verify.verify(str(repo), before, write=True)
        check = next(c for c in report["checks"] if c["name"] == "files_changed")
        assert check["status"] == "warn"
        # A warning is informative, not a failure: some write tasks correctly
        # conclude no change is needed.
        assert report["verified"] is True
        assert report["warnings"]

    def test_detects_further_edits_to_an_already_dirty_file(self, repo):
        # Regression: delegating against a dirty tree is normal. An already
        # modified file stays " M" when edited again, so a porcelain-only
        # comparison saw no change — missing the edit AND falsely warning that
        # Codex claimed work it hadn't done.
        (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n# mine\n")
        before = verify.snapshot(str(repo))
        assert before["entries"] == {"calc.py": " M"}

        (repo / "calc.py").write_text(
            "def add(a, b):\n    return a + b\n# mine\n# codex edit\n"
        )
        report = verify.verify(str(repo), before, write=True)
        assert report["git"]["files_changed"] == ["calc.py"]
        check = next(c for c in report["checks"] if c["name"] == "files_changed")
        assert check["status"] == "pass"

    def test_detects_same_line_count_edit_to_a_dirty_file(self, repo):
        # Regression: neither porcelain status (" M" either way) nor numstat
        # ("1,0" either way) moves when an edit replaces a line. Only content
        # hashing catches it.
        (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n# mine\n")
        before = verify.snapshot(str(repo))
        (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n# CODEX\n")
        assert verify._numstat(str(repo)) == before["numstat"]  # numstat blind
        report = verify.verify(str(repo), before, write=True)
        assert report["git"]["files_changed"] == ["calc.py"]

    def test_detects_edit_to_an_already_untracked_file(self, repo):
        # Untracked files never appear in numstat at all.
        (repo / "scratch.py").write_text("x = 1\n")
        before = verify.snapshot(str(repo))
        assert before["entries"] == {"scratch.py": "??"}
        (repo / "scratch.py").write_text("x = 2\n")
        report = verify.verify(str(repo), before, write=True)
        assert report["git"]["files_changed"] == ["scratch.py"]

    def test_git_failure_is_not_reported_as_verified(self, repo, monkeypatch):
        # "Could not inspect" must never become "nothing changed".
        before = verify.snapshot(str(repo))
        real_git = verify._git

        def flaky(args, cwd, timeout=60):
            if args[:2] == ["status", "--porcelain"]:
                return False, ""
            return real_git(args, cwd, timeout)

        monkeypatch.setattr(verify, "_git", flaky)
        report = verify.verify(str(repo), before, write=False)
        assert report["verified"] is False
        check = next(c for c in report["checks"] if c["name"] == "git_tracking")
        assert check["status"] == "fail"

    def test_read_only_violation_detected_on_dirty_tree(self, repo):
        (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n# mine\n")
        before = verify.snapshot(str(repo))
        (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n# mine\n# x\n")
        report = verify.verify(str(repo), before, write=False)
        assert report["verified"] is False

    def test_untouched_dirty_file_is_not_reported_as_changed(self, repo):
        # The pre-existing edit is the user's, not the task's — don't claim it.
        (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n# mine\n")
        before = verify.snapshot(str(repo))
        report = verify.verify(str(repo), before, write=True)
        assert report["git"]["files_changed"] == []

    def test_detects_committed_work(self, repo):
        before = verify.snapshot(str(repo))
        (repo / "committed.py").write_text("y = 2\n")
        _git(["add", "-A"], repo)
        _git(["commit", "-qm", "codex work"], repo)
        report = verify.verify(str(repo), before, write=True)
        assert report["git"]["committed"] is True
        assert "committed.py" in report["git"]["files_changed"]

    def test_non_repo_is_unchecked_not_verified(self, tmp_path):
        # Nothing could be inspected, so the honest answer is neither "clean"
        # nor "something failed" — it is "unknown".
        before = verify.snapshot(str(tmp_path))
        report = verify.verify(str(tmp_path), before, write=False)
        assert report["git"]["is_repo"] is False
        assert report["checks"][0]["status"] == "skip"
        assert report["verified"] is None

    def test_non_repo_write_is_unchecked_and_says_so(self, tmp_path):
        # --skip-git-repo-check lets a write task run against unversioned
        # files. verified:true would claim a check that never ran; verified:
        # false would cry failure at a supported flow every single time.
        before = verify.snapshot(str(tmp_path))
        report = verify.verify(str(tmp_path), before, write=True)
        assert report["verified"] is None
        assert report["checks"][0]["status"] == "skip"
        assert "cannot undo" in report["checks"][0]["detail"]

    def test_a_real_failure_is_still_false_not_unchecked(self, tmp_path):
        # None must not swallow a genuine failure.
        import subprocess as sp
        sp.run(["git", "init", "-q"], cwd=tmp_path, check=True)
        sp.run(["git", "config", "user.email", "t@t.co"], cwd=tmp_path, check=True)
        sp.run(["git", "config", "user.name", "t"], cwd=tmp_path, check=True)
        (tmp_path / "a.py").write_text("x\n")
        sp.run(["git", "add", "-A"], cwd=tmp_path, check=True)
        sp.run(["git", "commit", "-qm", "i"], cwd=tmp_path, check=True)
        before = verify.snapshot(str(tmp_path))
        (tmp_path / "a.py").write_text("CHANGED\n")
        report = verify.verify(str(tmp_path), before, write=False)
        assert report["verified"] is False


class TestVerifyCommand:
    def test_passing_command(self, repo):
        before = verify.snapshot(str(repo))
        report = verify.verify(
            str(repo), before, write=False, verify_command="exit 0"
        )
        check = next(c for c in report["checks"] if c["name"] == "verify_command")
        assert check["status"] == "pass"
        assert report["verified"] is True

    def test_failing_command_fails_the_job(self, repo):
        before = verify.snapshot(str(repo))
        report = verify.verify(
            str(repo), before, write=False, verify_command="echo boom >&2; exit 1"
        )
        check = next(c for c in report["checks"] if c["name"] == "verify_command")
        assert check["status"] == "fail"
        assert "boom" in check["output_tail"]
        assert report["verified"] is False

    def test_command_runs_in_project_dir(self, repo):
        result = verify.run_verify_command("pwd", str(repo))
        assert result["passed"] is True
        assert str(repo) in result["output_tail"]

    def test_timeout_is_reported_not_raised(self, repo):
        result = verify.run_verify_command("sleep 5", str(repo), timeout=1)
        assert result["passed"] is False
        assert "timed out" in result["output_tail"]

    def test_server_venv_not_leaked_to_command(self, repo):
        # The server runs from its own venv; a verify_command must see the
        # project's environment, not ours.
        result = verify.run_verify_command("echo $VIRTUAL_ENV", str(repo))
        assert result["output_tail"].strip() == ""


class TestUntrackedEmbeddedRepo:
    def test_writes_inside_an_untracked_nested_repo_are_detected(self, tmp_path):
        # --untracked-files=all cannot descend into an embedded repository:
        # porcelain collapses it to "?? vendor/" however much changes inside.
        # A directory entry reaching _hash_files therefore has to be walked, or
        # it reads <absent> both sides and the blind spot survives in miniature.
        import subprocess as sp
        repo = tmp_path / "repo"
        (repo / "vendor").mkdir(parents=True)
        sp.run(["git", "init", "-q"], cwd=repo, check=True)
        sp.run(["git", "config", "user.email", "t@t.co"], cwd=repo, check=True)
        sp.run(["git", "config", "user.name", "t"], cwd=repo, check=True)
        (repo / "tracked.py").write_text("x\n")
        sp.run(["git", "add", "-A"], cwd=repo, check=True)
        sp.run(["git", "commit", "-qm", "init"], cwd=repo, check=True)

        # An untracked *embedded* repo — git will not look inside it.
        sp.run(["git", "init", "-q"], cwd=repo / "vendor", check=True)
        (repo / "vendor" / "lib.py").write_text("original\n")

        before = verify.snapshot(str(repo))
        assert before["entries"] == {"vendor/": "??"}, before["entries"]

        (repo / "vendor" / "lib.py").write_text("REWRITTEN\n")
        report = verify.verify(str(repo), before, write=False)

        assert report["git"]["files_changed"] == ["vendor/"]
        assert report["checks"][0]["status"] == "fail"
        assert report["verified"] is False

    def test_an_untouched_nested_repo_is_not_reported_as_changed(self, tmp_path):
        import subprocess as sp
        repo = tmp_path / "repo"
        (repo / "vendor").mkdir(parents=True)
        sp.run(["git", "init", "-q"], cwd=repo, check=True)
        sp.run(["git", "init", "-q"], cwd=repo / "vendor", check=True)
        (repo / "vendor" / "lib.py").write_text("original\n")

        before = verify.snapshot(str(repo))
        report = verify.verify(str(repo), before, write=False)
        assert report["git"]["files_changed"] == []
        assert report["verified"] is True


class TestNumstatTabs:
    def test_path_containing_a_tab_is_not_split(self):
        # _parse_porcelain handles this correctly; _numstat used a bare split()
        # and produced a phantom entry named "ta".
        stats = verify._numstat_fields("1\t0\tta\tb.py\0")
        assert stats == {"ta\tb.py": "1,0"}


class TestCyberAccessProgramCheck:
    """A Daybreak job is verified from codex's rollout, not from the request.

    The protocol field is experimental; a CLI that dropped it could run the
    turn without Daybreak and still succeed.
    """

    @staticmethod
    def _rollout(tmp_path, *programs):
        path = tmp_path / "rollout.jsonl"
        lines = [json.dumps({"type": "session_meta", "payload": {}})]
        lines += [json.dumps({"type": "turn_context",
                              "payload": {"cyber_access_program": p}})
                  for p in programs]
        path.write_text("\n".join(lines) + "\n")
        return str(path)

    def _check(self, repo, rollout_path):
        before = verify.snapshot(str(repo))
        report = verify.verify(str(repo), before, write=False,
                               cyber_access_program="daybreak_blue",
                               rollout_path=rollout_path)
        check = next(c for c in report["checks"] if c["name"] == "cyber_access_program")
        return report, check

    def test_passes_when_the_rollout_records_it(self, repo, tmp_path):
        report, check = self._check(repo, self._rollout(tmp_path, "daybreak_blue"))
        assert check["status"] == "pass"
        assert report["verified"] is True

    def test_fails_when_the_turn_ran_without_it(self, repo, tmp_path):
        report, check = self._check(repo, self._rollout(tmp_path, None))
        assert check["status"] == "fail"
        assert report["verified"] is False

    def test_the_latest_turn_decides(self, repo, tmp_path):
        # A follow-up appends to its thread's rollout; only its own turn counts.
        _, check = self._check(repo, self._rollout(tmp_path, "daybreak_blue", None))
        assert check["status"] == "fail"

    def test_unreadable_rollout_is_unchecked_not_failed(self, repo, tmp_path):
        report, check = self._check(repo, str(tmp_path / "missing.jsonl"))
        assert check["status"] == "skip"
        assert report["verified"] is None

    def _checks_without_a_program(self, repo, rollout_path):
        before = verify.snapshot(str(repo))
        report = verify.verify(str(repo), before, write=False,
                               rollout_path=rollout_path)
        return report, [c for c in report["checks"]
                        if c["name"] == "cyber_access_program"]

    def test_an_unrequested_program_is_a_warning(self, repo, tmp_path):
        # A managed codex config outranks the runner's daybreak=false. The work
        # is sound, so the job is not failed, but it must not go unnoticed.
        report, checks = self._checks_without_a_program(
            repo, self._rollout(tmp_path, "daybreak_blue"))
        assert [c["status"] for c in checks] == ["warn"]
        assert "daybreak_blue" in report["warnings"][0]
        assert report["verified"] is True

    @pytest.mark.parametrize("program", ["standard", None])
    def test_nothing_to_report_without_an_unrequested_program(
        self, repo, tmp_path, program
    ):
        report, checks = self._checks_without_a_program(
            repo, self._rollout(tmp_path, program))
        assert checks == []
        assert report["verified"] is True

    @pytest.mark.parametrize("missing", [None, "missing.jsonl"])
    def test_a_missing_rollout_leaves_a_plain_job_verified(
        self, repo, tmp_path, missing
    ):
        path = str(tmp_path / missing) if missing else None
        report, checks = self._checks_without_a_program(repo, path)
        assert checks == []
        assert report["verified"] is True

    @pytest.mark.parametrize("requested, status", [(None, None), ("daybreak_blue", "skip")])
    def test_an_earlier_jobs_turn_is_not_this_jobs(
        self, repo, tmp_path, requested, status
    ):
        # A follow-up can time out before its own turn is logged, leaving an
        # earlier job's turn as the last one in the thread's rollout.
        path = tmp_path / "rollout.jsonl"
        path.write_text(json.dumps({
            "timestamp": "2026-12-27T21:52:01.655Z", "type": "turn_context",
            "payload": {"cyber_access_program": "daybreak_blue"}}) + "\n")
        logged_at = datetime(2026, 12, 27, 21, 52, 1, tzinfo=timezone.utc).timestamp()

        def statuses(since):
            report = verify.verify(
                str(repo), verify.snapshot(str(repo)), write=False,
                cyber_access_program=requested, rollout_path=str(path), since=since)
            return [c["status"] for c in report["checks"]
                    if c["name"] == "cyber_access_program"]

        assert statuses(logged_at + 60) == ([status] if status else [])
        assert statuses(logged_at) == (["pass"] if requested else ["warn"])

    def test_the_rollout_is_read_before_the_git_checks(
        self, repo, tmp_path, monkeypatch
    ):
        # Once codex exits, another follow-up can resume the thread and log its
        # own turn while git is still being inspected.
        path = self._rollout(tmp_path, "standard")
        before = verify.snapshot(str(repo))
        real_git = verify._git

        def slow_git(args, cwd):
            self._rollout(tmp_path, "standard", "daybreak_blue")
            return real_git(args, cwd)

        monkeypatch.setattr(verify, "_git", slow_git)
        report = verify.verify(str(repo), before, write=False, rollout_path=path)
        assert report["warnings"] == []

    @pytest.mark.parametrize("line", [
        '["turn_context"]',
        '{"type": "turn_context", "payload": "daybreak_blue"}',
        '{"type": "turn_context"}',
    ])
    def test_an_unexpected_record_does_not_break_verification(
        self, repo, tmp_path, line
    ):
        path = tmp_path / "rollout.jsonl"
        path.write_text(line + "\n")
        report, checks = self._checks_without_a_program(repo, str(path))
        assert checks == []
        assert report["verified"] is True
        _, check = self._check(repo, str(path))
        assert check["status"] == "skip"

    def test_undecodable_bytes_do_not_break_verification(self, repo, tmp_path):
        # Every job's rollout is read now, so one bad byte must not cost a
        # plain job its whole verification.
        path = tmp_path / "rollout.jsonl"
        path.write_bytes(b'{"type": "event_msg", "payload": "\xff"}\n')
        report, checks = self._checks_without_a_program(repo, str(path))
        assert checks == []
        assert report["verified"] is True

