"""Verify the mechanical consolidation gate on repeated returns and correction prompt injection."""

import hashlib
import json
import subprocess
import unittest
from pathlib import Path

import msgspec

from pinboard.adapters import review_operations, review_prompts
from pinboard.adapters.dispatch_operations import (
    CorrectionDispatch,
    CurrentCandidateCorrectionDispatch,
    DispatchErrorCode,
    DispatchFailure,
    OrdinaryDispatch,
    _render_dispatch_prompt,
)
from pinboard.adapters.sqlite.store import SQLiteWorkStore
from pinboard.application import (
    action_models,
    checkpoint_packages,
    diff_shape,
    ports,
    queries,
    query_models,
    stored_state,
    work_brief_models,
)
from pinboard.application.dispatch_models import (
    FRESH_CONTEXT_REQUIRED,
    DispatchEnvironment,
    DispatchPermission,
)
from pinboard.application.work_briefs import canonical_work_brief_bytes
from pinboard.domain import decision_models, history, work_models
from pinboard.domain.errors import DecisionFailure, DecisionFailureCode
from pinboard.domain.identifiers import ActionId, AttemptId, HistoryId, HistorySubjectId, HostId, ReviewId, TaskId
from pinboard.mcp import contracts, read_operations, server
from pinboard.mcp import execution as mcp_execution
from tests import test_correction_source_review
from tests.checkpoint_support import CheckpointPackageSupport
from tests.support import SQLITE_NOW, JsonObject
from tests.work_brief_support import ready_review


def _hunks(path: str, count: int) -> bytes:
    header = f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"
    body = "".join(f"@@ -{index} +{index} @@\n-old\n+new\n" for index in range(1, count * 5, 5))
    return (header + body).encode()


def _receipt(
    input_schema: str,
    input_payload: bytes,
    outcome_payload: bytes,
    attempt_id: str = "work-a-1",
) -> stored_state.StoredTransitionReceipt:
    return stored_state.StoredTransitionReceipt(
        HistoryId(10),
        10,
        ActionId(f"return-for-correction:{attempt_id}"),
        decision_models.ActionKind.RETURN_FOR_CORRECTION,
        HistorySubjectId(attempt_id),
        None,
        decision_models.AuthorizationKind.PROJECT,
        TaskId("owner"),
        HostId("host-a"),
        input_schema,
        work_models.CanonicalJson(input_payload),
        "transition-receipt/v1",
        work_models.CanonicalJson(outcome_payload),
        SQLITE_NOW,
    )


def _return_outcome(reason: str, candidate: str = "candidate-1") -> bytes:
    return msgspec.json.encode(
        history.TransitionReceiptOutcome(
            outcome="return-for-correction",
            candidate=candidate,
            evidence=reason,
            checkpoint=None,
        ),
        order="sorted",
    )


def _test_environment(project: Path, branch: str, base_revision: str) -> DispatchEnvironment:
    return DispatchEnvironment(
        schema="pinboard-dispatch/v2",
        runtime="codex",
        background=False,
        checkout=str(project),
        branch=branch,
        starting_revision=base_revision,
        host_id=HostId("local"),
        fresh_context=FRESH_CONTEXT_REQUIRED,
        lease_ttl_seconds=3600,
        permissions=(
            DispatchPermission.REPOSITORY_READ,
            DispatchPermission.REPOSITORY_WRITE,
        ),
    )


