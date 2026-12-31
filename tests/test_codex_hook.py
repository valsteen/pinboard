"""Unit and regression tests for the phase-gated Codex Stop hook."""

import io
import json
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Callable
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import msgspec

from pinboard import claude_stop, codex_hook, hook_reminders, stop_hook
from pinboard.application import decision_batches, query_models
from pinboard.domain import decision_models, work_models
from pinboard.domain.identifiers import AttemptId, TaskId, WorkItemId
from pinboard.mcp import read_operations
from pinboard.mcp import server as mcp_server
from tests.artifact_support import read_artifact_bytes, replace_artifact_payload
from tests.checkpoint_support import CheckpointFixture, CheckpointPackageSupport
from tests.sqlite_support import (
    inspect_state,
)


def _codex_stop_payload(
    cwd: Path,
    last_assistant_message: str | None,
    *,
    stop_hook_active: bool = False,
    session_id: str | None = None,
) -> bytes:
    payload: dict[str, object] = {
        "cwd": str(cwd),
        "hook_event_name": "Stop",
        "stop_hook_active": stop_hook_active,
        "last_assistant_message": last_assistant_message,
        "extra_host_field": "ignored",
    }
    if session_id is not None:
        payload["session_id"] = session_id
    return json.dumps(payload).encode("utf-8")


def _run_codex_stop(payload: bytes, argv: list[str] | None = None) -> tuple[int, str, str]:
    return _run_native_stop(codex_hook.stop_main, payload, argv)


def _run_native_stop(entry: Callable[[], int], payload: bytes, argv: list[str] | None) -> tuple[int, str, str]:
    stdin = io.TextIOWrapper(io.BytesIO(payload), encoding="utf-8")
    stdout = io.StringIO()
    stderr = io.StringIO()
    with (
        patch.object(sys, "argv", argv or ["pinboard-codex-stop"]),
        patch.object(sys, "stdin", stdin),
        redirect_stdout(stdout),
        redirect_stderr(stderr),
    ):
        code = entry()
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


def _link_default_board(fixture: CheckpointFixture) -> None:
    default_board = fixture.project / ".pinboard"
    if not default_board.exists() and fixture.work != default_board:
        default_board.symlink_to(fixture.work)


_SAMPLE_CHECKPOINT = query_models.TerminalCurrentCheckpoint("cp-1", "Checkpoint 1")


def _sample_attempt(
    state: work_models.AttemptState,
    *,
    candidate_revision: str | None = "a" * 40,
    decision_batch: decision_batches.DecisionBatchView | None = None,
) -> query_models.ItemStatusAttempt:
    return query_models.ItemStatusAttempt(
        "work-a-1",
        state,
        "feature/work-a",
        candidate_revision,
        None,
        decision_batch,
        _SAMPLE_CHECKPOINT,
        (),
    )


def _sample_decision_batch() -> decision_batches.DecisionBatchView:
    return decision_batches.DecisionBatchView(
        1,
        datetime(2026, 9, 6, 12, 0, tzinfo=UTC),
        "task-1",
        "Mac",
        "Need decision",
        decision_batches.DecisionViews(
            (
                decision_batches.CurrentDecisionView(
                    "d1",
                    "Pick approach?",
                    ("Option A", "Option B"),
                    "Option A",
                    "Proceed",
                    "Blocks delivery",
                    work_models.PauseStopKind.PRODUCT_TRADEOFF,
                    ("Brief Contract 1", "tests/test_input.py:81"),
                ),
            ),
        ),
        None,
    )


def _sample_review_artifact() -> query_models.CandidateReviewArtifact:
    return query_models.CandidateReviewArtifact(
        10,
        "artifacts/evidence/review.json",
        "b" * 64,
        128,
        5,
    )


