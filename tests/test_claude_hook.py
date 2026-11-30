"""Unit tests for Claude and Codex PostToolUse Bash merge-readiness hooks."""

import io
import json
import subprocess
import sys
import tempfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import msgspec

from pinboard import claude_hook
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
        code = claude_hook.post_tool_use_main()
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
    def _ready_commit_fixture(self) -> tuple[CheckpointFixture, str]:
        fixture = self.checkpoint_fixture()
        _link_default_board(fixture)
        # Return for correction so we can commit a clean HEAD, submit it, and record ready review.
        self.transition_result(
            fixture,
            self.project_action(fixture, "return-for-correction:work-a-1"),
            {"reason": "Commit candidate for push test."},
        )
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
                decoded = msgspec.json.decode(stdout.encode("utf-8"), type=claude_hook.PostToolUseHookOutput)
                self.assertEqual("PostToolUse", decoded.hook_specific_output.hook_event_name)
                self.assertIn("no current ready candidate review", decoded.hook_specific_output.additional_context)
                self.assertIn("draft", decoded.hook_specific_output.additional_context.lower())

        # Unrelated Bash commands in the same Pinboard checkout stay silent.
        code, stdout, stderr = _run_post_tool_use(_post_tool_use_payload(fixture.project, "git status"))
        self.assertEqual((0, "", ""), (code, stdout, stderr))
        self.assertEqual(db_before, (fixture.work / "state.sqlite3").read_bytes())

    def test_ready_reviewed_head_on_current_origin_main_exits_zero_silently(self) -> None:
        fixture, _head = self._ready_commit_fixture()
        _update_origin_main(fixture.project, fixture.brief.base_revision)

        for command in ("gh pr ready 42", "git push origin feature/work-a"):
            with self.subTest(command=command):
                code, stdout, stderr = _run_post_tool_use(_post_tool_use_payload(fixture.project, command))
                self.assertEqual((0, "", ""), (code, stdout, stderr))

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
        decoded = msgspec.json.decode(stdout.encode("utf-8"), type=claude_hook.PostToolUseHookOutput)
        context = decoded.hook_specific_output.additional_context
        self.assertIn(head, context)
        self.assertIn(fixture.brief.base_revision, context)
        self.assertIn(moved_main, context)
        self.assertIn("origin/main", context)

    def test_ready_reviewed_branch_warns_when_head_moved_past_reviewed_candidate(self) -> None:
        fixture, reviewed_head = self._ready_commit_fixture()
        _update_origin_main(fixture.project, fixture.brief.base_revision)
        newer_head = _commit_change(fixture.project, "tracked.txt", "unreviewed follow-up\n", "Unreviewed commit")

        code, stdout, stderr = _run_post_tool_use(_post_tool_use_payload(fixture.project, "git push origin"))
        self.assertEqual(0, code)
        self.assertEqual("", stderr)
        decoded = msgspec.json.decode(stdout.encode("utf-8"), type=claude_hook.PostToolUseHookOutput)
        context = decoded.hook_specific_output.additional_context
        self.assertIn(newer_head, context)
        self.assertIn(reviewed_head, context)
        self.assertIn("draft", context.lower())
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


def _codex_stop_payload(
    cwd: Path,
    last_assistant_message: str | None,
    *,
    stop_hook_active: bool = False,
) -> bytes:
    return json.dumps(
        {
            "session_id": "codex-session-1",
            "cwd": str(cwd),
            "hook_event_name": "Stop",
            "stop_hook_active": stop_hook_active,
            "last_assistant_message": last_assistant_message,
            "extra_host_field": "ignored",
        }
    ).encode("utf-8")


def _run_codex_stop(payload: bytes, argv: list[str] | None = None) -> tuple[int, str, str]:
    stdin = io.TextIOWrapper(io.BytesIO(payload), encoding="utf-8")
    stdout = io.StringIO()
    stderr = io.StringIO()
    with (
        patch.object(sys, "argv", argv or ["pinboard-codex-stop"]),
        patch.object(sys, "stdin", stdin),
        redirect_stdout(stdout),
        redirect_stderr(stderr),
    ):
        code = claude_hook.codex_stop_main()
    return code, stdout.getvalue(), stderr.getvalue()


