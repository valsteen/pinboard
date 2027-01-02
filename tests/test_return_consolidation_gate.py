"""Verify the mechanical consolidation gate on repeated returns and correction prompt injection."""

import hashlib
import json
import sqlite3
import subprocess
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from typing import Literal
from unittest.mock import patch

import msgspec

from pinboard import hook_reminders, stop_hook
from pinboard.adapters import lifecycle_operations, review_diff_shape, review_prompts, review_status
from pinboard.adapters.artifact_repository import ArtifactRepository
from pinboard.adapters.dispatch_operations import (
    CorrectionDispatch,
    CurrentCandidateCorrectionDispatch,
    DispatchErrorCode,
    DispatchFailure,
    OrdinaryDispatch,
    _render_dispatch_prompt,
)
from pinboard.adapters.files import file_io, views
from pinboard.adapters.sqlite import store as sqlite_store
from pinboard.adapters.sqlite.errors import StorageError
from pinboard.adapters.sqlite.models import OpenMode
from pinboard.adapters.sqlite.store import SQLiteWorkStore
from pinboard.application import (
    action_models,
    brief_review_lineage,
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
from pinboard.domain.errors import DecisionFailure, DecisionFailureCode, DecisionResult
from pinboard.domain.identifiers import (
    ActionId,
    AttemptId,
    HistoryId,
    HistorySubjectId,
    HostId,
    ReviewId,
    TaskId,
    WorkItemId,
)
from pinboard.mcp import contracts, host_profiles, read_operations, server
from pinboard.mcp import execution as mcp_execution
from tests import test_correction_source_review
from tests.artifact_support import read_artifact_bytes, replace_artifact_payload
from tests.checkpoint_support import CheckpointFixture, CheckpointPackageSupport
from tests.sqlite_support import (
    inspect_project_export_state,
    inspect_state,
)
from tests.support import SQLITE_NOW, JsonObject, complete_sqlite_state
from tests.work_brief_support import ready_review


class _ReleasedProposedReturn(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """The proposed preview reader released at 7519ae37."""

    schema: Literal["pinboard-proposed-return-context/v1"]
    status: Literal["ready"]
    attempt_id: contracts.PathComponent
    subject_revision: contracts.NonEmptyText
    candidate: contracts.NonEmptyText
    requires_human_continue: bool
    observed: tuple[contracts.FailureObservation, ...]
    state_changed: Literal[False]
    effect: Literal["unchanged"]
    retry: Literal["safe-to-repeat"]
    changed_surfaces: tuple[()]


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

    def test_only_initial_review_rounds_carry_the_seam_sweep(self) -> None:
        fixture, package_history_id, correction_history_id = self.review_job_fixture()
        package: JsonObject = {"checkpoint_history_id": package_history_id}
        correction: JsonObject = {"correction_history_id": correction_history_id}
        cases: tuple[tuple[JsonObject, bool], ...] = (
            ({"kind": "initial"}, True),
            ({"kind": "package-initial", **package}, True),
            ({"kind": "correction", **correction}, False),
            ({"kind": "package-correction", **package, **correction}, False),
        )
        for review, carries_sweep in cases:
            with self.subTest(kind=review["kind"]):
                job = self.review_result(fixture, review)
                self.assertEqual("ready", job["status"], job)
                reference = self.json_object(job["prompt_reference"])
                prompt = read_artifact_bytes(fixture.work, str(reference["selector"])).decode("utf-8")
                self.assertEqual(int(carries_sweep), prompt.count(review_prompts.INITIAL_SEAM_SWEEP))
                self.assertEqual(carries_sweep, "First-Round Seam Sweep" in prompt)
                self.assertNotIn("First-Round Seam Sweep", str(job["return_contract"]))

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
        with self.assertRaises(msgspec.ValidationError):
            msgspec.json.decode(
                b'{"reason":"fix","human_continue":null}', type=action_models.ReasonInputPayload, strict=True
            )
        decoded = msgspec.json.decode(
            b'{"reason":"fix","consolidation_decision":{"kind":"patch-forward","reason":"one-off"}}',
            type=action_models.ReturnForCorrectionInputPayload,
            strict=True,
        )
        self.assertEqual(action_models.PatchForwardJustified("one-off"), decoded.consolidation_decision)

    def test_return_receipt_v2_rejects_noncanonical_unknown_and_empty_fields(self) -> None:
        canonical_bytes = (
            b'{"consolidation_decision":{"kind":"consolidate","seam":"parse_entry","target_owner":"src/parser.py"},'
            b'"reason":"Collapse duplicate parsers.","schema":"pinboard-return-for-correction/v2"}'
        )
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
            {
                "reason": "Approved return.",
                "human_continue": {
                    "attempt_id": "work-a-1",
                    "subject_revision": "5",
                    "candidate": "candidate-1",
                    "human_decision": "Continue this return.",
                },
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
            {"reason": "x", "human_continue": {"human_decision": "Continue."}},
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
            (
                "pinboard-return-for-correction/v3",
                '{"consolidation_decision":null,"human_continue":{"attempt_id":"work-a-1","candidate":"candidate-1","human_decision":"Continue.","subject_revision":"1"},"reason":"r","schema":"pinboard-return-for-correction/v3"}',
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
        fixture = self.checkpoint_fixture(base_files=(("docs.txt", "original\n"),))
        attempt_id = AttemptId(fixture.brief.attempt_id)

        # Return #1 with NO consolidation_decision succeeds and writes v1.
        return_1 = self.transition_result(
            fixture,
            self.project_action(fixture, f"return-for-correction:{attempt_id}"),
            {"reason": "Return 1 without decision."},
        )
        self.assertEqual("committed", return_1["status"], return_1)
        reloaded_1 = SQLiteWorkStore(fixture.work / "state.sqlite3")
        latest_1 = inspect_state(reloaded_1).transition_receipts[-1]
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
        return_action_2 = self.project_action(fixture, f"return-for-correction:{attempt_id}")

        # Return #2 WITHOUT consolidation_decision fails TRANSITION_INPUT_INVALID without mutating state or authority.
        rejected = self._assert_return_rejected(fixture, return_action_2, {"reason": "Return 2 missing decision."})
        message = str(rejected["message"])
        for token in ("repeated-correction-returns", "same-directory-fanout", "consolidation_decision"):
            self.assertIn(token, message)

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
        latest_2 = inspect_state(reloaded_2).transition_receipts[-1]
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
        active_summary_2 = review_diff_shape.analyze_diff_shape_context(
            fixture.project,
            ArtifactRepository(file_io.resolve_durable_roots(fixture.project, fixture.work)).read,
            active_context_2,
            projected_return_increment=0,
        )
        assert isinstance(active_summary_2.signal, diff_shape.DiffShapeElevated)
        self.assertIn(diff_shape.DiffShapeTrigger.SAME_DIRECTORY_FANOUT, active_summary_2.signal.triggers)
        self.assertIn(diff_shape.DiffShapeTrigger.REPEATED_CORRECTION_RETURNS, active_summary_2.signal.triggers)
        self.assertEqual(
            "pinboard-return-for-correction/v2",
            self._return_context_schema(fixture.project, fixture.work, attempt_id, latest_2.history_id),
        )

        # Round #3 WITH PatchForwardJustified succeeds and persists v2.
        (fixture.project / "docs.txt").write_text("independent third repair\n", encoding="utf-8")
        self.submit_review(fixture, "round-2", "worker-3")
        action_3 = self.project_action(fixture, f"return-for-correction:{attempt_id}")
        return_3 = self.transition_result(
            fixture,
            action_3,
            {
                "reason": "One-off doc typo.",
                "consolidation_decision": {
                    "kind": "patch-forward",
                    "reason": "No shared seam with prior parser fix.",
                },
            },
        )
        self.assertEqual("committed", return_3["status"], return_3)
        latest_3 = inspect_state(SQLiteWorkStore(fixture.work / "state.sqlite3")).transition_receipts[-1]
        self.assertEqual("pinboard-return-for-correction/v2", latest_3.input_schema)
        decoded_3 = checkpoint_packages.decode_correction_receipt(latest_3, str(attempt_id))
        assert isinstance(decoded_3, checkpoint_packages.DecodedCorrectionReceipt)
        self.assertEqual(
            work_models.PatchForwardJustified("No shared seam with prior parser fix."),
            decoded_3.consolidation_decision,
        )

    def test_fourth_return_requires_fresh_approval_with_dispersed_or_unavailable_path_evidence(self) -> None:
        fixture = self.checkpoint_fixture(base_files=(("a.txt", "a\n"), ("b.txt", "b\n"), ("c.txt", "c\n")))
        attempt_id = AttemptId(fixture.brief.attempt_id)
        candidate_3, action_3, second_snapshot = self._prepare_dispersed_returns(fixture)
        (fixture.project / "c.txt").write_text("fourth\n", encoding="utf-8")
        candidate_4 = self.submit_review(fixture, "candidate", "dispersed-4")
        action_4 = self.project_action(fixture, f"return-for-correction:{attempt_id}")
        payload: JsonObject = {
            "reason": "Repair a separate documentation issue.",
            "consolidation_decision": {"kind": "patch-forward", "reason": "Independent correction."},
        }
        rejected_4 = self._assert_return_rejected(fixture, action_4, payload)
        self.assertIn("checkpoint ceiling starts at return #4", str(rejected_4["message"]))
        self.assertNotIn("both correction comparisons", str(rejected_4["message"]))
        self.assertEqual(["checkpoint-ceiling"], self._fact_values(rejected_4, "escalation_trigger"))
        replace_artifact_payload(fixture.work, second_snapshot.relative_to(fixture.work).as_posix(), None)
        self.assertIn("checkpoint ceiling", str(self._assert_return_rejected(fixture, action_4, payload)["message"]))

        words = "Continue this return using the separate repair.\n"
        approval = self.correction_approval(fixture, action_4, candidate_4, words)
        prior = self.correction_approval(fixture, action_3, candidate_3, words)
        for stale in (prior, {**approval, "subject_revision": prior["subject_revision"]}):
            rejected = self._assert_return_rejected(fixture, action_4, {**payload, "human_continue": stale})
            self.assertIn("must match", str(rejected["message"]))
        no_consolidation: JsonObject = {"reason": payload["reason"], "human_continue": approval}
        self.assertIn(
            "require an explicit consolidation_decision",
            str(self._assert_return_rejected(fixture, action_4, no_consolidation)["message"]),
        )
        before_approval = inspect_state(fixture.store)
        accepted = self.transition_result(fixture, action_4, {**payload, "human_continue": approval})
        self.assertEqual("committed", accepted["status"], accepted)
        reloaded = SQLiteWorkStore(fixture.work / "state.sqlite3")
        after_approval = inspect_state(reloaded)
        self.assertEqual(work_models.AttemptState.ACTIVE, after_approval.lifecycle.attempts[0].state)
        self.assertEqual(
            before_approval.authority.attempt_counters[0].generation_high_water + 1,
            after_approval.authority.attempt_counters[0].generation_high_water,
        )
        latest_4 = after_approval.transition_receipts[-1]
        self.assertEqual(action_models.RETURN_FOR_CORRECTION_V3_SCHEMA, latest_4.input_schema)
        decoded_4 = checkpoint_packages.decode_correction_receipt(latest_4, attempt_id)
        assert isinstance(decoded_4, checkpoint_packages.DecodedCorrectionReceipt)
        assert decoded_4.human_continue is not None
        self.assertEqual(words, decoded_4.human_continue.human_decision)
        self.assertEqual(candidate_4, decoded_4.human_continue.candidate)
        self.assertEqual(action_4["subject_revision"], decoded_4.human_continue.subject_revision)
        self.assertEqual(
            latest_4.input_schema,
            self._return_context_schema(fixture.project, fixture.work, attempt_id, latest_4.history_id),
        )
        self.assertTrue(inspect_project_export_state(reloaded))

    def test_review_loop_pause_resume_and_continue_uses_post_resume_revision(self) -> None:
        fixture = self.checkpoint_fixture(base_files=(("a.txt", "a\n"), ("b.txt", "b\n"), ("c.txt", "c\n")))
        attempt_id = AttemptId(fixture.brief.attempt_id)
        self._prepare_dispersed_returns(fixture)
        (fixture.project / "c.txt").write_text("fourth\n", encoding="utf-8")
        candidate_4 = self.submit_review(fixture, "candidate", "dispersed-4")
        action_4 = self.project_action(fixture, f"return-for-correction:{attempt_id}")
        payload: JsonObject = {
            "reason": "Repair a separate documentation issue.",
            "consolidation_decision": {"kind": "patch-forward", "reason": "Independent correction."},
        }
        rejected_4 = self._assert_return_rejected(fixture, action_4, payload)
        self.assertIn("decision_batch", str(rejected_4["message"]))
        self.assertIn("rediscover the fresh return-for-correction", str(rejected_4["message"]))
        self.assertIn("brief_artifact_ref_id: null", str(rejected_4["message"]))
        preview = self._preview_return(
            fixture, action_4["subject_revision"], self.json_object(payload["consolidation_decision"])
        )
        cause = str(rejected_4["message"]).splitlines()[0]
        self.assertEqual([cause], self._fact_values(preview, "pause_reason"))

        paused = self.transition_result(
            fixture,
            self.project_action(fixture, f"pause:{attempt_id}"),
            {
                "schema": "pinboard-pause-decisions/v3",
                "reason": cause,
                "decisions": [
                    {
                        "decision_id": "loop-choice",
                        "question": "Continue bounded return or redesign?",
                        "options": ["Continue", "Redesign"],
                        "recommendation": "Continue",
                        "unblocks": "Review loop",
                        "deferral_cost": "Correction waits.",
                        "stop_kind": "review-loop-circuit-breaker",
                        "conflicting_authorities": [
                            f"Return #4, candidate {candidate_4}, subject revision {action_4['subject_revision']}"
                        ],
                    }
                ],
            },
        )
        self.assertEqual("committed", paused["status"], paused)

        durable = file_io.resolve_durable_roots(fixture.project, fixture.work)
        paused_status = queries.project_item_status(
            fixture.store,
            review_status.AttemptStatusArtifactReader(durable, fixture.store, ArtifactRepository(durable)),
            WorkItemId(fixture.brief.item_id),
            SQLITE_NOW,
            views.board_pages(fixture.work),
        )
        assert isinstance(paused_status, query_models.ItemStatus)
        checkpoint = hook_reminders.readable_checkpoint(paused_status.attempts[0].current_checkpoint)
        assert checkpoint is not None
        self.assertIsNone(
            stop_hook._attempt_stop_reason(
                fixture.brief.item_id,
                checkpoint,
                candidate_4,
                fixture.project,
                paused_status.attempts[0],
                hook_reminders.ReviewPhase.PENDING,
                None,
                True,
                False,
            )
        )

        self.run_cli(
            *fixture.common,
            "close",
            "work-c",
            "--outcome",
            "done",
            "--reason",
            "Prerequisite done.",
            "--task-id",
            "review-owner",
            "--host-id",
            "local",
        )
        resumed = self.transition_result(
            fixture,
            self.project_action(fixture, f"resume:{fixture.brief.item_id}"),
            {
                "schema": "pinboard-resolve-pause-decisions/v1",
                "brief_artifact_ref_id": None,
                "resolutions": [{"kind": "answer", "decision_id": "loop-choice", "human_decision": "Continue."}],
            },
        )
        self.assertEqual("committed", resumed["status"], resumed)

        fresh_action_4 = self.project_action(fixture, f"return-for-correction:{attempt_id}")
        self.assertNotEqual(action_4["subject_revision"], fresh_action_4["subject_revision"])
        stale_approval = self.correction_approval(fixture, action_4, candidate_4, "Continue.")
        stale_rejected = self._assert_return_rejected(
            fixture, fresh_action_4, {**payload, "human_continue": stale_approval}
        )
        self.assertIn("must match", str(stale_rejected["message"]))

        fresh_approval = self.correction_approval(fixture, fresh_action_4, candidate_4, "Continue.")
        accepted = self.transition_result(fixture, fresh_action_4, {**payload, "human_continue": fresh_approval})
        self.assertEqual("committed", accepted["status"], accepted)

    def _accept_current_checkpoint(self, fixture: CheckpointFixture, candidate: str) -> None:
        self.record_commissioned_review(fixture, candidate, "checkpoint-reviewer")
        accepted = self.transition_result(
            fixture,
            self.project_action(fixture, f"accept-checkpoint:{fixture.brief.attempt_id}"),
            {
                "checkpoint": fixture.brief.checkpoint.checkpoint_id,
                "candidate": candidate,
                "evidence": "Accepted evidence.",
            },
        )
        self.assertEqual("committed", accepted["status"], accepted)

    def test_checkpoint_acceptance_opens_a_fresh_return_window(self) -> None:
        fixture = self.checkpoint_fixture()
        attempt_id = AttemptId(fixture.brief.attempt_id)
        owner: JsonObject = {"kind": "consolidate", "target_owner": "src/parser.py", "seam": "Parse input."}
        first_return = self.return_for_correction(
            fixture, "First checkpoint finding.", "cp1", consolidation_decision=owner
        )
        self._accept_current_checkpoint(fixture, self.submit_review(fixture, "Checkpoint 1 corrected", "cp1-worker"))
        fixture = self.rebind_after_checkpoint(fixture)

        self.submit_review(fixture, "Checkpoint 2 first build", "cp2-build")
        self.assertEqual(0, SQLiteWorkStore(fixture.work / "state.sqlite3").read_correction_return_count(attempt_id))
        first_action = self.project_action(fixture, f"return-for-correction:{attempt_id}")
        preview = self._preview_return(fixture, first_action["subject_revision"], owner)
        self.assertEqual(False, preview["requires_human_continue"])
        self.assertEqual([1], self._fact_values(preview, "checkpoint_return_number"))
        self.assertEqual([], self._fact_values(preview, "round_number"))
        # The same owner in the accepted checkpoint does not make this a consecutive consolidation.
        self.return_for_correction(fixture, "Second checkpoint finding.", "cp2", consolidation_decision=owner)
        self.submit_review(fixture, "Checkpoint 2 corrected", "cp2-correction")
        second = self._return_pf(fixture, "Another checkpoint 2 finding.", "cp2-second")
        self.assertEqual("committed", second["status"], second)

        self.submit_review(fixture, "Checkpoint 2 corrected again", "cp2-correction-2")
        rejected = self._assert_return_rejected(
            fixture,
            self.project_action(fixture, f"return-for-correction:{attempt_id}"),
            self._pf("Third.", "cp2-third"),
        )
        self.assertEqual([3], self._fact_values(rejected, "checkpoint_return_number"))
        self.assertEqual(["tracked.txt"], self._fact_values(rejected, "repeated_path"))
        self.assertEqual(["repeated-paths"], self._fact_values(rejected, "escalation_trigger"))
        self.assertEqual(
            ["Second checkpoint finding.", "Another checkpoint 2 finding."],
            self._fact_values(rejected, "round_reason_headline"),
        )
        self.assertIn("stale-definition rebind-attempt", str(rejected["message"]))
        self.assertIn("decision_batch", str(rejected["message"]))

        reloaded = SQLiteWorkStore(fixture.work / "state.sqlite3")
        historical = reloaded.read_diff_shape_context(attempt_id, HistoryId(first_return))
        assert historical is not None and historical.candidate_snapshot is not None
        self.assertEqual(1, historical.correction_return_count)
        with reloaded.review_job_snapshot(collect_diff_shape_evidence=True) as snapshot:
            selected = snapshot.read_review_job_context(attempt_id, None, HistoryId(first_return), None, None)
        assert selected is not None and selected.returned_candidate_snapshot is not None
        self.assertEqual(historical.candidate_snapshot.reference, selected.returned_candidate_snapshot.reference)
        self.assertEqual(2, selected.correction_return_count)
        # Checkpoint 2 holds its first build and first correction; checkpoint 1 submissions stay outside the window.
        assert selected.prior_submission_snapshots is not None
        self.assertEqual(2, len(selected.prior_submission_snapshots))

    def test_review_continuation_opens_a_window_only_with_a_recorded_ready_review(self) -> None:
        for reviewed in (True, False):
            with self.subTest(reviewed=reviewed):
                fixture = self.checkpoint_fixture()
                attempt_id = AttemptId(fixture.brief.attempt_id)
                # Ready review of the returned submission proves nothing about the accepted one.
                self.record_commissioned_review(fixture, fixture.candidate_revision, "earlier-reviewer")
                self.return_for_correction(fixture, "First finding.", "continue-first")
                candidate = self.submit_review(fixture, "Corrected", "continue-worker")
                if reviewed:
                    self.record_commissioned_review(fixture, candidate, "continuation-reviewer")
                continued = self.transition_result(
                    fixture,
                    self.project_action(fixture, f"accept-review-and-continue:{attempt_id}"),
                    {"candidate": candidate, "evidence": "Continue."},
                )
                self.assertEqual("committed", continued["status"], continued)
                self.submit_review(fixture, "Continued", "continue-worker-2")
                self.assertEqual(
                    0 if reviewed else 1,
                    SQLiteWorkStore(fixture.work / "state.sqlite3").read_correction_return_count(attempt_id),
                )
                self.return_for_correction(fixture, "Next finding.", "continue-next", pf=True)
                self.assertEqual(1 if reviewed else 2, fixture.store.read_correction_return_count(attempt_id))

    def _prepare_dispersed_returns(self, fixture: CheckpointFixture) -> tuple[str, JsonObject, Path]:
        attempt_id = AttemptId(fixture.brief.attempt_id)
        self.return_for_correction(fixture, "First finding.", "dispersed-first")
        (fixture.project / "a.txt").write_text("second\n", encoding="utf-8")
        self.submit_review(fixture, "candidate", "dispersed-2")
        return_2 = self.return_for_correction(fixture, "Second finding.", "dispersed-second", pf=True)
        context_2 = fixture.store.read_diff_shape_context(attempt_id, HistoryId(return_2))
        assert context_2 is not None and context_2.candidate_snapshot is not None
        (fixture.project / "b.txt").write_text("third\n", encoding="utf-8")
        candidate = self.submit_review(fixture, "candidate", "dispersed-3")
        action = self.project_action(fixture, f"return-for-correction:{attempt_id}")
        self.return_for_correction(fixture, "Third finding.", "dispersed-third", pf=True)
        return candidate, action, fixture.work / context_2.candidate_snapshot.reference.selector

    def _assert_return_rejected(
        self, fixture: CheckpointFixture, action: JsonObject, payload: JsonObject
    ) -> JsonObject:
        before = inspect_state(fixture.store)
        rejected = self.transition_result(fixture, action, payload)
        self.assertEqual("rejected", rejected["status"], rejected)
        self.assertEqual("unchanged", rejected["effect"], rejected)
        self.assertEqual(DecisionFailureCode.TRANSITION_INPUT_INVALID.value, rejected["code"])
        self.assertEqual(before, inspect_state(SQLiteWorkStore(fixture.work / "state.sqlite3")))
        return rejected

    def _fact_values(self, result: JsonObject, field: str) -> list[contracts.JsonValue]:
        observations = map(self.json_object, self.json_array(result["observed"]))
        return [fact["value"] for fact in observations if fact["field"] == field]

    def _preview_request(
        self, fixture: CheckpointFixture, subject_revision: contracts.JsonValue, consolidation: JsonObject | None
    ) -> JsonObject:
        return {
            "project_root": str(fixture.project),
            "work_root": str(fixture.work),
            "attempt_id": fixture.brief.attempt_id,
            "selection": {
                "kind": "proposed",
                "subject_revision": subject_revision,
                "consolidation_decision": consolidation,
            },
        }

    def _preview_return(
        self, fixture: CheckpointFixture, subject_revision: contracts.JsonValue, consolidation: JsonObject | None
    ) -> JsonObject:
        result = fixture.call_advertised_tool(
            server.RETURN_CONTEXT_TOOL, self._preview_request(fixture, subject_revision, consolidation)
        )
        if result["status"] == "ready":
            msgspec.json.decode(msgspec.json.encode(result), type=_ReleasedProposedReturn)
        return result

    def test_exact_return_action_delivers_preemptive_pause_procedure(self) -> None:
        fixture = self.checkpoint_fixture()
        proposed = read_operations._read_actions(
            {
                "request": {
                    "project_root": str(fixture.project),
                    "work_root": str(fixture.work),
                    "role": "project",
                    "action_id": {"kind": "return-for-correction", "subject": fixture.brief.attempt_id},
                },
            },
            mcp_execution.CancellationToken(),
            host_profiles.HostProfile.CODEX,
        ).record
        self.assertIsInstance(proposed, contracts.ActionsSuccess)
        assert isinstance(proposed, contracts.ActionsSuccess)
        procedure = proposed.actions[0].instructions.procedure
        assert procedure is not None
        body = Path(procedure.path).read_bytes()
        self.assertEqual(procedure.sha256, hashlib.sha256(body).hexdigest())
        self.assertEqual(procedure.size_bytes, len(body))
        shared = Path("skills/pinboard/sources/shared.consolidation-pause.md").read_bytes()
        self.assertIn(shared, body)

    def test_ordinary_second_return_refusal_does_not_escalate(self) -> None:
        fixture = self.checkpoint_fixture()
        attempt = fixture.brief.attempt_id
        self.return_for_correction(fixture, "First finding.", "first")
        self.submit_review(fixture, "Round two candidate", "worker-two")
        action = self.project_action(fixture, f"return-for-correction:{attempt}")
        preview = self._preview_return(fixture, action["subject_revision"], None)
        refusal = self._assert_return_rejected(fixture, action, {"reason": "Missing decision."})
        self.assertIs(preview["requires_human_continue"], False)
        for result in (preview, refusal):
            self.assertEqual([], self._fact_values(result, "escalation_trigger"))
            self.assertEqual([], self._fact_values(result, "pause_reason"))
        self.assertIn("require an explicit consolidation_decision", str(refusal["message"]))
        self.assertNotIn("Architect Audit", str(refusal["message"]))
        self.assertNotIn("review-loop-circuit-breaker", str(refusal["message"]))

    def test_proposed_return_and_refusal_share_all_triggers_and_checkpoint_rounds(self) -> None:
        fixture = self.checkpoint_fixture()
        attempt = fixture.brief.attempt_id
        initial = self.project_action(fixture, f"return-for-correction:{attempt}")
        first_preview = self._preview_return(fixture, initial["subject_revision"], None)
        self.assertEqual("ready", first_preview["status"], first_preview)
        self.assertEqual(False, first_preview["requires_human_continue"])
        first = self.return_for_correction(fixture, "\n   Initial blocker.\n\nFull reproduction details.", "first")
        self.submit_review(fixture, "Round two candidate", "worker-two")
        consolidation: JsonObject = {"kind": "consolidate", "target_owner": "src/parser.py", "seam": "Shared parsing."}
        second = self.return_for_correction(fixture, "Second blocker.", "second", consolidation_decision=consolidation)
        candidate = self.submit_review(fixture, "Round three candidate", "worker-three")
        action = self.project_action(fixture, f"return-for-correction:{attempt}")
        third = self.return_for_correction(
            fixture,
            "Third blocker.",
            "third",
            consolidation_decision=consolidation,
            human_continue=self.correction_approval(fixture, action, candidate, "Continue this exact third return."),
        )
        candidate = self.submit_review(fixture, "Round four candidate", "worker-four")
        action = self.project_action(fixture, f"return-for-correction:{attempt}")
        baseline = inspect_state(fixture.store)
        stale = self._preview_return(fixture, initial["subject_revision"], consolidation)
        self.assertEqual(
            ("rejected", "refresh-action", "unchanged"), (stale["status"], stale["retry"], stale["effect"])
        )
        preview = self._preview_return(fixture, action["subject_revision"], consolidation)
        self.assertEqual(
            ("ready", True, candidate, "unchanged"),
            (preview["status"], preview["requires_human_continue"], preview["candidate"], preview["effect"]),
        )
        self.assertEqual(baseline, inspect_state(fixture.store))
        payload: JsonObject = {"reason": "Current finding.", "consolidation_decision": consolidation}
        refusal = self._assert_return_rejected(fixture, action, payload)
        observations = self.json_array(preview["observed"])
        self.assertEqual(observations[1:], refusal["observed"])
        message = str(refusal["message"])
        lead, _, next_steps = message.partition("\n\n")
        self.assertEqual({"field": "pause_reason", "value": lead}, observations[0])
        self.assertTrue(lead.startswith("Correction return #4 requires human approval"))
        for trigger in (
            "checkpoint ceiling starts at return #4",
            "both correction comparisons changed 'tracked.txt'",
            "consecutive consolidation decisions target 'src/parser.py'",
        ):
            self.assertIn(trigger, lead)
            self.assertNotIn(trigger, next_steps)
        self.assertIn(f"`{candidate}`", next_steps)
        self.assertIn(f"subject revision `{action['subject_revision']}`", next_steps)
        self.assertIn("review-loop-circuit-breaker", next_steps)
        self.assertIn("one fresh read-only Architect Audit subagent", next_steps)
        self.assertEqual(
            ["checkpoint-ceiling", "repeated-paths", "same-consolidation-owner"],
            self._fact_values(preview, "escalation_trigger"),
        )
        self.assertEqual(["tracked.txt"], self._fact_values(preview, "repeated_path"))
        self.assertEqual(["src/parser.py"], self._fact_values(preview, "repeated_consolidation_owner"))
        self.assertEqual([1, 2, 3], self._fact_values(preview, "round_number"))
        self.assertEqual([first, second, third], self._fact_values(preview, "round_history_id"))
        self.assertEqual(
            ["Initial blocker.", "Second blocker.", "Third blocker."],
            self._fact_values(preview, "round_reason_headline"),
        )
        self.assertEqual([None, "consolidate", "consolidate"], self._fact_values(preview, "round_consolidation"))

        payload["human_continue"] = self.correction_approval(fixture, action, candidate, "Continue this fourth return.")
        self.assertEqual("committed", self.transition_result(fixture, action, payload)["status"])
        after = inspect_state(fixture.store)
        illegal = self._preview_return(fixture, action["subject_revision"], consolidation)
        self.assertEqual(
            ("rejected", "ACTION_NOT_AVAILABLE", []), (illegal["status"], illegal["code"], illegal["observed"])
        )
        self.assertEqual(after, inspect_state(fixture.store))

    def test_proposed_return_revalidates_action_after_observing_evidence(self) -> None:
        fixture = self.checkpoint_fixture()
        action = self.project_action(fixture, f"return-for-correction:{fixture.brief.attempt_id}")
        continuation = self.project_action(fixture, f"accept-review-and-continue:{fixture.brief.attempt_id}")
        observe = lifecycle_operations._observe_correction_return_history

        def observe_then_continue(
            source: Path, store: ports.WorkStore, artifacts: ArtifactRepository, attempt_id: AttemptId
        ) -> DecisionResult[
            work_models.CorrectionReturnHistory,
            Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE, DecisionFailureCode.TRANSITION_INPUT_INVALID],
        ]:
            facts = observe(source, store, artifacts, attempt_id)
            committed = self.transition_result(
                fixture, continuation, {"candidate": fixture.candidate_revision, "evidence": "Verified."}
            )
            self.assertEqual("committed", committed["status"], committed)
            return facts

        with patch.object(
            lifecycle_operations, "_observe_correction_return_history", side_effect=observe_then_continue
        ):
            result = read_operations._read_return_context(
                self._preview_request(fixture, action["subject_revision"], None), mcp_execution.CancellationToken()
            ).record
        self.assertIsInstance(result, contracts.ProposedReturnContextRejected)
        assert isinstance(result, contracts.ProposedReturnContextRejected)
        self.assertEqual("ACTION_NOT_AVAILABLE", result.code)
        self.assertEqual((), result.observed)

    def test_proposed_return_loads_checkpoint_receipts_in_one_statement(self) -> None:
        fixture = self.checkpoint_fixture()
        candidate = fixture.candidate_revision
        consolidation: JsonObject = {"kind": "patch-forward", "reason": "Each finding has a distinct fix."}
        returned: list[int] = []
        select_counts: list[int] = []
        statements: list[str] = []
        open_database = sqlite_store.open_database

        def traced_open(path: Path, mode: OpenMode) -> sqlite3.Connection:
            connection = open_database(path, mode)
            connection.set_trace_callback(statements.append)
            return connection

        for count in range(6):
            action = self.project_action(fixture, f"return-for-correction:{fixture.brief.attempt_id}")
            statements.clear()
            with patch.object(sqlite_store, "open_database", traced_open):
                preview = self._preview_return(fixture, action["subject_revision"], consolidation)
            self.assertEqual("ready", preview["status"], preview)
            self.assertEqual(returned, self._fact_values(preview, "round_history_id"))
            receipt_reads = [
                statement
                for statement in statements
                if statement.lstrip().startswith("SELECT")
                and "input_json" in statement
                and (
                    "action_kind = 'return-for-correction'" in statement
                    or any(statement.rstrip().endswith(f"WHERE history_id = {history_id}") for history_id in returned)
                )
            ]
            select_counts.append(len(receipt_reads))
            if count == 5:
                break
            approval = self.correction_approval(fixture, action, candidate, "Continue this exact return.")
            returned.append(
                self.return_for_correction(
                    fixture,
                    f"Blocker {count + 1}.",
                    f"traced-{count}",
                    consolidation_decision=consolidation,
                    human_continue=approval,
                )
            )
            candidate = self.submit_review(fixture, f"Candidate after return {count + 1}", f"worker-{count}")

        self.assertEqual([1] * 6, select_counts)

    def test_proposed_return_requires_explicit_route_classification_for_older_definition(self) -> None:
        state = complete_sqlite_state()
        original = next(value for value in state.lifecycle.definition_revisions if value.item_id == "work-a")
        assert isinstance(original.definition, work_models.WorkItemDefinition)
        definition = replace(original.definition, route_facts=None)
        digest = history.work_item_definition_digest(definition)
        assert isinstance(digest, str)
        unclassified = replace(original, definition=definition, digest=digest, after_digest=digest)
        definitions = tuple(
            unclassified if value == original else value for value in state.lifecycle.definition_revisions
        )
        state = replace(state, lifecycle=replace(state.lifecycle, definition_revisions=definitions))
        with patch("tests.checkpoint_support.complete_sqlite_state", return_value=state):
            fixture = self.checkpoint_fixture()
        baseline = inspect_state(fixture.store)
        attempt = next(value for value in baseline.lifecycle.attempts if value.attempt_id == fixture.brief.attempt_id)

        rejected = self._preview_return(fixture, str(attempt.subject_revision), None)

        self.assertEqual(
            ("rejected", "ROUTE_CLASSIFICATION_REQUIRED", "correct-input", "unchanged"),
            (rejected["status"], rejected["code"], rejected["retry"], rejected["effect"]),
        )
        self.assertEqual([digest], self._fact_values(rejected, "definition_digest"))
        self.assertEqual(baseline, inspect_state(fixture.store))

    def test_historical_rounds_keep_receipt_identity_and_report_available_reasons(self) -> None:
        fixture = self.checkpoint_fixture()
        attempt = fixture.brief.attempt_id
        returned = self.return_for_correction(fixture, "Original reason.", "legacy")
        self.submit_review(fixture, "Second candidate", "legacy-second")
        action = self.project_action(fixture, f"return-for-correction:{attempt}")
        with closing(sqlite3.connect(fixture.work / "state.sqlite3")) as connection, connection:
            connection.execute(
                "UPDATE transition_history SET input_schema = 'decision/v1', input_json = '{}' WHERE history_id = ?",
                (returned,),
            )
        available = self._preview_return(fixture, action["subject_revision"], None)
        self.assertEqual([returned], self._fact_values(available, "round_history_id"))
        self.assertEqual(["Original reason."], self._fact_values(available, "round_reason_headline"))
        self.assertEqual(["unavailable"], self._fact_values(available, "round_consolidation"))

        with closing(sqlite3.connect(fixture.work / "state.sqlite3")) as connection, connection:
            connection.execute(
                "UPDATE transition_history SET outcome_schema = 'decision/v1', outcome_json = '{}' WHERE history_id = ?",
                (returned,),
            )
        missing = self._preview_return(fixture, action["subject_revision"], None)
        self.assertEqual([returned], self._fact_values(missing, "round_history_id"))
        self.assertEqual([None], self._fact_values(missing, "round_reason_headline"))
        self.assertEqual([], self._fact_values(missing, "escalation_trigger"))

        with closing(sqlite3.connect(fixture.work / "state.sqlite3")) as connection, connection:
            connection.execute(
                "UPDATE transition_history SET input_schema = 'return-for-correction/v1' WHERE history_id = ?",
                (returned,),
            )
        damaged = self._preview_return(fixture, action["subject_revision"], None)
        self.assertEqual(("rejected", "TRANSITION_INPUT_INVALID"), (damaged["status"], damaged["code"]))
        self.assertEqual([], damaged["observed"])

    def test_hotspot_uses_actual_returned_rounds_for_working_tree_and_commit(self) -> None:
        for candidate_form in ("working-tree", "current-head"):
            with self.subTest(candidate_form=candidate_form):
                fixture = self.checkpoint_fixture(candidate_form=candidate_form)
                self.return_for_correction(fixture, "First finding.", "hotspot-first")
                self.submit_review(fixture, "Second candidate", "hotspot-2")
                self.return_for_correction(fixture, "Second finding.", "hotspot-second", pf=True)
                candidate = self.submit_review(fixture, "Third candidate", "hotspot-3")
                action = self.project_action(fixture, f"return-for-correction:{fixture.brief.attempt_id}")
                payload: JsonObject = {
                    "reason": "Third finding.",
                    "consolidation_decision": {"kind": "patch-forward", "reason": "Separate correction."},
                }
                rejected = self._assert_return_rejected(fixture, action, payload)
                self.assertIn("both correction comparisons changed 'tracked.txt'", str(rejected["message"]))
                self.assertNotIn("checkpoint ceiling", str(rejected["message"]))
                approval = self.correction_approval(fixture, action, candidate, "Continue this exact return.")
                accepted = self.transition_result(fixture, action, {**payload, "human_continue": approval})
                self.assertEqual("committed", accepted["status"], accepted)

    def test_return_path_comparisons_include_blob_and_mode_changes(self) -> None:
        binary_header = b"diff --git a/binary.dat b/binary.dat\n"
        unchanged_blob = b"a" * 40
        first_blob = binary_header + b"index " + unchanged_blob + b".." + b"b" * 40 + b" 100644\n"
        second_blob = binary_header + b"index " + unchanged_blob + b".." + b"c" * 40 + b" 100644\n"
        changed_mode = b"diff --git a/script b/script\nold mode 100644\nnew mode 100755\n"
        self.assertEqual(
            ("binary.dat", "script"), diff_shape.repeated_correction_paths(first_blob, second_blob + changed_mode, b"")
        )

    def test_disjoint_deletions_with_git_rename_pairing_changes_allow_third_return(self) -> None:
        contents = "identical file\n"
        fixture = self.checkpoint_fixture(base_files=(("a/source", contents), ("b/dest", contents)), submitted=False)
        project = fixture.project
        with (project / ".git" / "config").open("a", encoding="utf-8") as config:
            config.write("\n[diff]\n\trenames = true\n")
        destination = project / "new/dest"
        destination.parent.mkdir()
        destination.write_text(contents, encoding="utf-8")
        payload: JsonObject = {
            "reason": "Repair a separate issue.",
            "consolidation_decision": {"kind": "patch-forward", "reason": "Independent correction."},
        }
        for round_number, removed_path in enumerate((None, "a/source", "b/dest"), start=1):
            if removed_path is not None:
                (project / removed_path).unlink()
            commit = self.commit_all(project, f"Disjoint round {round_number}")
            candidate = self.submit_review(fixture, "candidate", f"disjoint-round-{round_number}")
            self.assertEqual(commit, candidate)
            action = self.project_action(fixture, f"return-for-correction:{fixture.brief.attempt_id}")
            result = self.transition_result(fixture, action, payload)
            self.assertEqual("committed", result["status"], result)

    def test_disjoint_git_renames_with_mode_changes_allow_third_return(self) -> None:
        fixture = self.checkpoint_fixture(
            base_files=(("old-a", "first file\n"), ("old-b", "second file\n"), ("old-c", "third file\n")),
            submitted=False,
        )
        project = fixture.project
        with (project / ".git" / "config").open("a", encoding="utf-8") as config:
            config.write("\n[diff]\n\trenames = true\n")
        payload: JsonObject = {
            "reason": "Repair a separate issue.",
            "consolidation_decision": {"kind": "patch-forward", "reason": "Independent correction."},
        }
        for suffix in ("a", "b", "c"):
            destination = project / f"new-{suffix}"
            (project / f"old-{suffix}").rename(destination)
            destination.chmod(0o755)
            commit = self.commit_all(project, f"Rename and chmod {suffix}")
            candidate = self.submit_review(fixture, "candidate", f"rename-and-chmod-{suffix}")
            self.assertEqual(commit, candidate)
            action = self.project_action(fixture, f"return-for-correction:{fixture.brief.attempt_id}")
            result = self.transition_result(fixture, action, payload)
            self.assertEqual("committed", result["status"], result)

    def test_pure_git_rename_destination_swaps_can_first_require_approval_on_fourth_return(self) -> None:
        fixture = self.checkpoint_fixture(
            base_files=(("src-one", "first file\n"), ("src-two", "second file\n")), submitted=False
        )
        project = fixture.project
        with (project / ".git" / "config").open("a", encoding="utf-8") as config:
            config.write("\n[diff]\n\trenames = true\n")
        first_destination = project / "dst-one"
        second_destination = project / "dst-two"
        temp = project / "rename-tmp"
        (project / "src-one").rename(first_destination)
        (project / "src-two").rename(second_destination)
        payload: JsonObject = {
            "reason": "Repair the rename again.",
            "consolidation_decision": {"kind": "patch-forward", "reason": "Independent correction."},
        }
        for round_number in range(1, 5):
            if round_number > 1:
                first_destination.rename(temp)
                second_destination.rename(first_destination)
                temp.rename(second_destination)
            commit = self.commit_all(project, f"Rename round {round_number}")
            candidate = self.submit_review(fixture, "candidate", f"rename-round-{round_number}")
            self.assertEqual(commit, candidate)
            action = self.project_action(fixture, f"return-for-correction:{fixture.brief.attempt_id}")
            if round_number < 4:
                result = self.transition_result(fixture, action, payload)
                self.assertEqual("committed", result["status"], result)
                continue
            rejected = self._assert_return_rejected(fixture, action, payload)
            self.assertIn("checkpoint ceiling starts at return #4", str(rejected["message"]))
            self.assertNotIn("both correction comparisons", str(rejected["message"]))
            approval = self.correction_approval(fixture, action, candidate, "Continue this exact return.")
            accepted = self.transition_result(fixture, action, {**payload, "human_continue": approval})
            self.assertEqual("committed", accepted["status"], accepted)

    def test_same_consolidation_owner_requires_approval_with_a_rewritten_seam(self) -> None:
        for approve_repeat in (False, True):
            with self.subTest(approve_repeat=approve_repeat):
                fixture = self.checkpoint_fixture()
                owner = "src/parser.py"
                self.return_for_correction(
                    fixture,
                    "Consolidate the parser.",
                    "consolidate-parser",
                    consolidation_decision={"kind": "consolidate", "target_owner": owner, "seam": "Parse input."},
                )
                candidate = self.submit_review(fixture, "Resubmitted candidate", "consolidate-2")
                action = self.project_action(fixture, f"return-for-correction:{fixture.brief.attempt_id}")
                consolidation: JsonObject = {
                    "kind": "consolidate",
                    "target_owner": owner,
                    "seam": "Route input through one parser.",
                }
                payload: JsonObject = {
                    "reason": "Reviewer requested another consolidation.",
                    "consolidation_decision": consolidation,
                }
                rejected = self._assert_return_rejected(fixture, action, payload)
                self.assertIn(f"consecutive consolidation decisions target {owner!r}", str(rejected["message"]))
                self.assertEqual(["same-consolidation-owner"], self._fact_values(rejected, "escalation_trigger"))
                if approve_repeat:
                    payload["human_continue"] = self.correction_approval(
                        fixture, action, candidate, "Continue this return on the parser owner."
                    )
                else:
                    payload["consolidation_decision"] = {
                        "kind": "consolidate",
                        "target_owner": "src/writer.py",
                        "seam": "Write through one owner.",
                    }
                accepted = self.transition_result(fixture, action, payload)
                self.assertEqual("committed", accepted["status"], accepted)
                if approve_repeat:
                    self.submit_review(fixture, "Resubmitted candidate", "consolidate-3")
                    action = self.project_action(fixture, f"return-for-correction:{fixture.brief.attempt_id}")
                    repeated = self._assert_return_rejected(
                        fixture, action, {"reason": "One more consolidation.", "consolidation_decision": consolidation}
                    )
                    self.assertIn(f"consecutive consolidation decisions target {owner!r}", str(repeated["message"]))
                    self.assertNotIn("both correction comparisons", str(repeated["message"]))

    def test_missing_snapshot_evidence_still_gates_return_2(self) -> None:
        fixture = self.checkpoint_fixture()
        missing_snapshot_context = ports.DiffShapeContextFacts(None, None, None, 1)
        missing_summary = review_diff_shape.analyze_diff_shape_context(
            fixture.project,
            ArtifactRepository(file_io.resolve_durable_roots(fixture.project, fixture.work)).read,
            missing_snapshot_context,
            projected_return_increment=1,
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
        latest = inspect_state(SQLiteWorkStore(fixture.work / "state.sqlite3")).transition_receipts[-1]
        self.assertEqual("pinboard-return-for-correction/v2", latest.input_schema)

    def test_correction_dispatch_prompt_injects_hotspots_and_consolidation_mandate(self) -> None:
        fixture = self.active_fixture()
        brief = fixture.brief
        brief_bytes = canonical_work_brief_bytes(brief)
        reference = inspect_state(SQLiteWorkStore(fixture.work / "state.sqlite3")).artifact_references[0]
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
            native_correction_snapshot=fixture.work / "views" / "snapshot.json",
            diff_shape_summary=None,
            consolidation_decision=None,
            early=None,
            review_source=brief_review_lineage.FullReviewScope(),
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
            native_correction_snapshot=fixture.work / "views" / "snapshot.json",
            diff_shape_summary=summary,
            consolidation_decision=None,
            early=None,
            review_source=brief_review_lineage.FullReviewScope(),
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
            native_correction_snapshot=fixture.work / "views" / "snapshot.json",
            diff_shape_summary=summary,
            consolidation_decision=work_models.ConsolidateSeam("parse_row", "src/parser.py"),
            early=None,
            review_source=brief_review_lineage.FullReviewScope(),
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
            native_correction_snapshot=fixture.work / "views" / "snapshot.json",
            diff_shape_summary=None,
            consolidation_decision=work_models.PatchForwardJustified("Two unrelated formatting fixes."),
            early=None,
            review_source=brief_review_lineage.FullReviewScope(),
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
            native_correction_snapshot=fixture.work / "views" / "snapshot.json",
            diff_shape_summary=summary,
            consolidation_decision=work_models.ConsolidateSeam("parse_row", "src/parser.py"),
            early=None,
            review_source=brief_review_lineage.FullReviewScope(),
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
            prompt = read_artifact_bytes(fixture.work, str(prompt_reference["selector"])).decode("utf-8")
            self.assertIn(
                'Consolidation decision (patch-forward): reason="v2-mandate"',
                prompt,
            )
            self.assertIn("Elevated diff shape (repeated-correction-returns)", prompt)
            self.assertIn("Correction delta", prompt)
        finally:
            support.doCleanups()

    def test_approved_return_reopens_for_status_context_export_and_correction_dispatch(self) -> None:
        support = test_correction_source_review.CorrectionSourceReviewTest()
        self.addCleanup(support.doCleanups)
        support.fixed_native_time()
        fixture = support.correction_fixture()
        support.submit_and_return(fixture, "second correction", committed=True)
        candidate = support.submit_review(fixture, "Third correction candidate", "approved-worker")
        attempt = AttemptId(fixture.brief.attempt_id)
        snapshot = fixture.store.read_candidate_snapshot_context(attempt)
        assert snapshot is not None
        action = support.project_action(fixture, f"return-for-correction:{attempt}")
        reason = "Repair after the human's continuation decision."
        approval = support.correction_approval(fixture, action, candidate, "Continue this return.")
        outcome = support.transition_result(
            fixture,
            action,
            {
                "reason": reason,
                "consolidation_decision": {"kind": "patch-forward", "reason": "Independent correction."},
                "human_continue": approval,
            },
        )
        self.assertEqual("committed", outcome["status"], outcome)
        history_id = outcome["history_id"]
        assert isinstance(history_id, int)
        choice = support.correction_choice(fixture, "approved-return", snapshot.reference, history_id, reason)
        roots: JsonObject = {"project_root": str(fixture.project), "work_root": str(fixture.work)}
        status_request: JsonObject = {"request": {**roots, "operation": "item", "item_id": fixture.brief.item_id}}

        def return_context(kind: str) -> JsonObject:
            return fixture.call_advertised_tool(
                server.RETURN_CONTEXT_TOOL,
                {**roots, "attempt_id": attempt, "selection": {"kind": kind, "return_history_id": history_id}},
            )

        self.assertIn(reason, str(fixture.call_native_tool(server.ITEM_STATUS_TOOL, status_request)))
        for kind in ("historical", "current-candidate"):
            context_result = return_context(kind)
            self.assertEqual("ready", context_result["status"], context_result)
            receipt = support.json_object(support.json_object(context_result["context"])["return_receipt"])
            self.assertEqual(action_models.RETURN_FOR_CORRECTION_V3_SCHEMA, receipt["input_schema"])
            self.assertEqual(
                approval, support.json_object(msgspec.json.decode(str(receipt["input_payload"])))["human_continue"]
            )

        dispatched = fixture.call_advertised_tool(server.DISPATCH_TOOL, {**roots, "dispatch": choice})
        self.assertEqual("ready", dispatched["status"], dispatched)
        self.assertIn(
            'Consolidation decision (patch-forward): reason="Independent correction."',
            read_artifact_bytes(
                fixture.work, str(support.json_object(dispatched["prompt_reference"])["selector"])
            ).decode("utf-8"),
        )
        self.assertIn(
            "Elevated diff shape (repeated-correction-returns",
            read_artifact_bytes(
                fixture.work, str(support.json_object(dispatched["prompt_reference"])["selector"])
            ).decode("utf-8"),
        )

        reloaded = SQLiteWorkStore(fixture.work / "state.sqlite3")
        self.assertTrue(inspect_project_export_state(reloaded))
        protected_revision = int(str(approval["subject_revision"]))
        for field, stale_value in (("subject_revision", str(protected_revision - 1)), ("candidate", "a" * 40)):
            with self.subTest(field=field):
                self._replace_stored_approval(
                    fixture, reloaded, attempt, HistoryId(history_id), {**approval, field: stale_value}
                )
                stale = reloaded.read_returned_candidate_context(attempt, HistoryId(history_id))
                assert stale is not None and stale.correction_receipt is not None
                self.assertIsInstance(
                    checkpoint_packages.decode_correction_receipt(stale.correction_receipt, attempt), DecisionFailure
                )
                self.assertEqual(
                    "TRANSITION_RECEIPT_DAMAGED",
                    fixture.call_native_tool(server.ITEM_STATUS_TOOL, status_request)["code"],
                )
                for kind in ("historical", "current-candidate"):
                    context_result = return_context(kind)
                    self.assertEqual("DISPATCH_BRIEF_REVIEW_ARGUMENT_INVALID", context_result["code"], context_result)
                    self.assertIn("stale human_continue binding", str(context_result["message"]))
                rejected = fixture.call_advertised_tool(server.DISPATCH_TOOL, {**roots, "dispatch": choice})
                self.assertEqual("DISPATCH_BRIEF_REVIEW_ARGUMENT_INVALID", rejected["code"], rejected)
                self.assertEqual("unchanged", rejected["effect"], rejected)
                with self.assertRaisesRegex(StorageError, "stale human_continue binding"):
                    inspect_state(reloaded)
                with self.assertRaisesRegex(StorageError, "stale human_continue binding"):
                    inspect_project_export_state(reloaded)

    def _replace_stored_approval(
        self,
        fixture: CheckpointFixture,
        store: SQLiteWorkStore,
        attempt: AttemptId,
        history_id: HistoryId,
        approval: JsonObject,
    ) -> None:
        context = store.read_returned_candidate_context(attempt, history_id)
        assert context is not None and context.correction_receipt is not None
        stale: JsonObject = msgspec.json.decode(bytes(context.correction_receipt.input_payload))
        stale["human_continue"] = approval
        with closing(sqlite3.connect(fixture.work / "state.sqlite3")) as connection, connection:
            connection.execute(
                "UPDATE transition_history SET input_json = ? WHERE history_id = ?",
                (msgspec.json.encode(stale, order="sorted").decode(), history_id),
            )