class ReturnConsolidationGateTest(CheckpointPackageSupport):
    def test_shared_diff_shape_formatter_matches_review_packet_for_quiet_elevated_and_delta(self) -> None:
        base_diff = _hunks("pkg/a.py", 1)
        quiet = diff_shape.analyze_diff(base_diff, (), 1, prior_submission_diffs=None, returned_diff=None).summary
        self.assertIsInstance(quiet.signal, diff_shape.DiffShapeQuiet)
        self.assertEqual(
            diff_shape.format_diff_shape_summary(quiet),
            review_prompts.diff_shape_prompt(quiet, correction_round=False),
        )

        fanout_diff = b"".join(_hunks(f"pkg/f{i}.py", 1) for i in range(5)) + _hunks("pkg/hot.py", 8)
        elevated = diff_shape.analyze_diff(
            fanout_diff,
            (b"pkg/hot.py", b"pkg/hot.py", b"pkg/hot.py"),
            2,
            prior_submission_diffs=None,
            returned_diff=None,
        ).summary
        assert isinstance(elevated.signal, diff_shape.DiffShapeElevated)
        self.assertIn(diff_shape.DiffShapeTrigger.REPEATED_CORRECTION_RETURNS, elevated.signal.triggers)
        formatted = diff_shape.format_diff_shape_summary(elevated)
        self.assertIn("repeated-correction-returns", formatted)
        self.assertIn("same-directory-fanout", formatted)
        self.assertIn("file-hunk-scatter", formatted)
        self.assertIn("commit-retouch-churn", formatted)
        self.assertIn("'pkg/hot.py' was touched in 3 commits", formatted)
        review_prompt = review_prompts.diff_shape_prompt(elevated, correction_round=True)
        self.assertTrue(review_prompt.startswith(formatted))
        self.assertIn("Next-Sibling Memory-Site Check:", review_prompt)

        delta_diff = base_diff.replace(b"+new\n", b"+updated\n") + _hunks("pkg/b.py", 1)
        delta_summary = diff_shape.analyze_diff(
            delta_diff,
            None,
            1,
            prior_submission_diffs=(base_diff,),
            returned_diff=base_diff,
        ).summary
        assert isinstance(delta_summary.signal, diff_shape.DiffShapeElevated)
        self.assertNotIn(diff_shape.DiffShapeTrigger.REPEATED_CORRECTION_RETURNS, delta_summary.signal.triggers)
        delta_formatted = diff_shape.format_diff_shape_summary(delta_summary)
        self.assertIn("correction-delta-expansion", delta_formatted)
        self.assertIn("Correction delta", delta_formatted)
        self.assertIn("submission touches count path appearances", delta_formatted)
        self.assertTrue(
            review_prompts.diff_shape_prompt(delta_summary, correction_round=True).startswith(delta_formatted)
        )

    def test_reason_input_payload_remains_unchanged_and_rejects_consolidation_decision(self) -> None:
        self.assertIs(
            action_models.ReturnForCorrectionInputPayload,
            action_models.action_input_model(decision_models.ActionKind.RETURN_FOR_CORRECTION),
        )
        with self.assertRaises(msgspec.ValidationError):
            msgspec.json.decode(
                b'{"reason":"fix","consolidation_decision":{"kind":"patch-forward","reason":"one-off"}}',
                type=action_models.ReasonInputPayload,
                strict=True,
            )
        decoded = msgspec.json.decode(
            b'{"reason":"fix","consolidation_decision":{"kind":"patch-forward","reason":"one-off"}}',
            type=action_models.ReturnForCorrectionInputPayload,
            strict=True,
        )
        self.assertEqual(action_models.PatchForwardJustified("one-off"), decoded.consolidation_decision)

    def test_return_receipt_v2_rejects_noncanonical_unknown_and_empty_fields(self) -> None:
        valid_consolidate = action_models.ReturnForCorrectionReceiptV2(
            "pinboard-return-for-correction/v2",
            "Collapse duplicate parsers.",
            action_models.ConsolidateSeam("parse_entry", "src/parser.py"),
        )
        canonical_bytes = msgspec.json.encode(valid_consolidate, order="sorted")
        decoded = checkpoint_packages.decode_correction_receipt(
            _receipt(
                "pinboard-return-for-correction/v2",
                canonical_bytes,
                _return_outcome("Collapse duplicate parsers."),
            ),
            "work-a-1",
        )
        assert isinstance(decoded, checkpoint_packages.DecodedCorrectionReceipt)
        self.assertEqual(
            work_models.ConsolidateSeam("parse_entry", "src/parser.py"),
            decoded.consolidation_decision,
        )
        outcome = checkpoint_packages.decode_correction_outcome(
            _receipt(
                "pinboard-return-for-correction/v2",
                canonical_bytes,
                _return_outcome("Collapse duplicate parsers."),
            ),
            "work-a-1",
        )
        assert not isinstance(outcome, DecisionFailure)
        self.assertEqual("Collapse duplicate parsers.", outcome.evidence)

        invalid_cases = (
            (
                "noncanonical-order",
                b'{"schema":"pinboard-return-for-correction/v2","reason":"r","consolidation_decision":{"kind":"patch-forward","reason":"x"}}',
                _return_outcome("r"),
            ),
            (
                "unknown-top-field",
                b'{"consolidation_decision":{"kind":"patch-forward","reason":"x"},"extra":1,"reason":"r","schema":"pinboard-return-for-correction/v2"}',
                _return_outcome("r"),
            ),
            (
                "unknown-decision-field",
                b'{"consolidation_decision":{"extra":1,"kind":"patch-forward","reason":"x"},"reason":"r","schema":"pinboard-return-for-correction/v2"}',
                _return_outcome("r"),
            ),
            (
                "empty-seam",
                b'{"consolidation_decision":{"kind":"consolidate","seam":"","target_owner":"owner.py"},"reason":"r","schema":"pinboard-return-for-correction/v2"}',
                _return_outcome("r"),
            ),
            (
                "empty-target-owner",
                b'{"consolidation_decision":{"kind":"consolidate","seam":"s","target_owner":""},"reason":"r","schema":"pinboard-return-for-correction/v2"}',
                _return_outcome("r"),
            ),
            (
                "empty-patch-forward-reason",
                b'{"consolidation_decision":{"kind":"patch-forward","reason":""},"reason":"r","schema":"pinboard-return-for-correction/v2"}',
                _return_outcome("r"),
            ),
            (
                "reason-mismatch",
                canonical_bytes,
                _return_outcome("Different reason."),
            ),
        )
        for label, payload, outcome_bytes in invalid_cases:
            with self.subTest(label=label):
                receipt = _receipt("pinboard-return-for-correction/v2", payload, outcome_bytes)
                self.assertIsInstance(
                    checkpoint_packages.decode_correction_receipt(receipt, "work-a-1"),
                    DecisionFailure,
                )
                consumed = query_models.ConsumedTransitionReceipt(
                    receipt.history_id,
                    receipt.project_revision,
                    receipt.action_id,
                    receipt.action_kind,
                    receipt.subject_id,
                    receipt.artifact_ref_id,
                    receipt.authorization,
                    receipt.actor_task_id,
                    receipt.actor_host_id,
                    receipt.input_schema,
                    bytes(receipt.input_payload).decode(),
                    receipt.outcome_schema,
                    bytes(receipt.outcome_payload).decode(),
                    receipt.committed_at,
                )
                self.assertIsInstance(
                    queries._decode_return(AttemptId("work-a-1"), consumed),
                    query_models.DamagedTransitionReceipt,
                )

    def test_mcp_return_transition_and_return_receipt_evidence_matrix(self) -> None:
        self.assertFalse(hasattr(contracts.ReturnReceiptEvidence, "__post_init__"))
        base = {
            "request": {
                "role": "project",
                "project_root": "/tmp/project",
                "work_root": "/tmp/project/.pinboard",
                "receipt": {
                    "action_id": {"kind": "return-for-correction", "subject": "work-a-1"},
                    "subject_revision": "5",
                },
                "actor_task_id": "owner-1",
                "actor_host_id": "host-a",
            }
        }
        accepted_payloads: tuple[JsonObject, ...] = (
            {"reason": "First return."},
            {"reason": "First return.", "consolidation_decision": None},
            {
                "reason": "Second return.",
                "consolidation_decision": {"kind": "consolidate", "seam": "shared_seam", "target_owner": "owner.py"},
            },
            {
                "reason": "Second return.",
                "consolidation_decision": {"kind": "patch-forward", "reason": "Unrelated typo."},
            },
        )
        for payload in accepted_payloads:
            with self.subTest(payload=payload):
                raw_json = json.dumps({**base, "request": {**base["request"], "payload": payload}})
                raw: dict[str, contracts.JsonValue] = msgspec.json.decode(raw_json)
                decoded = contracts.decode_transition_request(raw)
                self.assertEqual("return-for-correction", decoded.receipt.action_id.kind)

        rejected_payloads: tuple[JsonObject, ...] = (
            {"reason": "x", "extra": True},
            {"reason": "x", "consolidation_decision": {"kind": "consolidate", "seam": "", "target_owner": "a.py"}},
            {"reason": "x", "consolidation_decision": {"kind": "consolidate", "seam": "s", "target_owner": ""}},
            {"reason": "x", "consolidation_decision": {"kind": "patch-forward", "reason": ""}},
            {"reason": "x", "consolidation_decision": {"kind": "unknown", "reason": "y"}},
        )
        for payload in rejected_payloads:
            with self.subTest(rejected=payload):
                raw_json = json.dumps({**base, "request": {**base["request"], "payload": payload}})
                raw = msgspec.json.decode(raw_json)
                with self.assertRaises(msgspec.ValidationError):
                    contracts.decode_transition_request(raw)

        for schema, input_json in (
            ("return-for-correction/v1", '{"reason":"r"}'),
            (
                "pinboard-return-for-correction/v2",
                '{"consolidation_decision":{"kind":"patch-forward","reason":"one-off"},"reason":"r","schema":"pinboard-return-for-correction/v2"}',
            ),
        ):
            with self.subTest(schema=schema):
                evidence = contracts.ReturnReceiptEvidence(
                    1,
                    2,
                    "return-for-correction:work-a-1",
                    "return-for-correction",
                    "work-a-1",
                    None,
                    "project",
                    schema,
                    input_json,
                    "transition-receipt/v1",
                    _return_outcome("r").decode(),
                    "owner",
                    "host-a",
                    SQLITE_NOW.isoformat(),
                )
                round_tripped = msgspec.json.decode(
                    msgspec.json.encode(evidence),
                    type=contracts.ReturnReceiptEvidence,
                    strict=True,
                )
                self.assertEqual(schema, round_tripped.input_schema)

    def _return_context_schema(self, project: Path, work: Path, attempt_id: AttemptId, history_id: HistoryId) -> str:
        result = read_operations._read_return_context(
            {
                "project_root": str(project),
                "work_root": str(work),
                "attempt_id": str(attempt_id),
                "selection": {"kind": "historical", "return_history_id": int(history_id)},
            },
            mcp_execution.CancellationToken(),
        )
        content = mcp_execution.wire_content(result.record)
        self.assertEqual("ready", content["status"], content)
        return str(self.json_object(self.json_object(content["context"])["return_receipt"])["input_schema"])

    def test_end_to_end_return_gate_persistence_reload_and_missing_snapshot(self) -> None:
        fixture = self.checkpoint_fixture()
        attempt_id = AttemptId(fixture.brief.attempt_id)

        # Return #1 with NO consolidation_decision succeeds and writes v1.
        return_1 = self.transition_result(
            fixture,
            self.project_action(fixture, f"return-for-correction:{attempt_id}"),
            {"reason": "Return 1 without decision."},
        )
        self.assertEqual("committed", return_1["status"], return_1)
        reloaded_1 = SQLiteWorkStore(fixture.work / "state.sqlite3")
        latest_1 = reloaded_1.validated_snapshot().transition_receipts[-1]
        self.assertEqual("return-for-correction/v1", latest_1.input_schema)
        active_context_1 = reloaded_1.read_diff_shape_context(attempt_id, latest_1.history_id)
        assert active_context_1 is not None
        self.assertEqual(1, active_context_1.correction_return_count)
        self.assertIsNotNone(active_context_1.candidate_snapshot)
        self.assertEqual(
            "return-for-correction/v1",
            self._return_context_schema(fixture.project, fixture.work, attempt_id, latest_1.history_id),
        )

        # Create same-directory fanout (5+ tracked files) and resubmit for round #2.
        for index in range(6):
            (fixture.project / f"churn_{index}.txt").write_text(f"v2-{index}\n", encoding="utf-8")
        subprocess.run(
            ["git", "add", "--", *(f"churn_{index}.txt" for index in range(6))],
            cwd=fixture.project,
            check=True,
        )
        self.submit_review(fixture, "round-2", "worker-2")
        before_reject = SQLiteWorkStore(fixture.work / "state.sqlite3").validated_snapshot()
        return_action_2 = self.project_action(fixture, f"return-for-correction:{attempt_id}")

        # Return #2 WITHOUT consolidation_decision fails TRANSITION_INPUT_INVALID without mutating state or authority.
        rejected = self.transition_result(fixture, return_action_2, {"reason": "Return 2 missing decision."})
        self.assertEqual("rejected", rejected["status"], rejected)
        self.assertEqual(DecisionFailureCode.TRANSITION_INPUT_INVALID.value, rejected["code"])
        message = str(rejected["message"])
        for token in ("repeated-correction-returns", "same-directory-fanout", "consolidation_decision"):
            self.assertIn(token, message)
        after_reject = SQLiteWorkStore(fixture.work / "state.sqlite3").validated_snapshot()
        self.assertEqual(before_reject.lifecycle.project.revision, after_reject.lifecycle.project.revision)
        self.assertEqual(work_models.AttemptState.REVIEW, after_reject.lifecycle.attempts[0].state)
        self.assertEqual(
            before_reject.authority.attempt_counters[0].generation_high_water,
            after_reject.authority.attempt_counters[0].generation_high_water,
        )

        # Return #2 WITH ConsolidateSeam succeeds and writes canonical v2.
        return_2 = self.transition_result(
            fixture,
            return_action_2,
            {
                "reason": "Collapse fanout into one helper.",
                "consolidation_decision": {
                    "kind": "consolidate",
                    "seam": "write_churn_entries",
                    "target_owner": "src/churn.py",
                },
            },
        )
        self.assertEqual("committed", return_2["status"], return_2)
        reloaded_2 = SQLiteWorkStore(fixture.work / "state.sqlite3")
        latest_2 = reloaded_2.validated_snapshot().transition_receipts[-1]
        self.assertEqual("pinboard-return-for-correction/v2", latest_2.input_schema)
        decoded_2 = checkpoint_packages.decode_correction_receipt(latest_2, str(attempt_id))
        assert isinstance(decoded_2, checkpoint_packages.DecodedCorrectionReceipt)
        self.assertEqual(
            work_models.ConsolidateSeam("write_churn_entries", "src/churn.py"),
            decoded_2.consolidation_decision,
        )
        active_context_2 = reloaded_2.read_diff_shape_context(attempt_id, latest_2.history_id)
        assert active_context_2 is not None
        self.assertEqual(2, active_context_2.correction_return_count)
        active_summary_2 = review_operations.analyze_diff_shape_context(
            fixture.project, fixture.work, active_context_2, projected_return_increment=0
        )
        assert isinstance(active_summary_2.signal, diff_shape.DiffShapeElevated)
        self.assertIn(diff_shape.DiffShapeTrigger.SAME_DIRECTORY_FANOUT, active_summary_2.signal.triggers)
        self.assertIn(diff_shape.DiffShapeTrigger.REPEATED_CORRECTION_RETURNS, active_summary_2.signal.triggers)
        self.assertEqual(
            "pinboard-return-for-correction/v2",
            self._return_context_schema(fixture.project, fixture.work, attempt_id, latest_2.history_id),
        )

        # Round #3 WITH PatchForwardJustified succeeds and persists v2.
        self.submit_review(fixture, "round-3", "worker-3")
        return_3 = self.transition_result(
            fixture,
            self.project_action(fixture, f"return-for-correction:{attempt_id}"),
            {
                "reason": "One-off doc typo.",
                "consolidation_decision": {
                    "kind": "patch-forward",
                    "reason": "No shared seam with prior parser fix.",
                },
            },
        )
        self.assertEqual("committed", return_3["status"], return_3)
        latest_3 = SQLiteWorkStore(fixture.work / "state.sqlite3").validated_snapshot().transition_receipts[-1]
        self.assertEqual("pinboard-return-for-correction/v2", latest_3.input_schema)
        decoded_3 = checkpoint_packages.decode_correction_receipt(latest_3, str(attempt_id))
        assert isinstance(decoded_3, checkpoint_packages.DecodedCorrectionReceipt)
        self.assertEqual(
            work_models.PatchForwardJustified("No shared seam with prior parser fix."),
            decoded_3.consolidation_decision,
        )

    def test_missing_snapshot_evidence_still_gates_return_2(self) -> None:
        fixture = self.checkpoint_fixture()
        missing_snapshot_context = ports.DiffShapeContextFacts(None, None, None, 1)
        missing_summary = review_operations.analyze_diff_shape_context(
            fixture.project, fixture.work, missing_snapshot_context, projected_return_increment=1
        )
        assert isinstance(missing_summary.signal, diff_shape.DiffShapeElevated)
        self.assertIn(diff_shape.DiffShapeTrigger.REPEATED_CORRECTION_RETURNS, missing_summary.signal.triggers)
        self.assertIn("retouch history unavailable", diff_shape.format_diff_shape_summary(missing_summary))

    def test_return_1_with_optional_consolidation_decision_writes_v2(self) -> None:
        fixture = self.checkpoint_fixture()
        attempt_id = AttemptId(fixture.brief.attempt_id)
        returned = self.transition_result(
            fixture,
            self.project_action(fixture, f"return-for-correction:{attempt_id}"),
            {
                "reason": "Consolidate early.",
                "consolidation_decision": {
                    "kind": "consolidate",
                    "seam": "shared_helper",
                    "target_owner": "src/helper.py",
                },
            },
        )
        self.assertEqual("committed", returned["status"], returned)
        latest = SQLiteWorkStore(fixture.work / "state.sqlite3").validated_snapshot().transition_receipts[-1]
        self.assertEqual("pinboard-return-for-correction/v2", latest.input_schema)

    def test_correction_dispatch_prompt_injects_hotspots_and_consolidation_mandate(self) -> None:
        fixture = self.active_fixture()
        brief = fixture.brief
        brief_bytes = canonical_work_brief_bytes(brief)
        reference = SQLiteWorkStore(fixture.work / "state.sqlite3").validated_snapshot().artifact_references[0]
        review_bytes = ready_review(brief)
        environment = _test_environment(fixture.project, brief.branch, brief.base_revision)
        summary = diff_shape.analyze_diff(
            b"".join(_hunks(f"pkg/f{i}.py", 1) for i in range(5)),
            (b"pkg/f0.py", b"pkg/f0.py", b"pkg/f0.py"),
            2,
            prior_submission_diffs=None,
            returned_diff=None,
        ).summary
        source_review = work_brief_models.LocalCorrectionSourceReview(
            "pinboard-local-correction-source-review/v1",
            hashlib.sha256(brief_bytes).hexdigest(),
            "independent-reviewer",
            work_brief_models.PortableArtifactIdentity(
                "candidate", "evidence", "k", 1, "artifacts/evidence/k/1.json", "a" * 64, 10
            ),
            action_models.ReasonInputPayload("Fix the repeated hotspot."),
            "Assessed the returned candidate.",
        )

        ordinary = _render_dispatch_prompt(
            brief,
            brief,
            brief_bytes,
            fixture.work,
            fixture.work / reference.selector,
            brief.checkpoint.checkpoint_id,
            environment,
            review_bytes,
            None,
            OrdinaryDispatch(),
            requires_brief_review=False,
            current_amendments=(),
            diff_shape_summary=None,
            consolidation_decision=None,
            early=None,
        )
        assert isinstance(ordinary, str)
        self.assertNotIn("Correction context:", ordinary)
        self.assertNotIn("Consolidation decision", ordinary)

        v1_prompt = _render_dispatch_prompt(
            brief,
            brief,
            brief_bytes,
            fixture.work,
            fixture.work / reference.selector,
            brief.checkpoint.checkpoint_id,
            environment,
            None,
            None,
            CorrectionDispatch(source_review, ReviewId("rev-1"), HistoryId(7)),
            requires_brief_review=False,
            current_amendments=(),
            diff_shape_summary=summary,
            consolidation_decision=None,
            early=None,
        )
        assert isinstance(v1_prompt, str)
        self.assertIn(
            "Elevated diff shape (same-directory-fanout, commit-retouch-churn, repeated-correction-returns)",
            v1_prompt,
        )
        self.assertNotIn("Consolidation decision", v1_prompt)

        consolidate_prompt = _render_dispatch_prompt(
            brief,
            brief,
            brief_bytes,
            fixture.work,
            fixture.work / reference.selector,
            brief.checkpoint.checkpoint_id,
            environment,
            None,
            None,
            CorrectionDispatch(source_review, ReviewId("rev-2"), HistoryId(8)),
            requires_brief_review=False,
            current_amendments=(),
            diff_shape_summary=summary,
            consolidation_decision=work_models.ConsolidateSeam("parse_row", "src/parser.py"),
            early=None,
        )
        assert isinstance(consolidate_prompt, str)
        self.assertIn("Elevated diff shape", consolidate_prompt)
        self.assertIn(
            'Consolidation decision (consolidate): seam="parse_row", target_owner="src/parser.py"',
            consolidate_prompt,
        )

        binding = work_brief_models.CorrectionCandidateBinding("working-tree-state:" + "b" * 64, ())
        patch_forward_prompt = _render_dispatch_prompt(
            brief,
            brief,
            brief_bytes,
            fixture.work,
            fixture.work / reference.selector,
            brief.checkpoint.checkpoint_id,
            environment,
            None,
            None,
            CurrentCandidateCorrectionDispatch(source_review, ReviewId("rev-3"), HistoryId(9), binding),
            requires_brief_review=False,
            current_amendments=(),
            diff_shape_summary=None,
            consolidation_decision=work_models.PatchForwardJustified("Two unrelated formatting fixes."),
            early=None,
        )
        assert isinstance(patch_forward_prompt, str)
        self.assertIn("Diff shape: retouch history unavailable.", patch_forward_prompt)
        self.assertIn(
            'Consolidation decision (patch-forward): reason="Two unrelated formatting fixes."',
            patch_forward_prompt,
        )

        tampered = _render_dispatch_prompt(
            brief,
            brief,
            brief_bytes,
            fixture.work,
            fixture.work / reference.selector,
            brief.checkpoint.checkpoint_id,
            environment,
            None,
            (consolidate_prompt + "extra").encode(),
            CorrectionDispatch(source_review, ReviewId("rev-2"), HistoryId(8)),
            requires_brief_review=False,
            current_amendments=(),
            diff_shape_summary=summary,
            consolidation_decision=work_models.ConsolidateSeam("parse_row", "src/parser.py"),
            early=None,
        )
        self.assertIsInstance(tampered, DispatchFailure)
        assert isinstance(tampered, DispatchFailure)
        self.assertEqual(DispatchErrorCode.DISPATCH_PROMPT_NOT_CANONICAL, tampered.code)


class ConsolidationDispatchEndToEndTest(unittest.TestCase):
    def test_v2_consolidation_mandate_and_diff_shape_reach_dispatched_prompt(self) -> None:
        support = test_correction_source_review.CorrectionSourceReviewTest()
        try:
            support.fixed_native_time()
            fixture = support.correction_fixture()
            _, choice = support.submit_and_return(fixture, "v2-mandate", committed=True, reason="Collapse hotspot.")
            dispatched = fixture.call_advertised_tool(
                server.DISPATCH_TOOL,
                {"project_root": str(fixture.project), "work_root": str(fixture.work), "dispatch": choice},
            )
            self.assertEqual("ready", dispatched["status"], dispatched)
            prompt_reference = support.json_object(dispatched["prompt_reference"])
            prompt = (fixture.work / str(prompt_reference["selector"])).read_text(encoding="utf-8")
            self.assertIn(
                'Consolidation decision (patch-forward): reason="v2-mandate"',
                prompt,
            )
            self.assertIn("Elevated diff shape (repeated-correction-returns)", prompt)
            self.assertIn("Correction delta", prompt)
        finally:
            support.doCleanups()
