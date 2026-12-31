"""Unit tests for shared Claude and Codex PostToolUse Bash merge-readiness hooks."""

import io
import json
import shlex
import shutil
import subprocess
import sys
import tempfile
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import msgspec
from msgspec.structs import replace as replace_struct

from pinboard import hook_reminders
from pinboard.application import work_brief_models
from pinboard.domain.identifiers import WorkItemId
from pinboard.mcp import server as mcp_server
from tests.artifact_support import replace_artifact_payload
from tests.checkpoint_support import CheckpointFixture, CheckpointPackageSupport
from tests.sqlite_support import (
    inspect_state,
)
from tests.support import JsonObject

ROOT = Path(__file__).resolve().parent.parent


def _post_tool_use_payload(
    cwd: Path, command: str, *, error: str | None = None, session_id: str | None = None, agent_id: str | None = None
) -> bytes:
    event: JsonObject = {
        "cwd": str(cwd),
        "hook_event_name": "PostToolUse" if error is None else "PostToolUseFailure",
        "tool_name": "Bash",
        "tool_input": {"command": command, "description": "extra additive host field"},
    }
    if session_id is not None:
        event["session_id"] = session_id
    if agent_id is not None:
        event["agent_id"] = agent_id
    if error is None:
        event["tool_response"] = {"stdout": "ok"}
    else:
        event.update({"error": error, "is_interrupt": False})
    return json.dumps(event).encode("utf-8")


def _run_post_tool_use(payload: bytes, argv: list[str] | None = None) -> tuple[int, str, str]:
    stdin = io.TextIOWrapper(io.BytesIO(payload), encoding="utf-8")
    stdout = io.StringIO()
    stderr = io.StringIO()
    with (
        patch.object(sys, "argv", argv or ["pinboard-claude-post-tool-use"]),
        patch.object(sys, "stdin", stdin),
        redirect_stdout(stdout),
        redirect_stderr(stderr),
    ):
        code = hook_reminders.post_tool_use_main()
    return code, stdout.getvalue(), stderr.getvalue()


def _run_registered_hook(host: str, event: str, cwd: Path, payload: bytes) -> subprocess.CompletedProcess[bytes]:
    config = json.loads((ROOT / "hooks" / f"{host}-hooks.json").read_bytes())
    (matcher,) = config["hooks"][event]
    assert matcher["matcher"] == "Bash"
    (entry,) = matcher["hooks"]
    root_variable = "CLAUDE_PLUGIN_ROOT" if host == "claude" else "PLUGIN_ROOT"
    invocation = [word.replace(f"${{{root_variable}}}", str(ROOT)) for word in shlex.split(entry["command"])]
    return subprocess.run(invocation, cwd=cwd, input=payload, capture_output=True, check=False)


def _commit_change(project: Path, filename: str, content: str, message: str) -> str:
    (project / filename).write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", filename], cwd=project, check=True, capture_output=True, text=True)
    subprocess.run(
        ["git", "-c", "user.name=Pinboard Tests", "-c", "user.email=pinboard@example.invalid", "commit", "-m", message],
        cwd=project,
        check=True,
        capture_output=True,
        text=True,
    )
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=project, check=True, capture_output=True, text=True
    ).stdout.strip()


def _update_origin_main(project: Path, revision: str) -> None:
    subprocess.run(
        ["git", "update-ref", "refs/remotes/origin/main", revision],
        cwd=project,
        check=True,
        capture_output=True,
        text=True,
    )


def _link_default_board(fixture: CheckpointFixture) -> None:
    default_board = fixture.project / ".pinboard"
    if not default_board.exists() and fixture.work != default_board:
        default_board.symlink_to(fixture.work)


