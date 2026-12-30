"""Cross-runtime continuation and fail-open native Stop events."""

import io
import json
import sys
import unittest
from collections.abc import Callable
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from pinboard import claude_stop, codex_hook, hook_reminders, stop_hook
from tests.checkpoint_support import CheckpointPackageSupport
from tests.support import JsonObject

CONVERSATION = "conversation-id"


def _run_stop(entry: Callable[[], int], event: JsonObject) -> tuple[int, str, str]:
    stdin = io.TextIOWrapper(io.BytesIO(json.dumps(event).encode()))
    stdout, stderr = io.StringIO(), io.StringIO()
    with (
        patch.object(sys, "argv", ["pinboard-stop"]),
        patch.object(sys, "stdin", stdin),
        redirect_stdout(stdout),
        redirect_stderr(stderr),
    ):
        code = entry()
    return code, stdout.getvalue(), stderr.getvalue()


def _direct_event(cwd: Path, reply: str) -> JsonObject:
    return {
        "cwd": str(cwd),
        "hook_event_name": "Stop",
        "session_id": CONVERSATION,
        "stop_hook_active": False,
        "last_assistant_message": reply,
        "transcript_path": "/unavailable/do-not-read.jsonl",
    }


class SharedStopHookTest(CheckpointPackageSupport):
    def test_both_native_stops_remind_owned_work_on_status_and_skip_questions_and_waits(self) -> None:
        fixture = self.active_fixture()
        default_board = fixture.project / ".pinboard"
        if not default_board.exists():
            default_board.symlink_to(fixture.work)
        db_path = fixture.work / "state.sqlite3"
        before = db_path.read_bytes()
        for entry in (codex_hook.stop_main, claude_stop.stop_main):
            with self.subTest(entry=entry.__module__):
                for reply in ("The checks passed.", "Progress recorded.\n" * 15000):
                    event = _direct_event(fixture.project, reply)
                    code, stdout, stderr = _run_stop(entry, event)
                    self.assertEqual((0, ""), (code, stderr))
                    outcome = self.json_object(json.loads(stdout))
                    self.assertEqual({"decision", "reason"}, set(outcome))
                    self.assertEqual("block", outcome["decision"])
                    self.assertIn("Pinboard active work reminder", str(outcome["reason"]))
                    self.assertEqual((0, "", ""), _run_stop(entry, event | {"stop_hook_active": True}))

                for reply in (
                    "Should I change the scope? The tests passed.",
                    "Waiting for your approval.",
                    "Do you approve applying the patch that exceeds the agreed scope?",
                ):
                    self.assertEqual((0, "", ""), _run_stop(entry, _direct_event(fixture.project, reply)))

        self.assertEqual(before, db_path.read_bytes())


class NativeStopAdapterTest(unittest.TestCase):
    def test_claude_reads_current_reply_without_opening_a_transcript(self) -> None:
        reply = "The checks passed."
        event = _direct_event(Path("/managed"), reply)
        with patch.object(stop_hook, "evaluate_stop", return_value="Native stop reason") as evaluate:
            self.assertEqual(
                (0, '{"decision":"block","reason":"Native stop reason"}\n', ""),
                _run_stop(claude_stop.stop_main, event),
            )
            evaluate.assert_called_once_with(Path("/managed"), CONVERSATION, reply)

    def test_both_native_stops_fail_open_on_bad_events_and_unavailable_state(self) -> None:
        event = _direct_event(Path("/managed"), "The checks passed.")
        invalid_fields: tuple[JsonObject, ...] = (
            {"hook_event_name": "SessionStart"},
            {"stop_hook_active": "false"},
            {"last_assistant_message": None},
            {"last_assistant_message": "   "},
        )
        with patch.object(
            hook_reminders, "open_checkout_store", side_effect=OSError("Ledger unreadable.")
        ) as open_store:
            for entry in (codex_hook.stop_main, claude_stop.stop_main):
                with self.subTest(entry=entry.__module__):
                    open_store.reset_mock()
                    for changes in invalid_fields:
                        self.assertEqual((0, "", ""), _run_stop(entry, event | changes))
                    open_store.assert_not_called()
                    self.assertEqual((0, "", ""), _run_stop(entry, event))
                    open_store.assert_called_once_with(Path("/managed"))