class CodexStopBranchCoverageTest(unittest.TestCase):
    def test_every_attempt_state_branch_is_exhaustively_handled(self) -> None:
        head = "a" * 40
        checkout = Path("/nonexistent/checkout")
        review_pending = hook_reminders.ReviewPhase.PENDING

        for state in work_models.AttemptState:
            with self.subTest(state=state):
                reason = stop_hook._attempt_stop_reason(
                    "work-a",
                    _SAMPLE_CHECKPOINT,
                    head,
                    checkout,
                    _sample_attempt(state, candidate_revision=head),
                    review_pending,
                    None,
                    True,
                    False,
                )
                if state in (work_models.AttemptState.ACTIVE, work_models.AttemptState.REVIEW):
                    self.assertIsNotNone(reason)
                    assert reason is not None
                    self.assertIn(state.value, reason)
                else:
                    self.assertIsNone(reason)

        # ACTIVE with a pending decision_batch stays silent.
        self.assertIsNone(
            stop_hook._attempt_stop_reason(
                "work-a",
                _SAMPLE_CHECKPOINT,
                head,
                checkout,
                _sample_attempt(
                    work_models.AttemptState.ACTIVE,
                    candidate_revision=None,
                    decision_batch=_sample_decision_batch(),
                ),
                review_pending,
                None,
                True,
                False,
            )
        )

        # REVIEW with a pending decision_batch stays silent.
        self.assertIsNone(
            stop_hook._attempt_stop_reason(
                "work-a",
                _SAMPLE_CHECKPOINT,
                head,
                checkout,
                _sample_attempt(
                    work_models.AttemptState.REVIEW,
                    candidate_revision=head,
                    decision_batch=_sample_decision_batch(),
                ),
                review_pending,
                None,
                True,
                False,
            )
        )

        # Resolved decision_batch must NOT silence ACTIVE or REVIEW reminders.
        resolved_batch = msgspec.structs.replace(
            _sample_decision_batch(),
            resolution=decision_batches.ResolutionView(
                2,
                datetime(2026, 9, 6, 13, 0, tzinfo=UTC),
                "task-1",
                "Mac",
                (decision_batches.DecisionAnswer("d1", "Option A"),),
            ),
        )
        for state in (work_models.AttemptState.ACTIVE, work_models.AttemptState.REVIEW):
            with self.subTest(resolved_state=state):
                reason = stop_hook._attempt_stop_reason(
                    "work-a",
                    _SAMPLE_CHECKPOINT,
                    head,
                    checkout,
                    _sample_attempt(
                        state,
                        candidate_revision=head if state == work_models.AttemptState.REVIEW else None,
                        decision_batch=resolved_batch,
                    ),
                    review_pending,
                    None,
                    True,
                    False,
                )
                self.assertIsNotNone(reason)
                assert reason is not None
                self.assertIn(state.value, reason)

        # MCP _attempt_turn_continuation honors decision_batches.is_pending in both ACTIVE and REVIEW.
        active_cont = query_models.ActiveAttemptContinuation(
            "pinboard-attempt-continuation/v2",
            AttemptId("work-a-1"),
            WorkItemId("work-a"),
            1,
            TaskId("task-1"),
            False,
            False,
            query_models.ActiveActionContinuation(
                decision_models.ContinueAction(
                    decision_models.MutationActionCapability(
                        AttemptId("work-a-1"),
                        "Continue work-a",
                        "1",
                        decision_models.AuthorizationKind.PROJECT,
                        None,
                    )
                ),
                "continue",
            ),
            (),
            query_models.FORBIDDEN_ROUTES,
            _sample_decision_batch(),
        )
        review_cont = query_models.ReviewAttemptContinuation(
            "pinboard-attempt-continuation/v2",
            AttemptId("work-a-1"),
            WorkItemId("work-a"),
            1,
            TaskId("task-1"),
            False,
            False,
            query_models.ReviewContinuation(AttemptId("work-a-1"), head, "runtime-subagent"),
            (),
            query_models.FORBIDDEN_ROUTES,
            _sample_decision_batch(),
        )
        for pending_cont in (active_cont, review_cont):
            resolved_cont = replace(pending_cont, decision_batch=resolved_batch)
            self.assertIsNone(read_operations._attempt_turn_continuation(pending_cont))
            reminded = read_operations._attempt_turn_continuation(resolved_cont)
            self.assertIsNotNone(reminded)
            assert reminded is not None
            self.assertIn("no pending user decision", reminded)

    def test_every_review_verdict_branch_is_exhaustively_handled(self) -> None:
        head = "a" * 40
        other_head = "c" * 40
        checkout = Path("/nonexistent/checkout")
        attempt = _sample_attempt(work_models.AttemptState.REVIEW, candidate_revision=head)

        non_ready_verdicts: tuple[query_models.ReviewVerdict, ...] = (
            query_models.NoReviewVerdict(),
            query_models.ReturnedForCorrectionVerdict(1, "Fix issue", False),
            query_models.AcceptedAndContinuedVerdict("Continued"),
            query_models.CheckpointAcceptedVerdict("cp-1"),
        )
        for verdict in non_ready_verdicts:
            with self.subTest(verdict=type(verdict).__name__):
                review = hook_reminders.review_for_hooks(verdict, _SAMPLE_CHECKPOINT)
                reason = stop_hook._attempt_stop_reason(
                    "work-a", _SAMPLE_CHECKPOINT, head, checkout, attempt, review, None, True, False
                )
                self.assertIsNotNone(reason)
                assert reason is not None
                self.assertIn("review", reason)

        # ReadyReviewVerdict covering current candidate and HEAD stays silent.
        matching_ready = query_models.ReadyReviewVerdict(head, _sample_review_artifact())
        self.assertIsNone(
            stop_hook._attempt_stop_reason(
                "work-a", _SAMPLE_CHECKPOINT, head, checkout, attempt, matching_ready, None, True, False
            )
        )

        # ReadyReviewVerdict when HEAD moved past reviewed candidate blocks.
        stale_head_reason = stop_hook._attempt_stop_reason(
            "work-a", _SAMPLE_CHECKPOINT, other_head, checkout, attempt, matching_ready, None, True, False
        )
        self.assertIsNotNone(stale_head_reason)

        # ReadyReviewVerdict when attempt candidate differs from reviewed candidate blocks.
        mismatched_candidate_attempt = _sample_attempt(work_models.AttemptState.REVIEW, candidate_revision=other_head)
        mismatched_reason = stop_hook._attempt_stop_reason(
            "work-a",
            _SAMPLE_CHECKPOINT,
            head,
            checkout,
            mismatched_candidate_attempt,
            matching_ready,
            None,
            True,
            False,
        )
        self.assertIsNotNone(mismatched_reason)

        # A recorded working-tree verdict stays quiet when the attempt branch tip is unavailable.
        wt_candidate = "working-tree-state-sha256:" + ("d" * 64)
        wt_attempt = _sample_attempt(work_models.AttemptState.REVIEW, candidate_revision=wt_candidate)
        wt_ready = query_models.ReadyReviewVerdict(wt_candidate, _sample_review_artifact())
        self.assertIsNone(
            stop_hook._attempt_stop_reason(
                "work-a", _SAMPLE_CHECKPOINT, None, checkout, wt_attempt, wt_ready, None, False, False
            )
        )

    def test_no_verdict_prompts_a_paused_attempt(self) -> None:
        attempt = _sample_attempt(work_models.AttemptState.PAUSED)
        verdicts: tuple[query_models.ReviewVerdict, ...] = (
            query_models.NoReviewVerdict(),
            query_models.ReturnedForCorrectionVerdict(1, "Fix issue", False),
            query_models.ReadyReviewVerdict("a" * 40, _sample_review_artifact()),
            query_models.AcceptedAndContinuedVerdict("Continued"),
            query_models.CheckpointAcceptedVerdict("cp-1"),
        )
        for verdict in verdicts:
            with self.subTest(verdict=type(verdict).__name__):
                reason = stop_hook._attempt_stop_reason(
                    "work-a",
                    _SAMPLE_CHECKPOINT,
                    "a" * 40,
                    Path("/nonexistent/checkout"),
                    attempt,
                    hook_reminders.review_for_hooks(verdict, _SAMPLE_CHECKPOINT),
                    None,
                    True,
                    False,
                )
                self.assertIsNone(reason)

    def test_checkpoint_reminder_respects_explicit_pauses_and_known_checkpoint_identity(self) -> None:
        attempt = _sample_attempt(work_models.AttemptState.ACTIVE)
        accepted = query_models.CheckpointAcceptedVerdict("cp-1")
        for label, status, verdict, blocks_on_status, blocks_on_question in (
            ("matching", attempt, accepted, True, True),
            (
                "decision batch",
                msgspec.structs.replace(attempt, decision_batch=_sample_decision_batch()),
                accepted,
                False,
                False,
            ),
            (
                "plain pause",
                msgspec.structs.replace(attempt, pause_reason="Wait for approval."),
                accepted,
                False,
                False,
            ),
            (
                "rebound",
                msgspec.structs.replace(
                    attempt, current_checkpoint=query_models.TerminalCurrentCheckpoint("cp-2", "Checkpoint 2")
                ),
                accepted,
                True,
                False,
            ),
            ("missing accepted identity", attempt, query_models.CheckpointAcceptedVerdict(None), True, False),
        ):
            with self.subTest(case=label):
                checkpoint = hook_reminders.readable_checkpoint(status.current_checkpoint)
                assert checkpoint is not None
                for reply_requests_input, blocks in ((False, blocks_on_status), (True, blocks_on_question)):
                    reason = stop_hook._attempt_stop_reason(
                        "work-a",
                        checkpoint,
                        "a" * 40,
                        Path("/nonexistent/checkout"),
                        status,
                        hook_reminders.review_for_hooks(verdict, checkpoint),
                        None,
                        True,
                        reply_requests_input,
                    )
                    self.assertEqual(blocks, reason is not None, f"{reply_requests_input=}")


