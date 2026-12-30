"""Cross-runtime Stop framing and fail-open native event translation."""

import io
import json
import sys
import tempfile
import unittest
from collections.abc import Callable
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from pinboard import antigravity_stop, claude_stop, codex_hook, stop_hook
from tests.checkpoint_support import CheckpointPackageSupport
from tests.support import JsonObject

CONVERSATION = "conversation-id"
BROKEN_FORK = (
    "Pending decisions\n\nA. Use each clip's boundary.\nB. Keep zero and document the mismatch.\n\nWhich option?"
)
VALID_FORK = (
    "Product fork. Brief Contract 3 promises zero, while `tests/test_preview.py:81` requires each clip's boundary.\n\n"
    "A. Keep zero for clients relying on the old preview.\n"
    "B. Use clip boundaries so multi-clip previews match insertion.\n\n"
    "I recommend B for precise editing. Which behavior should govern?"
)
VALID_APPROVAL = (
    "Authorization check. Brief Contract 3 conflicts with `tests/test_preview.py:81`. "
    "I recommend changing the brief to allow the supported clip behavior. Approve / keep current?"
)
UNFRAMED_SCOPE_APPROVAL = "Do you approve applying the patch that exceeds the agreed scope?"
SECOND_FORK = (
    "Product fork. Brief Contract 5 conflicts with tests/test_export.py:24.\n\n"
    "A. Preserve legacy headers for existing integrations.\n"
    "B. Write canonical headers so new exports have a single schema.\n\n"
    "I recommend A while those integrations are supported. Which header should exports use?"
)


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


def _antigravity_event(cwd: Path, transcript: Path) -> JsonObject:
    return {
        "cwd": str(cwd),
        "hookEventName": "Stop",
        "conversationId": CONVERSATION,
        "transcriptPath": str(transcript),
        "executionNum": 0,
        "terminationReason": "NO_TOOL_CALL",
        "fullyIdle": True,
        "continuationActive": False,
    }


def _transcript(root: Path) -> Path:
    path = root / "brain" / CONVERSATION / ".system_generated" / "logs" / "transcript_full.jsonl"
    path.parent.mkdir(parents=True)
    return path