class CodexStopHookTest(CheckpointPackageSupport):
    def test_active_and_review_attempts_block_once_with_flat_decision_and_reason(self) -> None:
        fixture = self.checkpoint_fixture()
        _link_default_board(fixture)
        db_before = (fixture.work / "state.sqlite3").read_bytes()

        # In review state (checkpoint_fixture starts in review) with a status-only reply:
        review_payload = _codex_stop_payload(
            fixture.project,
            "Checkpoint 1 review is recorded. Next step is checkpoint acceptance.",
        )
        code, stdout, stderr = _run_codex_stop(review_payload)
        self.assertEqual(0, code)
        self.assertEqual("", stderr)
        raw = json.loads(stdout)
        self.assertEqual({"decision", "reason"}, set(raw))
        self.assertEqual("block", raw["decision"])
        self.assertNotIn("hookSpecificOutput", raw)
        self.assertIn("work-a-1", raw["reason"])
        self.assertIn("review", raw["reason"])
        self.assertEqual(db_before, (fixture.work / "state.sqlite3").read_bytes())

        # Max-once-per-turn guard: stop_hook_active=True always exits 0 silently.
        second_payload = _codex_stop_payload(
            fixture.project,
            "Checkpoint 1 review is recorded.",
            stop_hook_active=True,
        )
        self.assertEqual((0, "", ""), _run_codex_stop(second_payload))

        # Return to active state and verify active attempt also blocks once on status-only reply.
        self.transition_result(
            fixture,
            self.project_action(fixture, "return-for-correction:work-a-1"),
            {"reason": "Return to active for Stop hook check."},
        )
        active_payload = _codex_stop_payload(
            fixture.project,
            "Returned work-a-1 to active state.",
        )
        code, stdout, stderr = _run_codex_stop(active_payload)
        self.assertEqual(0, code)
        self.assertEqual("", stderr)
        decoded = msgspec.json.decode(stdout.encode("utf-8"), type=claude_hook.CodexStopOutput)
        self.assertEqual("block", decoded.decision)
        self.assertIn("active", decoded.reason)

    def test_questions_waiting_statements_paused_blocked_and_non_pinboard_exit_zero_silently(self) -> None:
        fixture = self.checkpoint_fixture()
        _link_default_board(fixture)

        for message in (
            None,
            "   ",
            "Should I proceed to Checkpoint 2?",
            "Status updated; waiting for your go-ahead.",
            "Awaiting your decision on the architecture trade-off.",
            "Your call on option A or B.",
            "Let me know how you want to proceed.",
            "Please confirm before merging.",
            "I need your approval before I proceed.",
        ):
            with self.subTest(message=message):
                self.assertEqual(
                    (0, "", ""),
                    _run_codex_stop(_codex_stop_payload(fixture.project, message)),
                )

        # Malformed JSON, extra argv, and non-Pinboard directories fail open silently.
        with tempfile.TemporaryDirectory() as directory:
            non_repo = Path(directory)
            for payload, argv in (
                (_codex_stop_payload(non_repo, "Done with step 1."), None),
                (b"not-json", None),
                (b'{"cwd":"/tmp"}', None),
                (_codex_stop_payload(fixture.project, "Done."), ["pinboard-codex-stop", "--extra"]),
            ):
                with self.subTest(payload=payload[:32], argv=argv):
                    self.assertEqual((0, "", ""), _run_codex_stop(payload, argv=argv))

        # Paused with a pending decision batch allows stop silently.
        returned = self.transition_result(
            fixture,
            self.project_action(fixture, "return-for-correction:work-a-1"),
            {"reason": "Return to active before pausing."},
        )
        self.assertEqual("committed", returned["status"], returned)
        paused = self.transition_result(
            fixture,
            self.project_action(fixture, "pause:work-a-1"),
            {
                "schema": "pinboard-pause-decisions/v1",
                "reason": "Need human decision.",
                "decisions": [
                    {
                        "decision_id": "d1",
                        "question": "Pick approach?",
                        "options": ["Option A", "Option B"],
                        "recommendation": "Option A",
                        "unblocks": "Proceed",
                        "deferral_cost": "Blocks delivery",
                    }
                ],
            },
        )
        self.assertEqual("committed", paused["status"], paused)
        self.assertEqual(
            (0, "", ""),
            _run_codex_stop(_codex_stop_payload(fixture.project, "Paused work-a-1.")),
        )

        # Blocked attempt also allows stop silently (use a fresh fixture in active state).
        blocked_fixture = self.checkpoint_fixture()
        _link_default_board(blocked_fixture)
        returned_for_block = self.transition_result(
            blocked_fixture,
            self.project_action(blocked_fixture, "return-for-correction:work-a-1"),
            {"reason": "Return to active before blocking."},
        )
        self.assertEqual("committed", returned_for_block["status"], returned_for_block)
        blocked = self.transition_result(
            blocked_fixture,
            self.project_action(blocked_fixture, "block:work-a-1"),
            {"unblocker": {"kind": "outside-condition", "condition": "External CI outage."}},
        )
        self.assertEqual("committed", blocked["status"], blocked)
        self.assertEqual(
            (0, "", ""),
            _run_codex_stop(_codex_stop_payload(blocked_fixture.project, "Blocked work-a-1.")),
        )