class CodexStopHookTest(CheckpointPackageSupport):
    def _ready_commit_fixture(self, *, terminal: bool) -> tuple[CheckpointFixture, str]:
        fixture = self.checkpoint_fixture()
        _link_default_board(fixture)
        self.transition_result(
            fixture,
            self.project_action(fixture, "return-for-correction:work-a-1"),
            {"reason": "Commit candidate for Stop hook review test."},
        )
        if terminal:
            fixture = self.terminalize_brief(fixture)
        head = _commit_change(fixture.project, "tracked.txt", "committed-ready\n", "Commit reviewed candidate")
        lease = self.native_attempt_acquire(fixture, "worker-commit")
        submission = self.native_actions(fixture, "submit-review", "work-a-1", role="worker", lease=lease)
        submitted = self.transition_result(fixture, submission, {"candidate": head})
        self.assertEqual("committed", submitted["status"], submitted)
        self.record_commissioned_review(fixture, head, "independent-reviewer")
        return fixture, head

    def test_active_and_unreviewed_review_block_once_with_flat_decision_and_reason(self) -> None:
        fixture = self.checkpoint_fixture()
        _link_default_board(fixture)
        db_before = (fixture.work / "state.sqlite3").read_bytes()

        # In review state without a ReadyReviewVerdict (checkpoint_fixture starts in unreviewed review):
        review_payload = _codex_stop_payload(
            fixture.project,
            "Checkpoint 1 candidate is submitted. Next step is independent review.",
            session_id=fixture.brief.owner_task_id,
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
            "Checkpoint 1 candidate is submitted.",
            session_id=fixture.brief.owner_task_id,
            stop_hook_active=True,
        )
        self.assertEqual((0, "", ""), _run_codex_stop(second_payload))

        # Return to active state (no decision_batch) and verify active attempt also blocks once on status-only reply.
        self.transition_result(
            fixture,
            self.project_action(fixture, "return-for-correction:work-a-1"),
            {"reason": "Return to active for Stop hook check."},
        )
        active_payload = _codex_stop_payload(
            fixture.project,
            "Returned work-a-1 to active state.",
            session_id=fixture.brief.owner_task_id,
        )
        code, stdout, stderr = _run_codex_stop(active_payload)
        self.assertEqual(0, code)
        self.assertEqual("", stderr)
        decoded = msgspec.json.decode(stdout.encode("utf-8"), type=codex_hook.CodexStopOutput)
        self.assertEqual("block", decoded.decision)
        self.assertIn("active", decoded.reason)
        for message in ("Should I continue?", "Waiting for your go-ahead."):
            self.assertEqual(
                (0, "", ""),
                _run_codex_stop(_codex_stop_payload(fixture.project, message, session_id=fixture.brief.owner_task_id)),
            )

    def test_review_with_ready_verdict_stays_silent_on_conversational_handover_summary_and_draft_pr_replies(
        self,
    ) -> None:
        fixture, _head = self._ready_commit_fixture(terminal=True)
        db_before = (fixture.work / "state.sqlite3").read_bytes()

        for label, message in (
            ("conversational", "Sounds good, I can walk through any part of the diff."),
            ("handover", "Candidate review is ready on this branch. Everything is verified for human disposition."),
            ("summary", "Summary of changes: updated codex_hook.py and hook_reminders.py; all checks passed."),
            ("draft-pr", "Opened draft PR #142 with the verified candidate commit."),
        ):
            with self.subTest(reply_kind=label):
                self.assertEqual(
                    (0, "", ""),
                    _run_codex_stop(
                        _codex_stop_payload(fixture.project, message, session_id=fixture.brief.owner_task_id)
                    ),
                )
        self.assertEqual(db_before, (fixture.work / "state.sqlite3").read_bytes())

        # Advancing HEAD past the reviewed commit makes the verdict stale, so bare status reports block again.
        _commit_change(fixture.project, "tracked.txt", "unreviewed follow-up\n", "Advance HEAD past review")
        code, stdout, stderr = _run_codex_stop(
            _codex_stop_payload(
                fixture.project, "Pushed a follow-up commit to the branch.", session_id=fixture.brief.owner_task_id
            )
        )
        self.assertEqual(0, code)
        self.assertEqual("", stderr)
        decoded = msgspec.json.decode(stdout.encode("utf-8"), type=codex_hook.CodexStopOutput)
        self.assertEqual("block", decoded.decision)
        self.assertIn("review", decoded.reason)

    def test_review_with_ready_working_tree_verdict_stays_silent_until_working_tree_drifts(self) -> None:
        fixture = self.checkpoint_fixture()
        _link_default_board(fixture)
        self.transition_result(
            fixture,
            self.project_action(fixture, "return-for-correction:work-a-1"),
            {"reason": "Submit working-tree candidate for Stop hook review test."},
        )
        fixture = self.terminalize_brief(fixture)
        (fixture.project / "tracked.txt").write_text("working-tree-ready\n", encoding="utf-8")
        observed = fixture.call_advertised_tool(
            "pinboard_candidate_observe",
            {"project_root": str(fixture.project), "work_root": str(fixture.work), "attempt_id": "work-a-1"},
        )
        candidate = str(observed["candidate"])
        lease = self.native_attempt_acquire(fixture, "worker-wt")
        submission = self.native_actions(fixture, "submit-review", "work-a-1", role="worker", lease=lease)
        submitted = self.transition_result(fixture, submission, {"candidate": candidate})
        self.assertEqual("committed", submitted["status"], submitted)
        self.record_commissioned_review(fixture, candidate, "independent-reviewer")

        self.assertEqual(
            (0, "", ""),
            _run_codex_stop(
                _codex_stop_payload(
                    fixture.project,
                    "Summary: working-tree candidate passed independent review and is ready for disposition.",
                    session_id=fixture.brief.owner_task_id,
                )
            ),
        )

        # Modifying a tracked file after ready review invalidates working-tree coverage and blocks again.
        (fixture.project / "tracked.txt").write_text("drifted after review\n", encoding="utf-8")
        code, stdout, stderr = _run_codex_stop(
            _codex_stop_payload(
                fixture.project, "Adjusted tracked.txt locally.", session_id=fixture.brief.owner_task_id
            )
        )
        self.assertEqual(0, code)
        self.assertEqual("", stderr)
        decoded = msgspec.json.decode(stdout.encode("utf-8"), type=codex_hook.CodexStopOutput)
        self.assertEqual("block", decoded.decision)
        self.assertIn("review", decoded.reason)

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
                    _run_codex_stop(
                        _codex_stop_payload(fixture.project, message, session_id=fixture.brief.owner_task_id)
                    ),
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
                "schema": "pinboard-pause-decisions/v2",
                "reason": "Need human decision.",
                "decisions": [
                    {
                        "decision_id": "d1",
                        "question": "Pick approach?",
                        "options": ["Option A", "Option B"],
                        "recommendation": "Option A",
                        "unblocks": "Proceed",
                        "deferral_cost": "Blocks delivery",
                        "stop_kind": "product-tradeoff",
                        "conflicting_authorities": ["Brief Contract 1", "tests/test_input.py:81"],
                    }
                ],
            },
        )
        self.assertEqual("committed", paused["status"], paused)
        self.assertEqual(
            (0, "", ""),
            _run_codex_stop(
                _codex_stop_payload(fixture.project, "Paused work-a-1.", session_id=fixture.brief.owner_task_id)
            ),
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
            _run_codex_stop(
                _codex_stop_payload(
                    blocked_fixture.project, "Blocked work-a-1.", session_id=blocked_fixture.brief.owner_task_id
                )
            ),
        )

    def _linked_worktree_fixture(self, fixture: CheckpointFixture) -> tuple[CheckpointFixture, Path]:
        _link_default_board(fixture)
        worktree_dir = Path(self.enterContext(tempfile.TemporaryDirectory())) / "linked-wt-work-a"
        subprocess.run(["git", "checkout", "--", "."], cwd=fixture.project, check=True, capture_output=True, text=True)
        subprocess.run(
            ["git", "checkout", "-B", "main", fixture.brief.base_revision],
            cwd=fixture.project,
            check=True,
            capture_output=True,
            text=True,
        )
        subprocess.run(
            ["git", "worktree", "add", str(worktree_dir), fixture.brief.branch],
            cwd=fixture.project,
            check=True,
            capture_output=True,
            text=True,
        )
        self.addCleanup(
            subprocess.run,
            ["git", "worktree", "remove", "--force", str(worktree_dir)],
            cwd=fixture.project,
            check=False,
            capture_output=True,
            text=True,
        )
        return replace(fixture, project=worktree_dir), worktree_dir

    def test_plain_human_decision_pause_keeps_branch_and_session_quiet(self) -> None:
        fixture = self.active_fixture()
        _, worktree_dir = self._linked_worktree_fixture(fixture)
        question = "Do you approve applying the patch that exceeds the agreed scope?"
        paused = self.transition_result(
            fixture,
            self.project_action(fixture, "pause:work-a-1"),
            {
                "reason": "The patch exceeds scope.",
                "unblocker": {"kind": "human-decision", "question": question},
            },
        )
        self.assertEqual("committed", paused["status"], paused)
        db_path = fixture.work / "state.sqlite3"
        before = db_path.read_bytes()
        for checkout, session in ((worktree_dir, None), (fixture.project, fixture.brief.owner_task_id)):
            with self.subTest(checkout=checkout):
                for message in (question, "Waiting for your approval.", "Previous checks passed."):
                    self.assertEqual(
                        (0, "", ""),
                        _run_codex_stop(_codex_stop_payload(checkout, message, session_id=session)),
                    )
        self.assertEqual(before, db_path.read_bytes())

    def test_checkpoint_acceptance_reminds_the_owning_checkout_and_session_once(self) -> None:
        fixture = self.checkpoint_fixture(checkpoint_id="checkpoint-1", candidate_form="current-head")
        self.record_commissioned_review(fixture, fixture.candidate_revision, "checkpoint-reviewer")
        worktree_fixture, worktree_dir = self._linked_worktree_fixture(fixture)
        accepted = self.transition_result(
            worktree_fixture,
            self.project_action(worktree_fixture, "accept-checkpoint:work-a-1"),
            {
                "checkpoint": "checkpoint-1",
                "candidate": fixture.candidate_revision,
                "evidence": "Checkpoint 1 verified.",
            },
        )
        self.assertEqual("committed", accepted["status"], accepted)
        db_before = (fixture.work / "state.sqlite3").read_bytes()
        owner_session = fixture.brief.owner_task_id
        status_message = "Checkpoint 1 is accepted. Checkpoint 2 is next."

        for checkout, session_id in ((worktree_dir, None), (fixture.project, owner_session)):
            for message in (
                status_message,
                "Should I start Checkpoint 2?",
                "Pending decisions\nShould I start Checkpoint 2?",
                "Waiting for your go-ahead on the next checkpoint.",
            ):
                for entry in (codex_hook.stop_main, claude_stop.stop_main):
                    with self.subTest(entry=entry.__module__, checkout=checkout, message=message):
                        payload = _codex_stop_payload(checkout, message, session_id=session_id)
                        code, stdout, stderr = _run_native_stop(entry, payload, None)
                        self.assertEqual((0, ""), (code, stderr))
                        output = msgspec.json.decode(stdout.encode("utf-8"), type=codex_hook.CodexStopOutput)
                        self.assertEqual("block", output.decision)
                        self.assertIn(fixture.brief.attempt_id, output.reason)
                        self.assertIn(fixture.brief.branch, output.reason)
                        self.assertIn("next declared brief", output.reason)
                        capped = _codex_stop_payload(checkout, message, stop_hook_active=True, session_id=session_id)
                        self.assertEqual((0, "", ""), _run_native_stop(entry, capped, None))

        for session_id in ("unrelated-codex-session", None):
            with self.subTest(unowned_session=session_id):
                payload = _codex_stop_payload(fixture.project, status_message, session_id=session_id)
                self.assertEqual((0, "", ""), _run_codex_stop(payload))
        with patch.object(hook_reminders, "open_checkout_store", side_effect=OSError("Ledger unreadable.")):
            payload = _codex_stop_payload(fixture.project, status_message, session_id=owner_session)
            self.assertEqual((0, "", ""), _run_codex_stop(payload))
        self.assertEqual(db_before, (fixture.work / "state.sqlite3").read_bytes())

    def test_rebound_checkpoint_with_unreadable_brief_stays_silent_from_linked_worktree(self) -> None:
        fixture = self.accepted_package_fixture(checkpoint_id="checkpoint-1", candidate_form="current-head")
        worktree_fixture, worktree_dir = self._linked_worktree_fixture(fixture)
        payload = _codex_stop_payload(worktree_dir, "Checkpoint 1 is accepted. Checkpoint 2 is next.", session_id=None)
        code, stdout, stderr = _run_codex_stop(payload)
        self.assertEqual((0, ""), (code, stderr))
        self.assertEqual("block", msgspec.json.decode(stdout.encode(), type=codex_hook.CodexStopOutput).decision)

        rebound_brief = msgspec.structs.replace(
            fixture.brief,
            artifact_revision=2,
            checkpoint=msgspec.structs.replace(fixture.brief.checkpoint, checkpoint_id="checkpoint-2"),
            checkout_selection=work_models.CheckoutSelection.ISOLATED,
        )
        roots = {"project_root": str(worktree_dir), "work_root": str(fixture.work)}
        published = worktree_fixture.call_native_tool(
            mcp_server.BRIEF_PUBLISH_TOOL,
            {**roots, "brief": self.json_object(msgspec.json.decode(msgspec.json.encode(rebound_brief)))},
        )
        self.assertEqual("committed", published["status"], published)
        reference = self.json_object(published["reference"])
        rebound = self.transition_result(
            worktree_fixture,
            self.project_action(worktree_fixture, "rebind-attempt:work-a-1"),
            {
                "branch": rebound_brief.branch,
                "base_revision": rebound_brief.base_revision,
                "brief_artifact_ref_id": reference["artifact_ref_id"],
            },
        )
        self.assertEqual("committed", rebound["status"], rebound)
        self.assertIn("active work reminder", _run_codex_stop(payload)[1])
        for message in ("What is the next step?", "Waiting for your answer."):
            self.assertEqual((0, "", ""), _run_codex_stop(_codex_stop_payload(worktree_dir, message, session_id=None)))

        replace_artifact_payload(fixture.work, str(reference["selector"]), None)
        item = worktree_fixture.call_native_tool(
            mcp_server.ITEM_STATUS_TOOL, {"request": {**roots, "operation": "item", "item_id": "work-a"}}
        )
        self.assertEqual({"kind": "checkpoint-accepted", "checkpoint": "checkpoint-1"}, item["review_verdict"])
        (attempt,) = self.json_array(item["attempts"])
        status = self.json_object(attempt)
        self.assertEqual("active", status["state"])
        self.assertEqual("unreadable", self.json_object(status["current_checkpoint"])["kind"])
        self.assertEqual((0, "", ""), _run_codex_stop(payload))

    def test_native_stops_fail_open_when_selected_checkpoint_is_unreadable(self) -> None:
        for state in (work_models.AttemptState.ACTIVE, work_models.AttemptState.REVIEW):
            self._assert_unreadable_checkpoint_stays_quiet(state)

    def _assert_unreadable_checkpoint_stays_quiet(self, state: work_models.AttemptState) -> None:
        project_item_status = hook_reminders.project_item_status
        fixture = self.checkpoint_fixture(submitted=state is work_models.AttemptState.REVIEW)
        _, worktree_dir = self._linked_worktree_fixture(fixture)
        facts = fixture.store.read_item_status(WorkItemId(fixture.brief.item_id))
        assert facts is not None
        (attempt,) = facts.attempts
        selector = attempt.brief_reference.selector
        content = read_artifact_bytes(fixture.work, selector)
        original_ledger = inspect_state(fixture.store)
        observed: list[query_models.ItemStatus | None] = []

        def read_without_brief(
            opened: hook_reminders.CheckoutStore, selected: hook_reminders.OpenHookAttempt, observed_at: datetime
        ) -> query_models.ItemStatus | None:
            # Selection has already read the brief to establish ownership.
            replace_artifact_payload(fixture.work, selector, None)
            try:
                status = project_item_status(opened, selected, observed_at)
            finally:
                replace_artifact_payload(fixture.work, selector, content)
            observed.append(status)
            return status

        for checkout, session, missing_branch, reminder in (
            (worktree_dir, fixture.brief.owner_task_id, False, "active work reminder"),
            (fixture.project, fixture.brief.owner_task_id, False, "active work reminder"),
            (fixture.project, fixture.brief.owner_task_id, True, "is missing locally"),
        ):
            branch_tip = (
                patch.object(stop_hook.git_root, "resolve_local_ref_revision", return_value=None)
                if missing_branch
                else nullcontext()
            )
            with branch_tip:
                payload = _codex_stop_payload(checkout, "The checks passed.", session_id=session)
                for entry in (codex_hook.stop_main, claude_stop.stop_main):
                    with self.subTest(state=state, entry=entry.__module__, checkout=checkout, reminder=reminder):
                        code, stdout, stderr = _run_native_stop(entry, payload, None)
                        self.assertEqual((0, ""), (code, stderr))
                        control = msgspec.json.decode(stdout, type=codex_hook.CodexStopOutput)
                        self.assertEqual("block", control.decision)
                        self.assertIn(reminder, control.reason)

                        with patch.object(hook_reminders, "project_item_status", side_effect=read_without_brief):
                            self.assertEqual((0, "", ""), _run_native_stop(entry, payload, None))
                        (status,) = observed
                        observed.clear()
                        assert status is not None
                        (selected,) = status.attempts
                        self.assertEqual(state, selected.state)
                        self.assertIsInstance(selected.current_checkpoint, query_models.UnreadableCurrentCheckpoint)
        self.assertEqual(original_ledger, inspect_state(fixture.store))

    def test_session_id_fallback_covers_linked_worktree_attempts_from_main_checkout(self) -> None:
        fixture = self.checkpoint_fixture()
        worktree_fixture, worktree_dir = self._linked_worktree_fixture(fixture)
        owner_session = fixture.brief.owner_task_id
        attempt_branch = fixture.brief.branch

        # Unreviewed REVIEW attempt in linked worktree blocks when event.cwd is main and session_id matches.
        code, stdout, stderr = _run_codex_stop(
            _codex_stop_payload(fixture.project, "Submitted candidate in linked worktree.", session_id=owner_session)
        )
        self.assertEqual((0, ""), (code, stderr))
        decoded = msgspec.json.decode(stdout.encode("utf-8"), type=codex_hook.CodexStopOutput)
        self.assertEqual("block", decoded.decision)
        self.assertIn("work-a-1", decoded.reason)
        self.assertIn(attempt_branch, decoded.reason)
        self.assertIn("review", decoded.reason)

        # Unrelated or missing session_id in main checkout stays silent.
        for sid in ("unrelated-codex-session", None):
            self.assertEqual(
                (0, "", ""),
                _run_codex_stop(_codex_stop_payload(fixture.project, "Main-repo status update.", session_id=sid)),
            )

        # ACTIVE attempt in linked worktree blocks when event.cwd is main and session_id matches.
        self.transition_result(
            fixture,
            self.project_action(fixture, "return-for-correction:work-a-1"),
            {"reason": "Return to active for linked-worktree session_id fallback test."},
        )
        worktree_fixture = self.terminalize_brief(worktree_fixture)
        code, stdout, stderr = _run_codex_stop(
            _codex_stop_payload(fixture.project, "Returned work-a-1 to active state.", session_id=owner_session)
        )
        self.assertEqual((0, ""), (code, stderr))
        active_decoded = msgspec.json.decode(stdout.encode("utf-8"), type=codex_hook.CodexStopOutput)
        self.assertEqual("block", active_decoded.decision)
        self.assertIn("active", active_decoded.reason)

        # Ready commit review matching refs/heads/<attempt.branch> stays silent from main checkout.
        wt_head = _commit_change(worktree_dir, "tracked.txt", "worktree-ready\n", "Commit worktree candidate")
        lease = self.native_attempt_acquire(worktree_fixture, "worker-wt-commit")
        submission = self.native_actions(worktree_fixture, "submit-review", "work-a-1", role="worker", lease=lease)
        submitted = self.transition_result(worktree_fixture, submission, {"candidate": wt_head})
        self.assertEqual("committed", submitted["status"], submitted)
        self.record_commissioned_review(worktree_fixture, wt_head, "independent-reviewer")
        self.assertEqual(
            (0, "", ""),
            _run_codex_stop(
                _codex_stop_payload(
                    fixture.project,
                    "Candidate review is ready on the linked worktree branch.",
                    session_id=owner_session,
                )
            ),
        )

        # Advancing the linked worktree branch past the reviewed commit blocks again from main checkout.
        _commit_change(worktree_dir, "tracked.txt", "worktree-follow-up\n", "Advance worktree branch")
        code, stdout, stderr = _run_codex_stop(
            _codex_stop_payload(fixture.project, "Added follow-up commit in linked worktree.", session_id=owner_session)
        )
        self.assertEqual((0, ""), (code, stderr))
        stale_decoded = msgspec.json.decode(stdout.encode("utf-8"), type=codex_hook.CodexStopOutput)
        self.assertEqual("block", stale_decoded.decision)
        self.assertIn("review", stale_decoded.reason)

    def test_ready_working_tree_routes_linear_move_to_full_review_in_both_stop_lookup_paths(self) -> None:
        fixture = self.checkpoint_fixture()
        worktree_fixture, worktree_dir = self._linked_worktree_fixture(fixture)
        self.transition_result(
            fixture,
            self.project_action(fixture, "return-for-correction:work-a-1"),
            {"reason": "Submit working-tree candidate in linked worktree."},
        )
        worktree_fixture = self.terminalize_brief(worktree_fixture)
        (worktree_dir / "tracked.txt").write_text("worktree-uncommitted-ready\n", encoding="utf-8")
        observed = fixture.call_advertised_tool(
            "pinboard_candidate_observe",
            {"project_root": str(worktree_dir), "work_root": str(fixture.work), "attempt_id": "work-a-1"},
        )
        wt_candidate = str(observed["candidate"])
        lease_wt = self.native_attempt_acquire(worktree_fixture, "worker-wt-uncommitted")
        submission_wt = self.native_actions(
            worktree_fixture, "submit-review", "work-a-1", role="worker", lease=lease_wt
        )
        submitted_wt = self.transition_result(worktree_fixture, submission_wt, {"candidate": wt_candidate})
        self.assertEqual("committed", submitted_wt["status"], submitted_wt)
        self.record_commissioned_review(worktree_fixture, wt_candidate, "independent-reviewer")
        self.assertEqual(
            (0, "", ""),
            _run_codex_stop(
                _codex_stop_payload(
                    fixture.project,
                    "Working-tree candidate in linked worktree passed independent review.",
                    session_id=fixture.brief.owner_task_id,
                )
            ),
        )
        moved = _commit_change(fixture.project, "target.txt", "target advance\n", "Advance local main")
        for checkout, session_id in ((worktree_dir, None), (fixture.project, fixture.brief.owner_task_id)):
            with self.subTest(checkout=checkout):
                result, stdout, stderr = _run_codex_stop(
                    _codex_stop_payload(checkout, "The working-tree candidate is ready.", session_id=session_id)
                )
                self.assertEqual((0, ""), (result, stderr))
                output = msgspec.json.decode(stdout.encode(), type=codex_hook.CodexStopOutput)
                self.assertIn(fixture.brief.base_revision, output.reason)
                self.assertIn(moved, output.reason)
                self.assertIn("refs/heads/main", output.reason)
                self.assertIn("advanced", output.reason)
                self.assertNotIn("return-for-correction", output.reason)
                self.assertIn("rebind-attempt from review", output.reason)
                self.assertIn("submit-review", output.reason)
                self.assertIn("fresh full candidate review", output.reason)
                self.assertNotIn("refresh-base", output.reason)
                self.assertNotIn("merge-delta", output.reason)

    def test_ready_continuing_checkpoint_reminds_both_paths_on_status_and_questions(self) -> None:
        fixture, _ = self._ready_commit_fixture(terminal=False)
        _, worktree_dir = self._linked_worktree_fixture(fixture)
        for checkout, session_id in ((worktree_dir, None), (fixture.project, fixture.brief.owner_task_id)):
            for message in (
                "Checkpoint 1 is ready.",
                "Should I accept Checkpoint 1?",
                "Waiting for your go-ahead.",
            ):
                for entry in (codex_hook.stop_main, claude_stop.stop_main):
                    with self.subTest(entry=entry.__module__, checkout=checkout, message=message):
                        payload = _codex_stop_payload(checkout, message, session_id=session_id)
                        code, stdout, stderr = _run_native_stop(entry, payload, None)
                        self.assertEqual((0, ""), (code, stderr))
                        output = msgspec.json.decode(stdout.encode(), type=codex_hook.CodexStopOutput)
                        self.assertEqual("block", output.decision)
                        self.assertIn("accept-checkpoint", output.reason)
                        self.assertIn("next declared checkpoint", output.reason)
                        capped = _codex_stop_payload(checkout, message, stop_hook_active=True, session_id=session_id)
                        self.assertEqual((0, "", ""), _run_native_stop(entry, capped, None))

    def test_ready_terminal_stop_distinguishes_linear_and_diverged_moves_and_allows_questions(self) -> None:
        for kind in ("linear", "diverged"):
            with self.subTest(kind=kind):
                fixture, _ = self._ready_commit_fixture(terminal=True)
                _, worktree_dir = self._linked_worktree_fixture(fixture)
                if kind == "linear":
                    moved = _commit_change(fixture.project, "target.txt", "target advance\n", "Advance main")
                    ref = "refs/heads/main"
                else:
                    moved = subprocess.run(
                        [
                            "git",
                            "-c",
                            "user.name=Pinboard Tests",
                            "-c",
                            "user.email=pinboard@example.invalid",
                            "commit-tree",
                            f"{fixture.brief.base_revision}^{{tree}}",
                            "-m",
                            "Diverged target",
                        ],
                        cwd=fixture.project,
                        check=True,
                        capture_output=True,
                        text=True,
                    ).stdout.strip()
                    ref = "refs/remotes/origin/main"
                    subprocess.run(
                        ["git", "update-ref", ref, moved], cwd=fixture.project, check=True, capture_output=True
                    )

                for checkout, session_id in ((worktree_dir, None), (fixture.project, fixture.brief.owner_task_id)):
                    with self.subTest(checkout=checkout):
                        payload = _codex_stop_payload(checkout, "Candidate review is ready.", session_id=session_id)
                        code, stdout, stderr = _run_codex_stop(payload)
                        self.assertEqual((0, ""), (code, stderr))
                        output = msgspec.json.decode(stdout.encode(), type=codex_hook.CodexStopOutput)
                        self.assertEqual("block", output.decision)
                        self.assertIn(f"{ref} ", output.reason)
                        self.assertIn(moved, output.reason)
                        self.assertIn("inspecting conflict hunks", output.reason)
                        self.assertIn("resolving non-ambiguous conflicts", output.reason)
                        self.assertNotIn("return-for-correction", output.reason)
                        self.assertIn("rebind-attempt from review", output.reason)
                        if kind == "linear":
                            self.assertIn("advanced", output.reason)
                            self.assertIn("clean resulting commit", output.reason)
                            self.assertIn("refresh-base", output.reason)
                            self.assertIn("merge-delta", output.reason)
                        else:
                            self.assertIn("diverged", output.reason)
                            self.assertNotIn("refresh-base", output.reason)
                        for message in (
                            "Which behavior should this conflict keep?",
                            "Waiting for your decision on the hunks.",
                        ):
                            question = _codex_stop_payload(checkout, message, session_id=session_id)
                            self.assertEqual((0, "", ""), _run_codex_stop(question))