class PostToolUseHookTest(CheckpointPackageSupport):
    def _context(self, fixture: CheckpointFixture, command: str) -> str:
        code, stdout, stderr = _run_post_tool_use(
            _post_tool_use_payload(fixture.project, command, session_id=fixture.brief.owner_task_id)
        )
        self.assertEqual((0, ""), (code, stderr))
        decoded = msgspec.json.decode(stdout.encode(), type=hook_reminders.PostToolUseHookOutput)
        return decoded.hook_specific_output.additional_context

    def _assert_stays_draft_only(self, context: str, head: str) -> None:
        self.assertIn(f"`PR <n> stays draft at {head}; this head is not reviewed.`", context)
        self.assertIn("If the PR head is this commit", context)
        self.assertIn("already marked ready to draft", context)
        self.assertNotIn("independent review covers this head", context)

    def _assert_sync_cue_output(self, code: int, stdout: str, stderr: str, operation: str | None) -> None:
        self.assertEqual((0, ""), (code, stderr))
        if operation is None:
            self.assertEqual("", stdout)
            return
        decoded = msgspec.json.decode(stdout.encode(), type=hook_reminders.PostToolUseHookOutput)
        context = decoded.hook_specific_output
        self.assertEqual("PostToolUse", context.hook_event_name)
        self.assertTrue(context.additional_context.endswith(f"Visible Git commands: {operation}."))

    def assert_registered_sync_cue(self, cwd: Path, command: str, operation: str | None, *, bash_status: int) -> None:
        bash = subprocess.run(["/bin/bash", "-c", command], cwd=cwd, check=False, capture_output=True)
        self.assertEqual(bash_status, bash.returncode, bash.stderr)
        for host in ("claude", "codex"):
            with self.subTest(host=host, cwd=cwd, command=command):
                result = _run_registered_hook(host, "PostToolUse", cwd, _post_tool_use_payload(cwd, command))
                self._assert_sync_cue_output(
                    result.returncode,
                    result.stdout.decode("utf-8"),
                    result.stderr.decode("utf-8"),
                    operation,
                )

    def assert_sync_cue(self, cwd: Path, command: str, operation: str | None, *, bash_status: int) -> None:
        bash = subprocess.run(["/bin/bash", "-c", command], cwd=cwd, check=False, capture_output=True)
        self.assertEqual(bash_status, bash.returncode, bash.stderr)
        payload = _post_tool_use_payload(cwd, command)
        for host in ("claude", "codex"):
            with self.subTest(host=host, cwd=cwd, command=command):
                code, stdout, stderr = _run_post_tool_use(payload, argv=[f"pinboard-{host}-post-tool-use"])
                self._assert_sync_cue_output(code, stdout, stderr, operation)

    def test_git_sync_commands_use_read_only_checkout_discovery_on_both_hosts(self) -> None:
        fixture = self.checkpoint_fixture(candidate_form="current-head")
        db_before = (fixture.work / "state.sqlite3").read_bytes()
        for host in ("claude", "codex"):
            for operation in ("merge", "rebase", "cherry-pick", "merge-tree"):
                with self.subTest(host=host, operation=operation):
                    code, stdout, stderr = _run_post_tool_use(
                        _post_tool_use_payload(fixture.project.parent, f"git -C '{fixture.project}' {operation} main"),
                        argv=[f"pinboard-{host}-post-tool-use"],
                    )
                    self.assertEqual((0, ""), (code, stderr))
                    context = msgspec.json.decode(stdout.encode(), type=hook_reminders.PostToolUseHookOutput)
                    self.assertIn(operation, context.hook_specific_output.additional_context)
                    self.assertIn("Product-Gap and No-Op Exclusion", context.hook_specific_output.additional_context)
        combined = self._context(
            fixture, "git --git-dir .git --work-tree . merge main && git merge-tree main HEAD && git push"
        )
        self.assertEqual(1, combined.count("Product-Gap and No-Op Exclusion"))
        self.assertIn("merge, merge-tree", combined)
        self._assert_stays_draft_only(combined, fixture.candidate_revision)
        self.assertEqual(db_before, (fixture.work / "state.sqlite3").read_bytes())

    def test_sync_cue_uses_selected_git_directory_and_ignores_non_invocations(self) -> None:
        fixture = self.checkpoint_fixture(candidate_form="current-head")
        foreign = Path(self.enterContext(tempfile.TemporaryDirectory()))
        subprocess.run(["git", "init"], cwd=foreign, check=True, capture_output=True)
        for command in (
            "git status",
            "git -C",
            "git -C 'unterminated merge main",
            "echo 'git merge main'",
            "printf '%s' ';' git merge main",
            "git commit -m 'git merge main'",
            f"git -C '{foreign}' merge main",
            f"git --git-dir='{foreign / '.git'}' --work-tree=. rebase main",
        ):
            with self.subTest(command=command):
                reply = _run_post_tool_use(_post_tool_use_payload(fixture.project, command))
                self.assertEqual((0, "", ""), reply)

    def test_registered_hooks_cue_on_supported_visible_git_commands(self) -> None:
        fixture = self.checkpoint_fixture(candidate_form="current-head")
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        foreign = scratch / "foreign checkout"
        linked = scratch / "linked checkout"
        subprocess.run(["git", "clone", "--quiet", str(fixture.project), str(foreign)], check=True, capture_output=True)
        subprocess.run(
            ["git", "worktree", "add", "--quiet", "--detach", str(linked), "HEAD"],
            cwd=fixture.project,
            check=True,
            capture_output=True,
        )
        foreign_tree = shlex.quote(str(foreign))
        foreign_gitdir = shlex.quote(str(foreign / ".git"))
        linked_tree = shlex.quote(str(linked))
        self.assert_registered_sync_cue(fixture.project, "git merge-tree HEAD HEAD", "merge-tree", bash_status=0)
        self.assert_registered_sync_cue(
            fixture.project, "printf '%s\\n' '(git merge-tree HEAD HEAD)'", None, bash_status=0
        )
        for command, should_cue in (
            ("(git merge-tree HEAD HEAD)", True),
            ("{ git merge-tree HEAD HEAD; }", True),
            ("command git merge-tree HEAD HEAD", True),
            ("command -p -- git merge-tree HEAD HEAD", True),
            ("env GIT_OPTIONAL_LOCKS=0 git merge-tree HEAD HEAD", True),
            ("printf '%s\\n' \"$(git merge-tree HEAD HEAD)\"", True),
            ("printf '%s\\n' $(git merge-tree HEAD HEAD)", True),
            ("true || git merge-tree HEAD HEAD", True),
            ('operation=merge-tree; git "$operation" HEAD HEAD', False),
            ("git -C . merge-tree HEAD HEAD", True),
            ("git -C. merge-tree HEAD HEAD || true", False),
            (f"GIT_DIR={foreign_gitdir} git merge-tree HEAD HEAD", False),
            (f"GIT_WORK_TREE={foreign_tree} git merge-tree HEAD HEAD", False),
            (f"env GIT_WORK_TREE={foreign_tree} git merge-tree HEAD HEAD", False),
            (f"GIT_DIR={foreign_gitdir} GIT_WORK_TREE={foreign_tree} git merge-tree HEAD HEAD", False),
            ("env GIT_DIR=.git GIT_WORK_TREE=. git merge-tree HEAD HEAD", True),
            (f"env GIT_WORK_TREE={linked_tree} git -C {linked_tree} merge-tree HEAD HEAD", True),
            (f"GIT_DIR={foreign_gitdir} git --git-dir=.git merge-tree HEAD HEAD", True),
            (f"GIT_WORK_TREE={foreign_tree} git --work-tree . merge-tree HEAD HEAD", True),
            (f"git --work-tree {foreign_tree} merge-tree HEAD HEAD", False),
            (f"git --work-tree={foreign_tree} merge-tree HEAD HEAD", False),
            ("git --work-tree=. merge-tree HEAD HEAD", True),
            (f"git -C {linked_tree} --work-tree {linked_tree} merge-tree HEAD HEAD", True),
            (f"GIT_WORK_TREE=. git --work-tree={foreign_tree} merge-tree HEAD HEAD", False),
            ("command -v git merge-tree HEAD HEAD || true", False),
            ("printf '%s\\n' '(git merge-tree HEAD HEAD)'", False),
            ("printf '%s\\n' '$(git merge-tree HEAD HEAD)'", False),
            ("printf '%s\\n' \"\\$(git merge-tree HEAD HEAD)\"", False),
            ("cat <<'EOF'\ngit merge-tree HEAD HEAD\nEOF", False),
            ("cat <<'EOF'\n$(git merge-tree HEAD HEAD)\nEOF", False),
            ("cat <<-'EOF'\n\tgit merge-tree HEAD HEAD\n\tEOF", False),
            ("cat <<'FIRST' <<'SECOND'\ngit merge-tree HEAD HEAD\nFIRST\n(git merge-tree HEAD HEAD)\nSECOND", False),
            ("cat <<'EOF'\ngit merge-tree HEAD HEAD\nEOF\ncommand git merge-tree HEAD HEAD", True),
        ):
            self.assert_sync_cue(fixture.project, command, "merge-tree" if should_cue else None, bash_status=0)

        # A redirect-only stage ends the pipeline here. A bare pipe continues into the group.
        owned_tree = shlex.quote(str(fixture.project))
        for cwd, destination, pipeline, operation in (
            (fixture.project, foreign_tree, "printf '' | >/dev/null", None),
            (foreign, owned_tree, "printf '' | >/dev/null", "merge-tree"),
            (fixture.project, foreign_tree, "printf '' |", "merge-tree"),
            (foreign, owned_tree, "printf '' |", None),
        ):
            command = f"{pipeline}\n{{ cd {destination}; }}\ngit merge-tree --trivial-merge HEAD HEAD HEAD"
            self.assert_sync_cue(cwd, command, operation, bash_status=0)

        owned_gitdir = shlex.quote(str(fixture.project / ".git"))
        for cwd, command, operation in (
            (foreign, f"GIT_DIR={owned_gitdir} git merge --ff-only HEAD", None),
            (fixture.project, f"git -C {foreign_tree} --git-dir={owned_gitdir} merge --ff-only HEAD", None),
            (fixture.project, f"GIT_DIR={owned_gitdir} git merge --ff-only HEAD", "merge"),
            (fixture.project, f"git --git-dir={owned_gitdir} merge --ff-only HEAD", "merge"),
        ):
            self.assert_sync_cue(cwd, command, operation, bash_status=0)

    def test_registered_hooks_preserve_trailing_spaces_in_selected_checkout_paths(self) -> None:
        fixture = self.checkpoint_fixture(candidate_form="current-head")
        foreign = fixture.project.with_name(f"{fixture.project.name} ")
        self.addCleanup(shutil.rmtree, foreign, ignore_errors=True)
        subprocess.run(["git", "clone", "--quiet", str(fixture.project), str(foreign)], check=True, capture_output=True)
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        linked = scratch / "linked checkout "
        subprocess.run(
            ["git", "worktree", "add", "--quiet", "--detach", str(linked), "HEAD"],
            cwd=fixture.project,
            check=True,
            capture_output=True,
        )
        self.assert_sync_cue(
            fixture.project,
            f"GIT_WORK_TREE={shlex.quote(str(foreign))} git merge-tree HEAD HEAD",
            None,
            bash_status=0,
        )
        self.assert_sync_cue(
            fixture.project, f"git -C {shlex.quote(str(linked))} merge-tree HEAD HEAD", "merge-tree", bash_status=0
        )

    def test_registered_hooks_preserve_line_endings_in_linked_checkout_markers(self) -> None:
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for label, line_ending in (("CR", "\r"), ("CRLF", "\r\n")):
            with self.subTest(line_ending=label):
                primary = scratch / f"primary{line_ending}checkout"
                linked = scratch / f"linked {label}"
                subprocess.run(["git", "init", "--quiet", "-b", "main", str(primary)], check=True, capture_output=True)
                _commit_change(primary, "tracked.txt", "initial\n", "Initial commit")
                code, _stdout, stderr = self.run_cli("--project-root", str(primary), "init")
                self.assertEqual((0, ""), (code, stderr))
                subprocess.run(
                    ["git", "worktree", "add", "--quiet", "--detach", str(linked), "HEAD"],
                    cwd=primary,
                    check=True,
                    capture_output=True,
                )
                self.assert_sync_cue(
                    scratch, f"git -C {shlex.quote(str(linked))} merge-tree HEAD HEAD", "merge-tree", bash_status=0
                )

    def test_assignment_syntax_at_both_git_sync_hook_launchers(self) -> None:
        fixture = self.checkpoint_fixture(candidate_form="current-head")
        for prefix, operation, status in (
            ("'GIT_DIR=.git'", None, 127),
            ("GIT_DIR'=.git'", None, 127),
            ("GIT_DIR='.git'", "merge-tree", 0),
            ("env 'GIT_DIR=.git'", "merge-tree", 0),
        ):
            self.assert_sync_cue(fixture.project, f"{prefix} git merge-tree HEAD HEAD", operation, bash_status=status)

    def test_conflict_stopped_rebase_cues_while_head_is_detached(self) -> None:
        fixture = self.checkpoint_fixture(candidate_form="current-head")
        subprocess.run(
            ["git", "checkout", "-b", "overlapping-target", fixture.brief.base_revision],
            cwd=fixture.project,
            check=True,
            capture_output=True,
        )
        _commit_change(fixture.project, "tracked.txt", "target conflict\n", "Target changed the same line")
        subprocess.run(["git", "checkout", fixture.brief.branch], cwd=fixture.project, check=True, capture_output=True)
        conflict = subprocess.run(
            [
                "git",
                "-c",
                "user.name=Pinboard Tests",
                "-c",
                "user.email=pinboard@example.invalid",
                "rebase",
                "overlapping-target",
            ],
            cwd=fixture.project,
            check=False,
            capture_output=True,
        )
        self.assertNotEqual(0, conflict.returncode)
        self.assertIn(b"CONFLICT", conflict.stdout)
        detached = subprocess.run(
            ["git", "symbolic-ref", "--quiet", "HEAD"], cwd=fixture.project, check=False, capture_output=True
        )
        self.assertEqual(1, detached.returncode)
        command = "git rebase overlapping-target"
        result = _run_registered_hook(
            "claude",
            "PostToolUseFailure",
            fixture.project,
            _post_tool_use_payload(fixture.project, command, error=(conflict.stdout + conflict.stderr).decode()),
        )
        self.assertEqual((0, b""), (result.returncode, result.stderr))
        context = msgspec.json.decode(result.stdout, type=hook_reminders.PostToolUseHookOutput).hook_specific_output
        self.assertEqual("PostToolUseFailure", context.hook_event_name)
        self.assertIn("Product-Gap and No-Op Exclusion", context.additional_context)
        self.assertIn("Visible Git commands: rebase.", context.additional_context)
        sibling = _run_registered_hook(
            "claude",
            "PostToolUseFailure",
            fixture.project,
            _post_tool_use_payload(fixture.project, "gh pr ready 42", error="could not mark the pull request ready"),
        )
        self.assertEqual((0, b"", b""), (sibling.returncode, sibling.stdout, sibling.stderr))

    def _ready_commit_fixture(
        self, final_disposition: work_brief_models.CheckpointDisposition | None = None
    ) -> tuple[CheckpointFixture, str]:
        """Record ready review of a clean HEAD; the default brief declares a continuing checkpoint."""
        fixture = self.checkpoint_fixture()
        _link_default_board(fixture)
        # Return for correction so we can commit a clean HEAD, submit it, and record ready review.
        self.transition_result(
            fixture,
            self.project_action(fixture, "return-for-correction:work-a-1"),
            {"reason": "Commit candidate for push test."},
        )
        if final_disposition is not None:
            fixture = self.replace_brief_disposition(fixture, final_disposition)
        head = _commit_change(fixture.project, "tracked.txt", "committed-ready\n", "Commit reviewed candidate")
        lease = self.native_attempt_acquire(fixture, "worker-commit")
        submission = self.native_actions(fixture, "submit-review", "work-a-1", role="worker", lease=lease)
        submitted = self.transition_result(fixture, submission, {"candidate": head})
        self.assertEqual("committed", submitted["status"], submitted)
        self.record_commissioned_review(fixture, head, "independent-reviewer")
        return fixture, head

    def test_unrelated_commands_malformed_input_and_non_pinboard_directories_exit_zero_silently(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            non_repo = Path(directory)
            for payload, argv in (
                (_post_tool_use_payload(non_repo, "gh pr create --draft"), None),
                (_post_tool_use_payload(non_repo, "git push origin main"), None),
                (_post_tool_use_payload(non_repo, "git status"), None),
                (b"not-json", None),
                (b'{"hook_event_name":"PostToolUse","tool_name":"Read","cwd":"/tmp","tool_input":{}}', None),
                (_post_tool_use_payload(non_repo, "gh pr create"), ["pinboard-claude-post-tool-use", "--extra"]),
            ):
                with self.subTest(payload=payload[:40], argv=argv):
                    code, stdout, stderr = _run_post_tool_use(payload, argv=argv)
                    self.assertEqual(0, code)
                    self.assertEqual("", stdout)
                    self.assertEqual("", stderr)

    def test_unreviewed_head_emits_additional_context_without_mutating_board(self) -> None:
        fixture = self.checkpoint_fixture()
        _link_default_board(fixture)
        db_before = (fixture.work / "state.sqlite3").read_bytes()

        for command in (
            "gh pr create --draft --title test",
            "git push -u origin feature/work-a",
        ):
            with self.subTest(command=command):
                cwd = fixture.project
                code, stdout, stderr = _run_post_tool_use(
                    _post_tool_use_payload(cwd, command, session_id=fixture.brief.owner_task_id)
                )
                self.assertEqual(0, code)
                self.assertEqual("", stderr)
                decoded = msgspec.json.decode(stdout.encode("utf-8"), type=hook_reminders.PostToolUseHookOutput)
                self.assertEqual("PostToolUse", decoded.hook_specific_output.hook_event_name)
                self.assertIn("no current ready candidate review", decoded.hook_specific_output.additional_context)
                self.assertIn("draft", decoded.hook_specific_output.additional_context.lower())
                self._assert_stays_draft_only(
                    decoded.hook_specific_output.additional_context, fixture.brief.base_revision
                )

        # Unrelated Bash commands in the same Pinboard checkout stay silent.
        code, stdout, stderr = _run_post_tool_use(
            _post_tool_use_payload(fixture.project, "git status", session_id=fixture.brief.owner_task_id)
        )
        self.assertEqual((0, "", ""), (code, stdout, stderr))
        self.assertEqual(db_before, (fixture.work / "state.sqlite3").read_bytes())

    def test_pr_and_push_use_the_literal_command_checkout(self) -> None:
        fixture = self.checkpoint_fixture(candidate_form="current-head")
        _link_default_board(fixture)
        foreign = Path(self.enterContext(tempfile.TemporaryDirectory()))
        subprocess.run(["git", "init"], cwd=foreign, check=True, capture_output=True)
        owned = shlex.quote(str(fixture.project))
        elsewhere = shlex.quote(str(foreign))
        for cwd, command, should_cue in (
            (foreign, f"cd {owned} && gh pr create --draft", True),
            (fixture.project, f"git status; git -C {elsewhere} push", False),
        ):
            for host in ("claude", "codex"):
                with self.subTest(transport="registered", host=host, command=command):
                    result = _run_registered_hook(
                        host,
                        "PostToolUse",
                        cwd,
                        _post_tool_use_payload(cwd, command, session_id=fixture.brief.owner_task_id),
                    )
                    self.assertEqual((0, b""), (result.returncode, result.stderr))
                    if should_cue:
                        decoded = msgspec.json.decode(result.stdout, type=hook_reminders.PostToolUseHookOutput)
                        self._assert_stays_draft_only(
                            decoded.hook_specific_output.additional_context, fixture.candidate_revision
                        )
                    else:
                        self.assertEqual(b"", result.stdout)
        for cwd, command, should_cue in (
            (foreign, f"cd {owned} && gh pr create --draft", True),
            (foreign, f"env git -C {elsewhere} -C {owned} push", True),
            (foreign, f'printf "%s" "$(git -C {owned} push)"', True),
            (foreign, f"env GIT_DIR={owned}/.git GIT_WORK_TREE={owned} git push", True),
            (fixture.project, f"git -C {elsewhere} status; git push", True),
            (fixture.project, f"(cd {elsewhere}); gh pr view", True),
            (fixture.project, f"cd {elsewhere} | git push", True),
            (fixture.project, f"cd {elsewhere} | gh pr view", True),
            (fixture.project, f"printf '' |\ncd {elsewhere}\ngit push", True),
            (foreign, f"cd {owned} || gh pr view", True),
            (foreign, f"cd {owned} | git push", False),
            (foreign, f"cd {owned} | gh pr view", False),
            (foreign, f"{{ cd {owned}; }} | git push", False),
            (fixture.project, f"{{ cd {elsewhere}; }} | gh pr view", True),
            (foreign, f"printf '' | {{ cd {owned}; gh pr view; }}", True),
            (fixture.project, f"printf '' | {{ cd {elsewhere}; }}; git push", True),
            (foreign, f"{{ cd {owned}; }}; gh pr view", True),
            (fixture.project, f"git status; git -C {elsewhere} push", False),
            (fixture.project, f"git -C{owned} push", False),
            (fixture.project, f"git -C {elsewhere}/missing push", False),
            (fixture.project, f"GIT_DIR={elsewhere}/.git GIT_WORK_TREE={elsewhere} git push", False),
            (fixture.project, "printf '%s' 'gh pr create' 'git push'", False),
            (fixture.project, "cat <<'EOF'\ngh pr create\ngit push\nEOF", False),
        ):
            payload = _post_tool_use_payload(cwd, command, session_id=fixture.brief.owner_task_id)
            for host in ("claude", "codex"):
                with self.subTest(host=host, command=command):
                    code, stdout, stderr = _run_post_tool_use(payload, argv=[f"pinboard-{host}-post-tool-use"])
                    self.assertEqual((0, ""), (code, stderr))
                    if should_cue:
                        decoded = msgspec.json.decode(stdout.encode("utf-8"), type=hook_reminders.PostToolUseHookOutput)
                        self._assert_stays_draft_only(
                            decoded.hook_specific_output.additional_context, fixture.candidate_revision
                        )
                    else:
                        self.assertEqual("", stdout)

    def test_publication_reminders_isolate_callers_on_shared_branches(self) -> None:
        for branch, command in (("main", "gh pr create --draft"), ("trunk", "git push origin trunk")):
            fixture = self.checkpoint_fixture(
                configure_brief=lambda brief, branch=branch: replace_struct(brief, branch=branch)
            )
            if branch == "trunk":
                subprocess.run(
                    ["git", "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/trunk"],
                    cwd=fixture.project,
                    check=True,
                    capture_output=True,
                )
            for host in ("claude", "codex"):
                with self.subTest(host=host, branch=branch):
                    argv = [f"pinboard-{host}-post-tool-use"]
                    owner = fixture.brief.owner_task_id
                    payload = _post_tool_use_payload(fixture.project, command, session_id=owner)
                    code, stdout, stderr = _run_post_tool_use(payload, argv)
                    self.assertEqual((0, ""), (code, stderr))
                    self.assertIn("Pinboard merge-readiness reminder", stdout)
                    for session, agent in ((None, None), ("another-session", None), (owner, "reviewer-agent")):
                        payload = _post_tool_use_payload(fixture.project, command, session_id=session, agent_id=agent)
                        self.assertEqual((0, "", ""), _run_post_tool_use(payload, argv))

    def test_bound_and_unbound_publication_differ_and_sync_cues_are_independent(self) -> None:
        fixture = self.checkpoint_fixture(submitted=False)
        lease = self.native_attempt_acquire(fixture, "active-worker")
        acquired = datetime.fromisoformat(str(lease["acquired_at"]))
        command = "git rebase main && git push origin"
        with patch.object(hook_reminders, "datetime", wraps=datetime) as clock:
            clock.now.return_value = acquired
            for branch, expected in (
                (fixture.brief.branch, "Pinboard merge-readiness reminder"),
                ("follow-up", "Pinboard unbound branch reminder"),
            ):
                if branch == "follow-up":
                    subprocess.run(
                        ["git", "switch", "-c", branch], cwd=fixture.project, check=True, capture_output=True
                    )
                for host in ("claude", "codex"):
                    with self.subTest(host=host, branch=branch):
                        argv = [f"pinboard-{host}-post-tool-use"]
                        for session, agent, should_cue in (
                            (fixture.brief.owner_task_id, None, True),
                            ("parent-session", "active-worker", True),
                            (None, None, branch == fixture.brief.branch),
                            (fixture.brief.owner_task_id, "reviewer-agent", False),
                            ("another-session", None, False),
                        ):
                            payload = _post_tool_use_payload(
                                fixture.project, command, session_id=session, agent_id=agent
                            )
                            code, stdout, stderr = _run_post_tool_use(payload, argv)
                            self.assertEqual((0, ""), (code, stderr))
                            self.assertIn("Visible Git commands: rebase", stdout)
                            self.assertEqual(should_cue, expected in stdout, (session, agent, stdout))

    def test_unbound_publication_requires_readable_brief_without_suppressing_sync(self) -> None:
        fixture = self.checkpoint_fixture(submitted=False)
        facts = fixture.store.read_item_status(WorkItemId(fixture.brief.item_id))
        assert facts is not None
        (attempt,) = facts.attempts
        lease = self.native_attempt_acquire(fixture, "active-worker")
        subprocess.run(["git", "switch", "-c", "follow-up"], cwd=fixture.project, check=True, capture_output=True)
        payload = _post_tool_use_payload(
            fixture.project, "git rebase main && git push origin", agent_id="active-worker"
        )
        with patch.object(hook_reminders, "datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime.fromisoformat(str(lease["acquired_at"]))
            for readable in (True, False):
                if not readable:
                    replace_artifact_payload(fixture.work, attempt.brief_reference.selector, None)
                for host in ("codex", "claude"):
                    with self.subTest(host=host, readable=readable):
                        code, stdout, stderr = _run_post_tool_use(payload, [f"pinboard-{host}-post-tool-use"])
                        self.assertEqual((0, ""), (code, stderr))
                        self.assertIn("Visible Git commands: rebase", stdout)
                        self.assertEqual(readable, "Pinboard unbound branch reminder" in stdout, stdout)

    def test_ready_reviewed_final_checkpoint_on_current_origin_main_supplies_the_reviewed_closing_line(self) -> None:
        for disposition in (
            work_brief_models.TerminalCheckpointDisposition(),
            work_brief_models.FinalHumanStepsDisposition(
                (work_brief_models.FinalHumanStep("owner-check", "Run the owner check."),)
            ),
        ):
            fixture, head = self._ready_commit_fixture(disposition)
            _update_origin_main(fixture.project, fixture.brief.base_revision)
            for command in ("gh pr ready 42", "git push origin feature/work-a"):
                with self.subTest(disposition=type(disposition).__name__, command=command):
                    context = self._context(fixture, command)
                    self.assertIn(f"`PR <n> is <draft|ready> at {head}; independent review covers this head.`", context)
                    self.assertIn("If the PR head is this commit", context)
                    self.assertNotIn("this head is not reviewed", context)
                    self.assertNotIn("Accept the checkpoint", context)

    def test_unreadable_brief_of_a_ready_reviewed_attempt_exits_zero_silently(self) -> None:
        fixture, _head = self._ready_commit_fixture()
        _update_origin_main(fixture.project, fixture.brief.base_revision)
        snapshot = inspect_state(fixture.store)
        attempt = next(value for value in snapshot.lifecycle.attempts if value.attempt_id == "work-a-1")
        brief = next(
            value for value in snapshot.artifact_references if value.artifact_ref_id == attempt.brief_artifact_ref_id
        )
        replace_artifact_payload(fixture.work, brief.selector, (b"damaged\n"))

        code, stdout, stderr = _run_post_tool_use(
            _post_tool_use_payload(fixture.project, "gh pr ready 42", session_id=fixture.brief.owner_task_id)
        )
        self.assertEqual((0, "", ""), (code, stdout, stderr))

    def test_ready_reviewed_continuing_checkpoint_on_current_base_keeps_draft_and_advances(self) -> None:
        fixture, head = self._ready_commit_fixture()
        _update_origin_main(fixture.project, fixture.brief.base_revision)
        db_before = (fixture.work / "state.sqlite3").read_bytes()

        for command in ("gh pr ready 42", "git push origin feature/work-a"):
            with self.subTest(command=command):
                code, stdout, stderr = _run_post_tool_use(
                    _post_tool_use_payload(fixture.project, command, session_id=fixture.brief.owner_task_id)
                )
                self.assertEqual((0, ""), (code, stderr))
                decoded = msgspec.json.decode(stdout.encode(), type=hook_reminders.PostToolUseHookOutput)
                context = decoded.hook_specific_output.additional_context
                self.assertIn(head, context)
                self.assertIn(fixture.brief.checkpoint.checkpoint_id, context)
                self.assertIn("Keep any PR draft", context)
                self.assertIn("Accept the checkpoint and advance", context)
                self.assertIn(f"`PR <n> is draft at {head}; independent review covers this head.`", context)
                self.assertNotIn("this head is not reviewed", context)
        self.assertEqual(db_before, (fixture.work / "state.sqlite3").read_bytes())

    def test_ready_reviewed_head_on_unknown_base_requires_confirming_the_target(self) -> None:
        for disposition, draft_state in (
            (None, "draft"),
            (work_brief_models.TerminalCheckpointDisposition(), "<draft|ready>"),
        ):
            with self.subTest(draft_state=draft_state):
                fixture, head = self._ready_commit_fixture(disposition)
                _update_origin_main(fixture.project, fixture.brief.base_revision)
                # Name a default branch with no local or remote-tracking ref, so the target cannot be observed.
                subprocess.run(
                    ["git", "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/unfetched"],
                    cwd=fixture.project,
                    check=True,
                    capture_output=True,
                )

                context = self._context(fixture, "git push origin")
                confirm = context.index("Confirm that it has not")
                reviewed = context.index(f"`PR <n> is {draft_state} at {head}; independent review covers this head.`")
                otherwise = context.index(f"`PR <n> stays draft at {head}; this head is not reviewed.`")
                self.assertLess(confirm, reviewed)
                self.assertLess(reviewed, otherwise)
                self.assertIn(fixture.brief.base_revision, context)

    def test_ready_reviewed_head_warns_when_origin_main_moved_past_reviewed_base(self) -> None:
        fixture, head = self._ready_commit_fixture()
        # Advance origin/main to a new commit on main while leaving the branch at the reviewed head.
        subprocess.run(
            ["git", "checkout", "-b", "temp-main", fixture.brief.base_revision],
            cwd=fixture.project,
            check=True,
            capture_output=True,
            text=True,
        )
        moved_main = _commit_change(fixture.project, "other.txt", "main moved\n", "Advance origin/main")
        _update_origin_main(fixture.project, moved_main)
        subprocess.run(
            ["git", "checkout", fixture.brief.branch],
            cwd=fixture.project,
            check=True,
            capture_output=True,
            text=True,
        )

        code, stdout, stderr = _run_post_tool_use(
            _post_tool_use_payload(fixture.project, "gh pr ready 42", session_id=fixture.brief.owner_task_id)
        )
        self.assertEqual(0, code)
        self.assertEqual("", stderr)
        decoded = msgspec.json.decode(stdout.encode("utf-8"), type=hook_reminders.PostToolUseHookOutput)
        context = decoded.hook_specific_output.additional_context
        self.assertIn(head, context)
        self.assertIn(fixture.brief.base_revision, context)
        self.assertIn(moved_main, context)
        self.assertIn("origin/main", context)
        self.assertIn("not reviewed on the current target", context)
        self._assert_stays_draft_only(context, head)

    def test_ready_reviewed_head_warns_on_local_non_main_default_move(self) -> None:
        fixture, head = self._ready_commit_fixture()
        for args in (
            ("branch", "trunk", head),
            ("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/trunk"),
        ):
            subprocess.run(["git", *args], cwd=fixture.project, check=True, capture_output=True)

        code, stdout, stderr = _run_post_tool_use(
            _post_tool_use_payload(fixture.project, "git push origin", session_id=fixture.brief.owner_task_id)
        )
        self.assertEqual((0, ""), (code, stderr))
        decoded = msgspec.json.decode(stdout.encode(), type=hook_reminders.PostToolUseHookOutput)
        context = decoded.hook_specific_output.additional_context
        self.assertIn("refs/heads/trunk", context)
        self.assertIn(fixture.brief.base_revision, context)
        self.assertIn(head, context)
        self.assertIn("fresh independent review", context)
        self._assert_stays_draft_only(context, head)

    def test_ready_reviewed_branch_warns_when_head_moved_past_reviewed_candidate(self) -> None:
        fixture, reviewed_head = self._ready_commit_fixture()
        _update_origin_main(fixture.project, fixture.brief.base_revision)
        newer_head = _commit_change(fixture.project, "tracked.txt", "unreviewed follow-up\n", "Unreviewed commit")

        code, stdout, stderr = _run_post_tool_use(
            _post_tool_use_payload(fixture.project, "git push origin", session_id=fixture.brief.owner_task_id)
        )
        self.assertEqual(0, code)
        self.assertEqual("", stderr)
        decoded = msgspec.json.decode(stdout.encode("utf-8"), type=hook_reminders.PostToolUseHookOutput)
        context = decoded.hook_specific_output.additional_context
        self.assertIn(newer_head, context)
        self.assertIn(reviewed_head, context)
        self.assertIn("draft", context.lower())
        self._assert_stays_draft_only(context, newer_head)
        # Verify item_status still reflects the prior reviewed candidate (hook did not mutate state).
        status = fixture.call_advertised_tool(
            mcp_server.ITEM_STATUS_TOOL,
            {
                "request": {
                    "project_root": str(fixture.project),
                    "work_root": str(fixture.work),
                    "operation": "item",
                    "item_id": "work-a",
                }
            },
        )
        self.assertEqual("ready-reviewed", self.json_object(status["merge_readiness"])["kind"])