def _step(reply: str) -> JsonObject:
    return {"source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "content": reply}


def _line(step: JsonObject) -> bytes:
    return json.dumps(step).encode() + b"\n"


class SharedStopHookTest(CheckpointPackageSupport):
    def test_owned_attempt_applies_the_same_framing_to_each_native_stop(self) -> None:
        fixture = self.active_fixture()
        default_board = fixture.project / ".pinboard"
        if not default_board.exists():
            default_board.symlink_to(fixture.work)
        db_path = fixture.work / "state.sqlite3"
        before = db_path.read_bytes()
        transcript = _transcript(fixture.work)
        antigravity = _antigravity_event(fixture.project, transcript)
        for reply, nudge in (
            (BROKEN_FORK, True),
            (VALID_FORK, False),
            (VALID_APPROVAL, False),
            (
                f"1. {VALID_APPROVAL}\n\n2. {VALID_FORK}\n\n"
                "Pending decisions\n\n1. approve (recommended) / keep current\n2. A / B (B recommended)",
                False,
            ),
            (f"{VALID_FORK}\n\n{VALID_APPROVAL}", False),
            (f"1. {VALID_FORK}\n\n2. {SECOND_FORK}", False),
            (
                f"1. {VALID_FORK}\n\n2. "
                + SECOND_FORK.replace("Brief Contract 5 conflicts with tests/test_export.py:24.", "").replace(
                    "I recommend A while those integrations are supported. ", ""
                ),
                True,
            ),
            (f"1. {VALID_APPROVAL}\n\n2. {UNFRAMED_SCOPE_APPROVAL}", True),
            (VALID_APPROVAL.replace("Brief Contract 3", "the plan"), True),
            (
                VALID_FORK.replace(
                    "Keep zero for clients relying on the old preview", "Keep zero and document the mismatch"
                ),
                True,
            ),
            (VALID_FORK.replace("I recommend B for precise editing.", "I have no recommendation."), True),
            ("Could you tell me what label you prefer?", False),
            ("Which label do you prefer?\n\nA. Short\nB. Long", False),
            ("Waiting for your go-ahead.", False),
            ("The authorization check is complete. Waiting for your approval before proceeding.", False),
            (UNFRAMED_SCOPE_APPROVAL, True),
            ("May I expand the accepted scope?", True),
            ("> Pending decisions\n> Is this a test example?\nCould you clarify the label?", False),
        ):
            transcript.write_bytes(_line(_step(reply)))
            for entry, event, decision, continuation in (
                (codex_hook.stop_main, _direct_event(fixture.project, reply), "block", {"stop_hook_active": True}),
                (claude_stop.stop_main, _direct_event(fixture.project, reply), "block", {"stop_hook_active": True}),
                (antigravity_stop.stop_main, antigravity, "continue", {"continuationActive": True}),
            ):
                with self.subTest(entry=entry.__module__, reply=reply):
                    code, stdout, stderr = _run_stop(entry, event)
                    self.assertEqual((0, ""), (code, stderr))
                    if nudge:
                        outcome = json.loads(stdout)
                        self.assertEqual(decision, outcome["decision"])
                        self.assertIn("both conflicting authorities", outcome["reason"])
                        self.assertNotIn(reply, stdout)
                    else:
                        self.assertEqual("", stdout)
                    self.assertEqual((0, "", ""), _run_stop(entry, event | continuation))
        self.assertEqual(before, db_path.read_bytes())


class NativeStopAdapterTest(unittest.TestCase):
    def test_claude_reads_current_reply_without_opening_a_transcript(self) -> None:
        event = _direct_event(Path("/managed"), BROKEN_FORK)
        with patch.object(stop_hook, "evaluate_stop", return_value="Native stop reason") as evaluate:
            self.assertEqual(
                (0, '{"decision":"block","reason":"Native stop reason"}\n', ""),
                _run_stop(claude_stop.stop_main, event),
            )
            evaluate.assert_called_once_with(Path("/managed"), CONVERSATION, BROKEN_FORK)
        with patch.object(stop_hook, "evaluate_stop") as evaluate:
            for changes in ({"hook_event_name": "SessionStart"}, {"stop_hook_active": "false"}):
                self.assertEqual((0, "", ""), _run_stop(claude_stop.stop_main, event | changes))
            evaluate.assert_not_called()

    def test_antigravity_reads_only_a_final_current_response_from_the_selected_transcript(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            cwd = Path(temporary)
            transcript = _transcript(cwd)
            event = _antigravity_event(cwd, transcript)
            latest = "Current turn response."
            previous = _line(_step(BROKEN_FORK))
            transcript.write_bytes(
                b"x" * (300 * 1024)
                + b"\n"
                + previous
                + _line({"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "New turn"})
                + _line(_step(latest) | {"type": "MODEL_RESPONSE"})
            )
            with patch.object(stop_hook, "evaluate_stop", return_value="Native stop reason") as evaluate:
                self.assertEqual(
                    (0, '{"decision":"continue","reason":"Native stop reason"}\n', ""),
                    _run_stop(antigravity_stop.stop_main, event),
                )
                evaluate.assert_called_once_with(cwd, CONVERSATION, latest)
            with patch.object(stop_hook, "evaluate_stop") as evaluate:
                for newer in (
                    _line({"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "New turn"}),
                    _line(_step("Tool only.") | {"tool_calls": [{"name": "read_file"}]}),
                    _line(_step("Truncated.") | {"truncated_fields": ["content"]}),
                    _line(_step(latest) | {"source": "SYSTEM"}),
                    _line(_step(latest) | {"status": "ERROR"}),
                    _line(_step(latest)).removesuffix(b"\n"),
                    b'{"bad current":\n',
                ):
                    transcript.write_bytes(previous + newer)
                    self.assertEqual((0, "", ""), _run_stop(antigravity_stop.stop_main, event))
                transcript.write_bytes(_line(_step(latest)))
                for changes in (
                    {"executionNum": 1},
                    {"fullyIdle": False},
                    {"terminationReason": "USER_CANCELED"},
                    {"terminationReason": "ERROR"},
                    {"conversationId": "another-conversation"},
                    {"transcriptPath": str(cwd / "missing.jsonl")},
                ):
                    self.assertEqual((0, "", ""), _run_stop(antigravity_stop.stop_main, event | changes))
                evaluate.assert_not_called()
