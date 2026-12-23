"""Unit tests for shared Claude and Codex PostToolUse Bash merge-readiness hooks."""

import io
import json
import subprocess
import sys
import tempfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import msgspec

from pinboard import hook_reminders
from pinboard.application import work_brief_models
from pinboard.mcp import server as mcp_server
from tests.checkpoint_support import CheckpointFixture, CheckpointPackageSupport


def _post_tool_use_payload(cwd: Path, command: str) -> bytes:
    return json.dumps(
        {
            "session_id": "session-1",
            "cwd": str(cwd),
            "hook_event_name": "PostToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": command, "description": "extra additive host field"},
            "tool_response": {"stdout": "ok"},
        }
    ).encode("utf-8")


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
        code, stdout, stderr = _run_post_tool_use(_post_tool_use_payload(fixture.project, command))
        self.assertEqual((0, ""), (code, stderr))
        decoded = msgspec.json.decode(stdout.encode(), type=hook_reminders.PostToolUseHookOutput)
        return decoded.hook_specific_output.additional_context

    def _assert_stays_draft_only(self, context: str, head: str) -> None:
        self.assertIn(f"`PR <n> stays draft at {head}; this head is not reviewed.`", context)
        self.assertIn("If the PR head is this commit", context)
        self.assertIn("already marked ready to draft", context)
        self.assertNotIn("independent review covers this head", context)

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
            f"git -C {fixture.project} push origin feature/work-a",
            f"git -C{fixture.project} push origin feature/work-a",
        ):
            with self.subTest(command=command):
                cwd = fixture.project.parent if "-C" in command else fixture.project
                code, stdout, stderr = _run_post_tool_use(_post_tool_use_payload(cwd, command))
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
        code, stdout, stderr = _run_post_tool_use(_post_tool_use_payload(fixture.project, "git status"))
        self.assertEqual((0, "", ""), (code, stdout, stderr))
        self.assertEqual(db_before, (fixture.work / "state.sqlite3").read_bytes())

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
        snapshot = fixture.store.validated_snapshot()
        attempt = next(value for value in snapshot.lifecycle.attempts if value.attempt_id == "work-a-1")
        brief = next(
            value for value in snapshot.artifact_references if value.artifact_ref_id == attempt.brief_artifact_ref_id
        )
        (fixture.work / brief.selector).write_text("damaged\n", encoding="utf-8")

        code, stdout, stderr = _run_post_tool_use(_post_tool_use_payload(fixture.project, "gh pr ready 42"))
        self.assertEqual((0, "", ""), (code, stdout, stderr))

    def test_ready_reviewed_continuing_checkpoint_on_current_base_keeps_draft_and_advances(self) -> None:
        fixture, head = self._ready_commit_fixture()
        _update_origin_main(fixture.project, fixture.brief.base_revision)
        db_before = (fixture.work / "state.sqlite3").read_bytes()

        for command in ("gh pr ready 42", "git push origin feature/work-a"):
            with self.subTest(command=command):
                code, stdout, stderr = _run_post_tool_use(_post_tool_use_payload(fixture.project, command))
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

        code, stdout, stderr = _run_post_tool_use(_post_tool_use_payload(fixture.project, "gh pr ready 42"))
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

        code, stdout, stderr = _run_post_tool_use(_post_tool_use_payload(fixture.project, "git push origin"))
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

        code, stdout, stderr = _run_post_tool_use(_post_tool_use_payload(fixture.project, "git push origin"))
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
