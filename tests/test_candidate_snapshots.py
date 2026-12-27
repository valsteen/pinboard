import hashlib
import subprocess
import tempfile
import unittest
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Literal
from unittest.mock import patch

import msgspec

from pinboard.adapters import candidate_evidence, lifecycle_artifacts
from pinboard.adapters.files.artifacts import ArtifactRepository
from pinboard.adapters.files.errors import FileIOError, FileIOErrorCode, RootError, RootErrorCode
from pinboard.adapters.files.file_io import resolve_durable_roots
from pinboard.adapters.files.root import (
    CandidateRestoreRejection,
    CandidateRestoreResult,
    CandidateRestoreSuccess,
    CandidateRestoreVerificationFailure,
    CurrentHeadCandidate,
    DifferentHeadCandidate,
    DirtyHeadCandidate,
    WorkingTreeCandidate,
    read_current_head_candidate,
    read_working_tree_candidate,
    restore_commit_candidate,
    restore_working_tree_candidate,
)
from pinboard.adapters.sqlite.database import initialize_database
from pinboard.adapters.sqlite.errors import StorageError, StorageErrorCode
from pinboard.adapters.sqlite.store import SQLiteWorkStore
from pinboard.application import query_models, stored_state
from pinboard.application.artifact_publication import ArtifactWriteCause, ArtifactWriteFailure, PublishedFailureDetails
from pinboard.application.artifacts import ArtifactPublication, ArtifactRef
from pinboard.application.candidate_identity import working_tree_identity
from pinboard.application.candidate_snapshots import (
    CandidateSnapshot,
    CandidateSnapshotEvidence,
    CandidateSnapshotReceiptInput,
    CommitCandidateSnapshot,
    WorkingTreeCandidateSnapshot,
    candidate_snapshot_key,
    canonical_candidate_snapshot_bytes,
    decode_candidate_snapshot,
    validate_candidate_snapshot_history,
    verify_candidate_snapshot_context,
)
from pinboard.application.hotspot_map import AggregateViewScope
from pinboard.domain import decision_models, history, work_models
from pinboard.domain.errors import (
    ChangedSurface,
    DecisionFailure,
    DecisionFailureCode,
    DecisionResult,
    EffectDisposition,
    FailureFact,
    RetryDisposition,
)
from pinboard.domain.identifiers import ActionId, AttemptId, CandidateId
from tests.candidate_diff_support import historical_candidate_diffs
from tests.checkpoint_support import CheckpointFixture, CheckpointPackageSupport
from tests.domain_support import action
from tests.support import SQLITE_NOW, JsonObject, complete_sqlite_state, initialize_store
from tests.test_merge_delta_and_refresh_base import (
    _advance_target_and_merge,
    _as_dict,
    _as_int,
    _git,
    _project_transition,
    _publish_brief,
    _read_bound_prompt,
    _rebind_brief,
    _record_commissioned_ready,
    _run_refresh_base,
    _submit_candidate,
)
from tests.work_brief_support import example_work_brief, ready_review, set_correction_contract_review


def _evidence_reference(reference: stored_state.ArtifactReference) -> stored_state.EvidenceArtifactReference:
    """Name a fixture's accepted snapshot reference as evidence, as the snapshot producer does after its kind check."""
    return stored_state.EvidenceArtifactReference(
        reference.artifact_ref_id,
        reference.key,
        reference.revision,
        work_models.ArtifactKind.EVIDENCE,
        reference.selector,
        reference.content_sha256,
        reference.size_bytes,
        reference.accepted_revision,
        reference.created_at,
        reference.owners,
    )


class CandidateSnapshotTest(unittest.TestCase):
    def test_new_candidate_diffs_use_full_ids_under_all_abbreviation_settings(self) -> None:
        source, base = self.repository()
        (source / "tracked.txt").write_text("candidate\n", encoding="utf-8")
        expected = read_working_tree_candidate(source)
        index = next(line for line in expected.diff.splitlines() if line.startswith(b"index "))
        before, after = index.split()[1].split(b"..")
        self.assertEqual((40, 40), (len(before), len(after)))
        for abbreviation in ("7", "8", "auto", "no"):
            with self.subTest(abbreviation=abbreviation):
                self.git(source, "config", "core.abbrev", abbreviation)
                self.assertEqual(expected, read_working_tree_candidate(source))
        self.git(source, "add", "tracked.txt")
        self.git(source, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "candidate")
        head = self.git(source, "rev-parse", "HEAD")
        for abbreviation in ("7", "8", "auto", "no"):
            with self.subTest(abbreviation=abbreviation, committed=True):
                self.git(source, "config", "core.abbrev", abbreviation)
                self.assertEqual(
                    CurrentHeadCandidate(head, base, expected.diff),
                    read_current_head_candidate(source, head, base, excluded_untracked_paths=()),
                )

    def test_candidate_patches_ignore_external_and_presentation_config_and_restore_exact_bytes(self) -> None:
        source, base = self.repository()
        (source / "binary.dat").write_bytes(b"\0base")
        (source / ".gitattributes").write_text("tracked.txt diff=custom\n", encoding="utf-8")
        self.git(source, "add", "binary.dat", ".gitattributes")
        self.git(
            source, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "binary and driver"
        )
        base = self.git(source, "rev-parse", "HEAD")
        (source / "tracked.txt").write_text("candidate\n", encoding="utf-8")
        (source / "binary.dat").write_bytes(b"\0candidate")
        expected = read_working_tree_candidate(source)
        self.assertTrue(expected.diff)
        for config in (
            (("diff.external", "/usr/bin/true"),),
            (("diff.custom.command", "/usr/bin/true"), ("diff.custom.textconv", "/usr/bin/true")),
            (
                ("diff.noprefix", "true"),
                ("color.diff", "always"),
                ("diff.outputIndicatorNew", ">"),
                ("diff.outputIndicatorOld", "<"),
            ),
        ):
            with self.subTest(config=config):
                for key, value in config:
                    self.git(source, "config", key, value)
                changed = read_working_tree_candidate(source)
                for key, _value in config:
                    self.git(source, "config", "--unset", key)
                self.assertEqual(expected, changed)
        self.git(source, "config", "diff.external", "/usr/bin/true")
        snapshot = WorkingTreeCandidateSnapshot(
            "pinboard-candidate-snapshot/v2",
            "attempt-1",
            "item-1",
            expected.identity,
            "main",
            base,
            base,
            SQLITE_NOW.isoformat(),
            expected.diff,
        )
        snapshot = decode_candidate_snapshot(canonical_candidate_snapshot_bytes(snapshot))
        _unused, context, _encoded = self.snapshot_context()
        evidence = CandidateSnapshotEvidence(snapshot, _evidence_reference(context.reference), context.receipt, None)
        self.assertEqual(
            query_models.CandidateLineage.WORKING_TREE_CURRENT,
            candidate_evidence.observe_candidate_lineage(source, evidence),
        )
        target = self.clone(source)
        self.git(target, "config", "diff.external", "/usr/bin/true")
        self.assertEqual(
            CandidateRestoreSuccess(True, expected.identity),
            restore_working_tree_candidate(
                target,
                expected_branch="main",
                preimage_revision=base,
                candidate=expected.identity,
                diff=expected.diff,
                excluded_untracked_paths=(),
            ),
        )
        self.assertEqual((source / "binary.dat").read_bytes(), (target / "binary.dat").read_bytes())
        self.assertEqual((source / "tracked.txt").read_bytes(), (target / "tracked.txt").read_bytes())
        self.git(source, "add", "tracked.txt", "binary.dat")
        self.git(source, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "candidate")
        head = self.git(source, "rev-parse", "HEAD")
        observed = read_current_head_candidate(source, head, base, excluded_untracked_paths=())
        self.assertEqual(CurrentHeadCandidate(head, base, expected.diff), observed)
        self.assertEqual(
            query_models.CandidateLineage.COMMIT_CURRENT, candidate_evidence.observe_candidate_lineage(source, evidence)
        )
        self.assertEqual(b"", read_working_tree_candidate(source).diff)
        self.assertEqual(
            CurrentHeadCandidate(head, head, b""),
            read_current_head_candidate(source, head, head, excluded_untracked_paths=()),
        )
        committed_target = self.clone(source)
        self.git(committed_target, "reset", "--hard", base)
        self.git(committed_target, "config", "diff.external", "/usr/bin/true")
        self.assertEqual(
            CandidateRestoreSuccess(True, head),
            restore_commit_candidate(
                committed_target,
                expected_branch="main",
                preimage_revision=base,
                accepted_base_revision=base,
                candidate=head,
                diff=expected.diff,
                excluded_untracked_paths=(),
            ),
        )
        self.assertEqual((source / "binary.dat").read_bytes(), (committed_target / "binary.dat").read_bytes())
        self.assertEqual((source / "tracked.txt").read_bytes(), (committed_target / "tracked.txt").read_bytes())

    def test_candidate_reader_uses_exact_preimage_and_binary_test_changes(self) -> None:
        checkout, base = self.repository()
        (checkout / "test_example.py").write_text("assert True\n", encoding="utf-8")
        (checkout / "binary.dat").write_bytes(b"\0base")
        self.git(checkout, "add", "test_example.py", "binary.dat")
        self.git(
            checkout, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "tests and binary"
        )
        original = read_working_tree_candidate(checkout)
        (checkout / "test_example.py").write_text("assert False\n", encoding="utf-8")
        changed_test = read_working_tree_candidate(checkout)
        self.assertNotEqual(original.identity, changed_test.identity)
        (checkout / "binary.dat").write_bytes(b"\0changed")
        changed_binary = read_working_tree_candidate(checkout)
        self.assertNotEqual(changed_test.identity, changed_binary.identity)
        self.assertIn(b"GIT binary patch", changed_binary.diff)
        self.assertIn(b"test_example.py", changed_binary.diff)
        self.assertEqual(
            working_tree_identity(changed_binary.preimage_revision, changed_binary.diff), changed_binary.identity
        )
        self.assertNotEqual(base, changed_binary.preimage_revision)
        self.git(
            checkout,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "--allow-empty",
            "-m",
            "different preimage",
        )
        new_preimage = read_working_tree_candidate(checkout)
        self.assertEqual(changed_binary.diff, new_preimage.diff)
        self.assertNotEqual(changed_binary.preimage_revision, new_preimage.preimage_revision)
        self.assertNotEqual(changed_binary.identity, new_preimage.identity)

    def git(self, cwd: Path, *arguments: str) -> str:
        return subprocess.run(["git", *arguments], cwd=cwd, check=True, text=True, capture_output=True).stdout.strip()

    def repository(self) -> tuple[Path, str]:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.git(root, "init", "-b", "main")
        (root / "tracked.txt").write_text("base\n", encoding="utf-8")
        self.git(root, "add", "tracked.txt")
        self.git(root, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "base")
        return root, self.git(root, "rev-parse", "HEAD")

    def initialized_store(self) -> SQLiteWorkStore:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        durable = resolve_durable_roots(root)
        initialize_database(durable, SQLITE_NOW)
        store = SQLiteWorkStore(durable.database_path)
        initialize_store(store, complete_sqlite_state())
        return store

    def clone(self, source: Path) -> Path:
        target = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.git(target.parent, "clone", "--quiet", str(source), str(target))
        return target

    def rejection(self, result: CandidateRestoreResult) -> CandidateRestoreRejection:
        if not isinstance(result, CandidateRestoreRejection):
            self.fail(f"Expected candidate restore rejection, received {result!r}")
        return result

    def snapshot_context(
        self,
    ) -> tuple[
        WorkingTreeCandidateSnapshot,
        query_models.CandidateSnapshotContextFacts,
        bytes,
    ]:
        state = complete_sqlite_state()
        attempt = state.lifecycle.attempts[0]
        preimage = "a" * 40
        candidate = working_tree_identity(preimage, b"")
        snapshot = WorkingTreeCandidateSnapshot(
            "pinboard-candidate-snapshot/v2",
            str(attempt.attempt_id),
            str(attempt.item_id),
            candidate,
            attempt.branch,
            preimage,
            attempt.base_revision,
            SQLITE_NOW.isoformat(),
            b"",
        )
        encoded = canonical_candidate_snapshot_bytes(snapshot)
        reference = replace(
            state.artifact_references[2],
            key=candidate_snapshot_key(snapshot),
            selector="artifacts/evidence/candidate/1.json",
            content_sha256=hashlib.sha256(encoded).hexdigest(),
            size_bytes=len(encoded),
        )
        receipt_input = CandidateSnapshotReceiptInput(candidate, int(reference.artifact_ref_id))
        receipt = replace(
            state.transition_receipts[0],
            action_id=ActionId("submit-review:work-a-1"),
            action_kind=decision_models.ActionKind.SUBMIT_REVIEW,
            artifact_ref_id=reference.artifact_ref_id,
            input_schema="pinboard-candidate-snapshot/v2",
            input_payload=work_models.CanonicalJson(msgspec.json.encode(receipt_input, order="sorted")),
            outcome_schema="transition-receipt/v1",
            outcome_payload=work_models.CanonicalJson(
                history.encode_transition_receipt_outcome(
                    evidence=None,
                    outcome="submit-review",
                    candidate=candidate,
                )
            ),
        )
        context = query_models.CandidateSnapshotContextFacts(
            attempt.attempt_id,
            attempt.item_id,
            attempt.state,
            attempt.branch,
            attempt.base_revision,
            None,
            None,
            receipt,
            reference,
        )
        return snapshot, context, encoded

    def test_current_working_tree_snapshot_requires_full_actual_preimage_vocabulary(self) -> None:
        snapshot, _context, _encoded = self.snapshot_context()
        short_preimage = msgspec.structs.replace(
            snapshot,
            preimage_revision="short",
            candidate=working_tree_identity("short", snapshot.diff),
        )
        with self.assertRaises(msgspec.DecodeError):
            decode_candidate_snapshot(canonical_candidate_snapshot_bytes(short_preimage))

    def test_candidate_lineage_distinguishes_current_working_tree_legacy_and_drift(self) -> None:
        source, base = self.repository()
        (source / "tracked.txt").write_text("candidate\n", encoding="utf-8")
        observed = read_working_tree_candidate(source)
        _snapshot, context, _encoded = self.snapshot_context()
        snapshot = WorkingTreeCandidateSnapshot(
            "pinboard-candidate-snapshot/v2",
            "attempt-1",
            "item-1",
            observed.identity,
            "main",
            base,
            base,
            SQLITE_NOW.isoformat(),
            observed.diff,
        )
        evidence = CandidateSnapshotEvidence(snapshot, _evidence_reference(context.reference), context.receipt, None)

        self.assertEqual(
            query_models.CandidateLineage.WORKING_TREE_CURRENT,
            candidate_evidence.observe_candidate_lineage(source, evidence),
        )
        (source / "tracked.txt").write_text("drifted\n", encoding="utf-8")
        self.assertEqual(
            query_models.CandidateLineage.DRIFTED,
            candidate_evidence.observe_candidate_lineage(source, evidence),
        )

        self.git(source, "switch", "--detach", "HEAD")
        self.assertEqual(
            query_models.CandidateLineage.DRIFTED,
            candidate_evidence.observe_candidate_lineage(source, evidence),
        )
        self.git(source, "switch", "-c", "other")
        self.assertEqual(
            query_models.CandidateLineage.DRIFTED,
            candidate_evidence.observe_candidate_lineage(source, evidence),
        )

        with patch(
            "pinboard.adapters.candidate_evidence.root.observe_candidate_checkout_identity",
            side_effect=RootError(RootErrorCode.PROJECT_GIT_CHECKOUT_UNAVAILABLE, "unavailable"),
        ):
            failed = candidate_evidence.observe_candidate_lineage(source, evidence)
        self.assertIsInstance(failed, DecisionFailure)
        assert isinstance(failed, DecisionFailure)
        self.assertIn("Cannot reobserve", failed.message)

    def test_reviewed_working_tree_becomes_same_clean_commit(self) -> None:
        source, base = self.repository()
        self.git(
            source,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "--allow-empty",
            "-m",
            "later preimage",
        )
        preimage = self.git(source, "rev-parse", "HEAD")
        self.assertNotEqual(base, preimage)
        tracked = source / "tracked.txt"
        tracked.write_text("reviewed\n", encoding="utf-8")
        observed = read_working_tree_candidate(source)
        _snapshot, context, _encoded = self.snapshot_context()
        snapshot = WorkingTreeCandidateSnapshot(
            "pinboard-candidate-snapshot/v2",
            "attempt-1",
            "item-1",
            observed.identity,
            "main",
            preimage,
            base,
            SQLITE_NOW.isoformat(),
            observed.diff,
        )
        evidence = CandidateSnapshotEvidence(snapshot, _evidence_reference(context.reference), context.receipt, None)
        self.git(source, "add", "tracked.txt")
        self.git(source, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "reviewed change")
        self.assertEqual(
            query_models.CandidateLineage.COMMIT_CURRENT, candidate_evidence.observe_candidate_lineage(source, evidence)
        )
        head = self.git(source, "rev-parse", "HEAD")
        with (
            patch(
                "pinboard.adapters.files.root.subprocess.run",
                side_effect=[
                    subprocess.CompletedProcess(["git"], 0, f"{head}\n{preimage}", ""),
                    subprocess.CompletedProcess(["git"], 0, b"", b""),
                    subprocess.CompletedProcess(["git"], 1, b"", b""),
                ],
            ),
            self.assertRaises(RootError) as unreadable_diff,
        ):
            read_current_head_candidate(source, head, preimage, excluded_untracked_paths=())
        self.assertIn(f"comparison revision '{preimage}'", str(unreadable_diff.exception))
        self.assertNotIn(base, str(unreadable_diff.exception))
        with patch(
            "pinboard.adapters.candidate_evidence.root.read_current_head_candidate",
            side_effect=RootError(RootErrorCode.PROJECT_GIT_CHECKOUT_UNAVAILABLE, "diff unavailable"),
        ):
            unavailable = candidate_evidence.observe_candidate_lineage(source, evidence)
        self.assertIsInstance(unavailable, DecisionFailure)
        assert isinstance(unavailable, DecisionFailure)
        self.assertIn("diff unavailable", unavailable.message)

        tracked.write_text("dirty\n", encoding="utf-8")
        self.assertEqual(
            query_models.CandidateLineage.DRIFTED, candidate_evidence.observe_candidate_lineage(source, evidence)
        )
        self.git(source, "restore", "tracked.txt")
        self.git(source, "switch", "-c", "other")
        self.assertEqual(
            query_models.CandidateLineage.DRIFTED, candidate_evidence.observe_candidate_lineage(source, evidence)
        )
        self.git(source, "switch", "main")
        tracked.write_text("different\n", encoding="utf-8")
        self.git(source, "add", "tracked.txt")
        self.git(
            source, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "different change"
        )
        self.assertEqual(
            query_models.CandidateLineage.DRIFTED, candidate_evidence.observe_candidate_lineage(source, evidence)
        )

    def test_opaque_submission_history_cannot_cover_a_live_missing_snapshot(self) -> None:
        state = complete_sqlite_state()
        candidate = "working-tree-sha256:" + "0" * 64
        legacy_receipt = replace(
            state.transition_receipts[0],
            action_id=ActionId("submit-review:work-a-1"),
            action_kind=decision_models.ActionKind.SUBMIT_REVIEW,
            artifact_ref_id=None,
            input_schema="decision/v1",
            input_payload=work_models.CanonicalJson(b"{}"),
            outcome_schema="transition-receipt/v1",
            outcome_payload=work_models.CanonicalJson(
                history.encode_transition_receipt_outcome(
                    evidence=None,
                    outcome="submit-review",
                    candidate=candidate,
                )
            ),
        )
        historical = replace(state, transition_receipts=(legacy_receipt,))

        self.assertEqual((), validate_candidate_snapshot_history(historical, {}, {}))
        opaque = replace(legacy_receipt, outcome_payload=work_models.CanonicalJson(b'{"retained":"opaque history"}'))
        self.assertEqual(
            (), validate_candidate_snapshot_history(replace(historical, transition_receipts=(opaque,)), {}, {})
        )

        attempt = historical.lifecycle.attempts[0]
        live_attempt = replace(
            attempt,
            state=work_models.AttemptState.REVIEW,
            candidate_revision=candidate,
            candidate_recorded_at=SQLITE_NOW,
        )
        live = replace(
            historical,
            lifecycle=replace(historical.lifecycle, attempts=(live_attempt,)),
        )
        with self.assertRaisesRegex(ValueError, "live review attempt lacks"):
            validate_candidate_snapshot_history(live, {}, {})

        mismatched = replace(
            live,
            lifecycle=replace(
                live.lifecycle,
                attempts=(replace(live_attempt, candidate_revision="working-tree-sha256:" + "1" * 64),),
            ),
        )
        with self.assertRaisesRegex(ValueError, "live review attempt lacks"):
            validate_candidate_snapshot_history(mismatched, {}, {})

    def test_snapshot_verification_rejects_each_uncorrelated_source(self) -> None:
        snapshot, context, encoded = self.snapshot_context()
        evidence = verify_candidate_snapshot_context(context, None, encoded)
        self.assertEqual(snapshot, evidence.snapshot)

        receipt = context.receipt
        reference = context.reference
        bad_input = msgspec.json.encode(
            CandidateSnapshotReceiptInput(snapshot.candidate, int(reference.artifact_ref_id) + 1),
            order="sorted",
        )
        wrong_outcome = history.encode_transition_receipt_outcome(
            evidence=None,
            outcome="continue",
            candidate=snapshot.candidate,
        )
        failures = (
            (replace(context, receipt=replace(receipt, artifact_ref_id=None)), None, encoded),
            (replace(context, receipt=replace(receipt, input_schema="wrong/v1")), None, encoded),
            (
                replace(context, receipt=replace(receipt, input_payload=work_models.CanonicalJson(bad_input))),
                None,
                encoded,
            ),
            (context, "working-tree-sha256:" + "1" * 64, encoded),
            (replace(context, reference=replace(reference, kind=work_models.ArtifactKind.BRIEF)), None, encoded),
            (context, None, encoded + b"x"),
            (
                replace(
                    context,
                    receipt=replace(receipt, outcome_payload=work_models.CanonicalJson(wrong_outcome)),
                ),
                None,
                encoded,
            ),
            (replace(context, attempt_id=AttemptId("other-attempt")), None, encoded),
            (
                replace(
                    context,
                    state=work_models.AttemptState.REVIEW,
                    candidate_revision=snapshot.candidate,
                    candidate_recorded_at=SQLITE_NOW,
                    base_revision="different accepted base",
                ),
                None,
                encoded,
            ),
            (
                replace(
                    context,
                    state=work_models.AttemptState.REVIEW,
                    candidate_revision=snapshot.candidate,
                    candidate_recorded_at=SQLITE_NOW + timedelta(seconds=1),
                ),
                None,
                encoded,
            ),
        )
        for invalid_context, candidate, value in failures:
            with self.subTest(context=invalid_context), self.assertRaises((ValueError, msgspec.ValidationError)):
                verify_candidate_snapshot_context(invalid_context, candidate, value)

    def test_snapshot_history_rejects_missing_and_orphaned_relationships(self) -> None:
        _snapshot, context, encoded = self.snapshot_context()
        state = complete_sqlite_state()
        correlated = replace(
            state,
            artifact_references=(context.reference,),
            transition_receipts=(context.receipt,),
        )
        self.assertEqual(
            1, len(validate_candidate_snapshot_history(correlated, {context.reference.artifact_ref_id: encoded}, {}))
        )

        missing = (
            replace(correlated, lifecycle=replace(correlated.lifecycle, attempts=())),
            replace(correlated, artifact_references=()),
        )
        for invalid in missing:
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "missing its attempt"):
                validate_candidate_snapshot_history(invalid, {}, {})
        with self.assertRaisesRegex(ValueError, "Every review submission"):
            validate_candidate_snapshot_history(
                replace(correlated, transition_receipts=(replace(context.receipt, input_schema="unknown/v1"),)),
                {},
                {},
            )
        with self.assertRaisesRegex(ValueError, "not linked from review history"):
            validate_candidate_snapshot_history(
                replace(correlated, transition_receipts=(), lifecycle=replace(correlated.lifecycle, attempts=())),
                {context.reference.artifact_ref_id: encoded},
                {},
            )

    def test_working_tree_snapshot_is_canonical_and_restores_with_index(self) -> None:
        source, base = self.repository()
        (source / "tracked.txt").write_text("candidate\n", encoding="utf-8")
        with historical_candidate_diffs("7"):
            observed = read_working_tree_candidate(source)
        snapshot = WorkingTreeCandidateSnapshot(
            "pinboard-candidate-snapshot/v2",
            "attempt-1",
            "item-1",
            observed.identity,
            "main",
            base,
            base,
            "2026-09-15T20:00:00+00:00",
            observed.diff,
        )
        encoded = canonical_candidate_snapshot_bytes(snapshot)
        self.assertEqual(snapshot, decode_candidate_snapshot(encoded))
        self.assertIn("attempt-1-candidate-snapshot-", candidate_snapshot_key(snapshot))

        target = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.git(target.parent, "clone", "--quiet", str(source), str(target))
        restored = restore_working_tree_candidate(
            target,
            expected_branch="main",
            preimage_revision=base,
            candidate=snapshot.candidate,
            diff=snapshot.diff,
            excluded_untracked_paths=(),
        )
        self.assertEqual(CandidateRestoreSuccess(True, snapshot.candidate), restored)
        self.assertNotEqual(snapshot.candidate, read_working_tree_candidate(target).identity)
        self.assertEqual(
            "dirty-working-tree",
            self.rejection(
                restore_working_tree_candidate(
                    target,
                    expected_branch="main",
                    preimage_revision=base,
                    candidate="working-tree-state-sha256:" + "0" * 64,
                    diff=snapshot.diff,
                    excluded_untracked_paths=(),
                )
            ).reason,
        )
        self.assertIn("M  tracked.txt", self.git(target, "status", "--short"))
        (target / "untracked.txt").write_text("dirty\n", encoding="utf-8")
        self.assertEqual(
            "dirty-working-tree",
            self.rejection(
                restore_working_tree_candidate(
                    target,
                    expected_branch="main",
                    preimage_revision=base,
                    candidate=snapshot.candidate,
                    diff=snapshot.diff,
                    excluded_untracked_paths=(),
                )
            ).reason,
        )
        (target / "untracked.txt").unlink()
        self.assertEqual(
            CandidateRestoreSuccess(False, snapshot.candidate),
            restore_working_tree_candidate(
                target,
                expected_branch="main",
                preimage_revision=base,
                candidate=snapshot.candidate,
                diff=snapshot.diff,
                excluded_untracked_paths=(),
            ),
        )

    def test_retired_patch_only_snapshot_cannot_decode_or_authorize_restore(self) -> None:
        snapshot, context, _encoded = self.snapshot_context()
        retired = msgspec.to_builtins(snapshot)
        retired["schema"] = "pinboard-candidate-snapshot/v1"
        retired["candidate"] = f"working-tree-sha256:{hashlib.sha256(snapshot.diff).hexdigest()}"
        encoded = msgspec.json.encode(retired, order="sorted")
        with self.assertRaises(msgspec.DecodeError):
            decode_candidate_snapshot(encoded)
        reference = replace(
            context.reference, content_sha256=hashlib.sha256(encoded).hexdigest(), size_bytes=len(encoded)
        )
        receipt = replace(context.receipt, input_schema="pinboard-candidate-snapshot/v1")
        context = replace(context, reference=reference, receipt=receipt)
        with patch("pinboard.adapters.candidate_evidence.read_reference", return_value=encoded):
            rejected = candidate_evidence.read_candidate_evidence_from_context(Path("/unused"), context, None)
        self.assertIsInstance(rejected, DecisionFailure)

    def test_working_tree_restore_rejects_each_unsafe_precondition_and_reports_changed_failure(self) -> None:
        source, base = self.repository()
        (source / "tracked.txt").write_text("candidate\n", encoding="utf-8")
        observed = read_working_tree_candidate(source)
        target = self.clone(source)

        self.assertEqual(
            "wrong-branch",
            self.rejection(
                restore_working_tree_candidate(
                    target,
                    expected_branch="other",
                    preimage_revision=base,
                    candidate=observed.identity,
                    diff=observed.diff,
                    excluded_untracked_paths=(),
                )
            ).reason,
        )
        self.assertEqual(
            "wrong-head",
            self.rejection(
                restore_working_tree_candidate(
                    target,
                    expected_branch="main",
                    preimage_revision="0" * 40,
                    candidate=observed.identity,
                    diff=observed.diff,
                    excluded_untracked_paths=(),
                )
            ).reason,
        )
        (target / "untracked.txt").write_text("dirty\n", encoding="utf-8")
        self.assertEqual(
            "dirty-working-tree",
            self.rejection(
                restore_working_tree_candidate(
                    target,
                    expected_branch="main",
                    preimage_revision=base,
                    candidate=observed.identity,
                    diff=observed.diff,
                    excluded_untracked_paths=(),
                )
            ).reason,
        )
        (target / "untracked.txt").unlink()
        invalid_diff = b"not a patch\n"
        self.assertEqual(
            "patch-rejected",
            self.rejection(
                restore_working_tree_candidate(
                    target,
                    expected_branch="main",
                    preimage_revision=base,
                    candidate=f"working-tree-sha256:{hashlib.sha256(invalid_diff).hexdigest()}",
                    diff=invalid_diff,
                    excluded_untracked_paths=(),
                )
            ).reason,
        )

        with (
            patch("pinboard.adapters.files.root.observe_checkout_identity", return_value=("main", base)),
            patch("pinboard.adapters.files.root._working_tree_status", return_value=b""),
            patch(
                "pinboard.adapters.files.root.read_working_tree_candidate",
                side_effect=(WorkingTreeCandidate("empty", base, b""), WorkingTreeCandidate("empty", base, b"")),
            ),
            patch(
                "pinboard.adapters.files.root.subprocess.run",
                return_value=subprocess.CompletedProcess(["git", "apply"], 0, b"", b""),
            ),
        ):
            failed = restore_working_tree_candidate(
                target,
                expected_branch="main",
                preimage_revision=base,
                candidate=observed.identity,
                diff=observed.diff,
                excluded_untracked_paths=(),
            )
        assert isinstance(failed, CandidateRestoreVerificationFailure)
        self.assertIn("did not produce the exact snapshot", failed.message)

    def test_commit_snapshot_fast_forwards_only_from_exact_clean_preimage(self) -> None:
        source, base = self.repository()
        (source / "tracked.txt").write_text("candidate\n", encoding="utf-8")
        self.git(source, "add", "tracked.txt")
        self.git(source, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "candidate")
        candidate = self.git(source, "rev-parse", "HEAD")
        diff = subprocess.run(
            ["git", "diff", "--binary", base, candidate, "--"], cwd=source, check=True, capture_output=True
        ).stdout
        snapshot = CommitCandidateSnapshot(
            "pinboard-candidate-snapshot/v1",
            "attempt-1",
            "item-1",
            candidate,
            "main",
            base,
            base,
            "2026-09-15T20:00:00+00:00",
            diff,
        )
        self.assertEqual(snapshot, decode_candidate_snapshot(canonical_candidate_snapshot_bytes(snapshot)))
        _working_snapshot, context, _encoded = self.snapshot_context()
        evidence = CandidateSnapshotEvidence(snapshot, _evidence_reference(context.reference), context.receipt, None)
        self.assertEqual(
            query_models.CandidateLineage.COMMIT_CURRENT,
            candidate_evidence.observe_candidate_lineage(source, evidence),
        )
        (source / "tracked.txt").write_text("dirty\n", encoding="utf-8")
        self.assertEqual(
            query_models.CandidateLineage.DRIFTED,
            candidate_evidence.observe_candidate_lineage(source, evidence),
        )
        (source / "tracked.txt").write_text("candidate\n", encoding="utf-8")

        target = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.git(source, "worktree", "add", "--detach", str(target), base)
        self.git(target, "switch", "-c", "restore-main")
        rejected = restore_commit_candidate(
            target,
            expected_branch="main",
            preimage_revision=base,
            accepted_base_revision=base,
            candidate=candidate,
            diff=diff,
            excluded_untracked_paths=(),
        )
        self.assertIsInstance(rejected, CandidateRestoreRejection)

        self.git(
            source,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "--allow-empty",
            "-m",
            "later",
        )
        self.assertEqual(
            query_models.CandidateLineage.DRIFTED,
            candidate_evidence.observe_candidate_lineage(source, evidence),
        )

    def test_commit_restore_rejects_every_unsafe_candidate_shape(self) -> None:
        source, base = self.repository()
        (source / "tracked.txt").write_text("candidate\n", encoding="utf-8")
        self.git(source, "add", "tracked.txt")
        self.git(source, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "candidate")
        candidate = self.git(source, "rev-parse", "HEAD")
        diff = subprocess.run(
            ["git", "diff", "--binary", base, candidate, "--"], cwd=source, check=True, capture_output=True
        ).stdout
        target = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.git(source, "worktree", "add", "--detach", str(target), base)
        self.git(target, "switch", "-c", "restore-matrix")

        def restore(
            *,
            expected_branch: str = "restore-matrix",
            candidate_revision: str = candidate,
            candidate_diff: bytes = diff,
        ) -> CandidateRestoreResult:
            return restore_commit_candidate(
                target,
                expected_branch=expected_branch,
                preimage_revision=base,
                accepted_base_revision=base,
                candidate=candidate_revision,
                diff=candidate_diff,
                excluded_untracked_paths=(),
            )

        self.assertEqual("wrong-branch", self.rejection(restore(expected_branch="other")).reason)
        (target / "untracked.txt").write_text("dirty\n", encoding="utf-8")
        self.assertEqual("dirty-working-tree", self.rejection(restore()).reason)
        (target / "untracked.txt").unlink()
        self.git(target, "checkout", "--detach", base)
        (target / "tracked.txt").write_text("divergent\n", encoding="utf-8")
        self.git(target, "add", "tracked.txt")
        self.git(target, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "divergent")
        self.git(target, "switch", "-C", "restore-matrix")
        self.assertEqual("wrong-head", self.rejection(restore()).reason)
        self.git(target, "reset", "--hard", base)
        self.assertEqual("missing-commit", self.rejection(restore(candidate_revision="0" * 40)).reason)
        self.assertEqual("candidate-diff-mismatch", self.rejection(restore(candidate_diff=b"wrong\n")).reason)

        with (
            patch("pinboard.adapters.files.root.observe_checkout_identity", return_value=("restore-matrix", base)),
            patch("pinboard.adapters.files.root._working_tree_status", return_value=b""),
            patch("pinboard.adapters.files.root._git_bytes", return_value=diff),
            patch(
                "pinboard.adapters.files.root.subprocess.run",
                side_effect=(
                    subprocess.CompletedProcess(["git", "cat-file"], 0, b"", b""),
                    subprocess.CompletedProcess(["git", "merge-base"], 0, b"", b""),
                    subprocess.CompletedProcess(["git", "merge"], 1, b"", b"rejected"),
                ),
            ),
        ):
            self.assertEqual("fast-forward-rejected", self.rejection(restore()).reason)

        observed = restore()
        self.assertEqual(CandidateRestoreSuccess(True, candidate), observed)
        self.assertEqual(CandidateRestoreSuccess(False, candidate), restore())
        self.git(target, "reset", "--hard", base)
        with (
            patch(
                "pinboard.adapters.files.root.observe_checkout_identity",
                side_effect=(("restore-matrix", base), ("restore-matrix", base)),
            ),
        ):
            failed = restore()
        assert isinstance(failed, CandidateRestoreVerificationFailure)
        self.assertIn("did not produce the exact clean commit", failed.message)

    def test_review_candidate_observation_covers_supported_candidate_shapes(self) -> None:
        store = self.initialized_store()
        checkout = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        attempt_id = AttemptId("work-a-1")
        root_error = RootError(RootErrorCode.PROJECT_GIT_CHECKOUT_UNAVAILABLE, "unavailable")

        missing = decision_models.SubmitReviewCommand(
            action(decision_models.SubmitReviewAction, AttemptId("missing")),
            work_models.SubmitReviewInput(CandidateId("commit")),
        )
        artifacts = ArtifactRepository(resolve_durable_roots(checkout))
        self.assertIsInstance(
            lifecycle_artifacts._submit_review(checkout, store, artifacts, missing, SQLITE_NOW, lambda: SQLITE_NOW),
            DecisionFailure,
        )

        context = store.read_attempt_context(attempt_id)
        assert isinstance(context, query_models.NonterminalAttemptContextFacts)

        def observe(
            command: decision_models.SubmitReviewCommand,
        ) -> DecisionResult[CandidateSnapshot, Literal[DecisionFailureCode.TRANSITION_INPUT_INVALID]]:
            return lifecycle_artifacts._observe_review_candidate(
                checkout, store, context, work_models.CheckoutSelection.MAIN, command, SQLITE_NOW
            )

        bound_base = "a" * 40
        working_candidate = working_tree_identity(bound_base, b"diff")
        working = decision_models.SubmitReviewCommand(
            action(decision_models.SubmitReviewAction, attempt_id),
            work_models.SubmitReviewInput(CandidateId(working_candidate)),
        )
        past_base_candidate = working_tree_identity("head", b"diff")
        past_base = decision_models.SubmitReviewCommand(
            action(decision_models.SubmitReviewAction, attempt_id),
            work_models.SubmitReviewInput(CandidateId(past_base_candidate)),
        )
        committed = decision_models.SubmitReviewCommand(
            action(decision_models.SubmitReviewAction, attempt_id),
            work_models.SubmitReviewInput(CandidateId("commit")),
        )

        with patch.object(lifecycle_artifacts, "observe_checkout_identity", side_effect=root_error):
            self.assertIsInstance(
                observe(committed),
                DecisionFailure,
            )
        with patch.object(lifecycle_artifacts, "observe_checkout_identity", return_value=("wrong", "head")):
            self.assertIsInstance(
                observe(committed),
                DecisionFailure,
            )

        observed_identity = ("codex/work-a", "head")
        with (
            patch.object(lifecycle_artifacts, "observe_checkout_identity", return_value=observed_identity),
            patch.object(lifecycle_artifacts, "read_working_tree_candidate", side_effect=root_error),
        ):
            self.assertIsInstance(
                observe(working),
                DecisionFailure,
            )
        with (
            patch.object(lifecycle_artifacts, "observe_checkout_identity", return_value=observed_identity),
            patch.object(
                lifecycle_artifacts,
                "read_working_tree_candidate",
                return_value=WorkingTreeCandidate("working-tree-state-sha256:" + "1" * 64, bound_base, b"diff"),
            ),
            patch.object(store, "read_bound_base_commit", return_value=bound_base),
        ):
            stale = observe(working)
            assert isinstance(stale, DecisionFailure)
            self.assertIn("Supplied candidate identity differs", stale.message)
        with (
            patch.object(lifecycle_artifacts, "observe_checkout_identity", return_value=observed_identity),
            patch.object(
                lifecycle_artifacts,
                "read_working_tree_candidate",
                return_value=WorkingTreeCandidate(working_candidate, bound_base, b"diff"),
            ),
            patch.object(store, "read_bound_base_commit", return_value=bound_base),
        ):
            snapshot = observe(working)
        self.assertIsInstance(snapshot, WorkingTreeCandidateSnapshot)
        assert isinstance(snapshot, WorkingTreeCandidateSnapshot)
        self.assertEqual(bound_base, snapshot.preimage_revision)
        with (
            patch.object(lifecycle_artifacts, "observe_checkout_identity", return_value=observed_identity),
            patch.object(
                lifecycle_artifacts,
                "read_working_tree_candidate",
                return_value=WorkingTreeCandidate(past_base_candidate, "head", b"diff"),
            ),
            patch.object(store, "read_bound_base_commit", return_value=bound_base),
        ):
            refused = observe(past_base)
        assert isinstance(refused, DecisionFailure) and refused.details is not None
        self.assertIn(f"HEAD head differs from the bound comparison commit {bound_base}", refused.message)
        self.assertEqual(
            (RetryDisposition.CORRECT_INPUT, EffectDisposition.UNCHANGED),
            (refused.details.retry, refused.details.effect),
        )

        commit_observations = (
            (CurrentHeadCandidate("commit", bound_base, b"diff"), CommitCandidateSnapshot),
            (DifferentHeadCandidate("commit", "other"), DecisionFailure),
            (DirtyHeadCandidate("commit"), DecisionFailure),
        )
        for observation, expected_type in commit_observations:
            with (
                self.subTest(observation=observation),
                patch.object(lifecycle_artifacts, "observe_checkout_identity", return_value=observed_identity),
                patch.object(lifecycle_artifacts, "read_current_head_candidate", return_value=observation),
            ):
                result = observe(committed)
                self.assertIsInstance(result, expected_type)
        with (
            patch.object(lifecycle_artifacts, "observe_checkout_identity", return_value=observed_identity),
            patch.object(lifecycle_artifacts, "read_current_head_candidate", side_effect=root_error),
        ):
            self.assertIsInstance(
                observe(committed),
                DecisionFailure,
            )

    def test_candidate_restore_reports_every_supported_outcome(self) -> None:
        store = self.initialized_store()
        checkout = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        work_root = checkout
        snapshot, context, _encoded = self.snapshot_context()
        evidence = CandidateSnapshotEvidence(snapshot, _evidence_reference(context.reference), context.receipt, None)

        self.assertIsInstance(
            candidate_evidence.restore_candidate(checkout, work_root, store, AttemptId("work-a-1"), snapshot.candidate),
            DecisionFailure,
        )
        with patch.object(candidate_evidence, "read_reference", return_value=b"invalid"):
            self.assertIsInstance(
                candidate_evidence.read_candidate_evidence_from_context(checkout, context, None), DecisionFailure
            )

        rejection = CandidateRestoreRejection("wrong-head", "branch", "head")
        root_error = RootError(RootErrorCode.PROJECT_GIT_CHECKOUT_UNAVAILABLE, "unavailable")
        mutated = CandidateRestoreVerificationFailure(RootErrorCode.PROJECT_GIT_ROOT_UNAVAILABLE, "changed")
        working_outcomes = (
            (rejection, DecisionFailure),
            (root_error, DecisionFailure),
            (mutated, DecisionFailure),
            (CandidateRestoreSuccess(True, snapshot.candidate), CandidateRestoreSuccess),
        )
        for outcome, expected_type in working_outcomes:
            with (
                self.subTest(outcome=outcome),
                patch.object(candidate_evidence, "read_candidate_evidence", return_value=evidence),
                patch.object(
                    candidate_evidence.root,
                    "restore_working_tree_candidate",
                    side_effect=outcome if isinstance(outcome, RootError) else None,
                    return_value=outcome if not isinstance(outcome, RootError) else None,
                ),
            ):
                result = candidate_evidence.restore_candidate(
                    checkout, work_root, store, AttemptId("work-a-1"), snapshot.candidate
                )
                self.assertIsInstance(result, expected_type)
                if outcome is mutated:
                    assert isinstance(result, DecisionFailure) and result.details is not None
                    self.assertEqual(EffectDisposition.COMMITTED, result.details.effect)
                    self.assertEqual((ChangedSurface.SOURCE_CHECKOUT,), result.details.changed_surfaces)

        commit = CommitCandidateSnapshot(
            "pinboard-candidate-snapshot/v1",
            snapshot.attempt_id,
            snapshot.item_id,
            "b" * 40,
            snapshot.branch,
            snapshot.preimage_revision,
            snapshot.accepted_base_revision,
            snapshot.recorded_at,
            b"diff",
        )
        commit_evidence = CandidateSnapshotEvidence(
            commit, _evidence_reference(context.reference), context.receipt, None
        )
        with (
            patch.object(candidate_evidence, "read_candidate_evidence", return_value=commit_evidence),
            patch.object(
                candidate_evidence.root,
                "restore_commit_candidate",
                return_value=CandidateRestoreSuccess(False, commit.candidate),
            ) as restore,
        ):
            self.assertEqual(
                CandidateRestoreSuccess(False, commit.candidate),
                candidate_evidence.restore_candidate(
                    checkout, work_root, store, AttemptId("work-a-1"), commit.candidate
                ),
            )
            restore.assert_called_once()

    @patch.object(lifecycle_artifacts, "current_attempt_work_brief_identity", return_value=None)
    @patch.object(lifecycle_artifacts, "read_current_attempt_brief", return_value=example_work_brief())
    def test_review_snapshot_publication_preserves_partial_effects(self, *_brief_mocks: object) -> None:
        store = self.initialized_store()
        checkout = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        artifacts = ArtifactRepository(resolve_durable_roots(checkout))
        command = decision_models.SubmitReviewCommand(
            action(decision_models.SubmitReviewAction, AttemptId("work-a-1")),
            work_models.SubmitReviewInput(CandidateId("candidate")),
        )
        snapshot, _context, encoded = self.snapshot_context()
        reference = ArtifactRef(
            work_models.ArtifactKind.EVIDENCE,
            candidate_snapshot_key(snapshot),
            1,
            "artifacts/evidence/candidate/1.json",
            hashlib.sha256(encoded).hexdigest(),
            len(encoded),
        )
        decision_failure = DecisionFailure(DecisionFailureCode.ACTION_NOT_AVAILABLE, "not available", None)
        file_error = FileIOError(FileIOErrorCode.DIRECTORY_SYNC_FAILED, "failed")

        with patch.object(
            lifecycle_artifacts,
            "_observe_review_candidate",
            return_value=decision_failure,
        ):
            self.assertIsInstance(
                lifecycle_artifacts._submit_review(checkout, store, artifacts, command, SQLITE_NOW, lambda: SQLITE_NOW),
                DecisionFailure,
            )

        publication_error = ArtifactWriteFailure(
            reference.selector,
            ArtifactWriteCause(file_error.code, str(file_error)),
            PublishedFailureDetails(
                (FailureFact("published_artifact_selector", reference.selector),),
                (),
                (ChangedSurface.IMMUTABLE_ARTIFACT,),
                (),
                AggregateViewScope.BOARD_ONLY,
                RetryDisposition.DO_NOT_RETRY,
            ),
        )
        with (
            patch.object(lifecycle_artifacts, "_observe_review_candidate", return_value=snapshot),
            patch.object(ArtifactRepository, "publish", return_value=publication_error),
        ):
            self.assertIsInstance(
                lifecycle_artifacts._submit_review(checkout, store, artifacts, command, SQLITE_NOW, lambda: SQLITE_NOW),
                lifecycle_artifacts.PublishedTransitionFailure,
            )
        unexpected = RuntimeError("failed")
        with (
            patch.object(lifecycle_artifacts, "_observe_review_candidate", return_value=snapshot),
            patch.object(ArtifactRepository, "publish", side_effect=unexpected),
            self.assertRaises(RuntimeError),
        ):
            lifecycle_artifacts._submit_review(checkout, store, artifacts, command, SQLITE_NOW, lambda: SQLITE_NOW)

        for created in (False, True):
            with (
                self.subTest(created=created),
                patch.object(lifecycle_artifacts, "_observe_review_candidate", return_value=snapshot),
                patch.object(ArtifactRepository, "publish", return_value=ArtifactPublication(reference, created)),
                patch.object(
                    lifecycle_artifacts.service,
                    "decide_and_commit_review_submission",
                    return_value=decision_failure,
                ),
            ):
                result = lifecycle_artifacts._submit_review(
                    checkout, store, artifacts, command, SQLITE_NOW, lambda: SQLITE_NOW
                )
                assert isinstance(result, DecisionFailure)
                self.assertEqual(
                    EffectDisposition.COMMITTED if created else EffectDisposition.UNCHANGED,
                    result.details.effect if result.details is not None else EffectDisposition.UNCHANGED,
                )

        storage_error = StorageError(StorageErrorCode.OPERATION_FAILED, "failed")
        with (
            patch.object(lifecycle_artifacts, "_observe_review_candidate", return_value=snapshot),
            patch.object(ArtifactRepository, "publish", return_value=ArtifactPublication(reference, True)),
            patch.object(
                lifecycle_artifacts.service,
                "decide_and_commit_review_submission",
                side_effect=storage_error,
            ),
        ):
            self.assertIsInstance(
                lifecycle_artifacts._submit_review(checkout, store, artifacts, command, SQLITE_NOW, lambda: SQLITE_NOW),
                lifecycle_artifacts.PublishedTransitionFailure,
            )
        with (
            patch.object(lifecycle_artifacts, "_observe_review_candidate", return_value=snapshot),
            patch.object(ArtifactRepository, "publish", return_value=ArtifactPublication(reference, False)),
            patch.object(
                lifecycle_artifacts.service,
                "decide_and_commit_review_submission",
                side_effect=storage_error,
            ),
            self.assertRaises(StorageError),
        ):
            lifecycle_artifacts._submit_review(checkout, store, artifacts, command, SQLITE_NOW, lambda: SQLITE_NOW)


def _bind_base_alias(fixture: CheckpointFixture, alias: str) -> tuple[CheckpointFixture, int]:
    _git(fixture.project, "branch", alias, fixture.brief.base_revision)
    brief = msgspec.structs.replace(fixture.brief, artifact_revision=2, base_revision=alias)
    reference = _publish_brief(fixture, brief)
    rebound = _project_transition(
        fixture,
        "rebind-attempt",
        brief.attempt_id,
        {"branch": brief.branch, "base_revision": alias, "brief_artifact_ref_id": reference},
    )
    assert rebound["status"] == "committed" and "base_advance" not in rebound, rebound
    return replace(fixture, brief=brief), reference


class BoundBaseSnapshotTest(CheckpointPackageSupport):
    def test_bound_receipt_wins_over_a_full_width_spelling_for_another_git_object_format(self) -> None:
        template = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _git(template, "init", "--object-format=sha256", "-b", "codex/work-a")
        (template / ".git" / "info" / "exclude").write_text("/.pinboard/\n", encoding="utf-8")
        (template / "tracked.txt").write_text("base\n", encoding="utf-8")
        old_base = self.commit_all(template, "base")
        with patch.object(self, "_checkpoint_template", return_value=(template, old_base)):
            fixture = self.checkpoint_fixture(local=True, candidate_form="current-head", submitted=False)
        abridged = msgspec.structs.replace(fixture.brief, artifact_revision=2, base_revision=old_base[:40])
        same = _rebind_brief(fixture, abridged)
        self.assertEqual("committed", same["status"], same)
        self.assertNotIn("base_advance", same)

        new_base, _ = _advance_target_and_merge(
            fixture, base_revision=old_base, target_file="next-target.txt", target_content="new target\n"
        )
        replacement = msgspec.structs.replace(abridged, artifact_revision=3, base_revision=new_base)
        rebound = _rebind_brief(fixture, replacement)
        self.assertEqual("committed", rebound["status"], rebound)
        self.assertEqual(
            {
                "kind": "base-advance",
                "source": "rebind-attempt",
                "previous_base_revision": old_base,
                "accepted_base_revision": new_base,
            },
            rebound["base_advance"],
        )

    def test_commit_submission_freezes_the_comparison_without_inventing_an_earlier_binding(self) -> None:
        for legacy_snapshot in (False, True):
            with self.subTest(legacy_snapshot=legacy_snapshot):
                self.check_commit_comparison_after_alias_moves(legacy_snapshot=legacy_snapshot)

    def check_commit_comparison_after_alias_moves(self, *, legacy_snapshot: bool) -> None:
        fixture = self.checkpoint_fixture(local=True, candidate_form="current-head", submitted=False)
        old_base = fixture.brief.base_revision
        candidate = fixture.candidate_revision
        alias = "unresolved-at-rebind"
        brief = msgspec.structs.replace(fixture.brief, artifact_revision=2, base_revision=alias)
        rebound = _rebind_brief(fixture, brief)
        self.assertEqual("committed", rebound["status"], rebound)
        self.assertNotIn("base_advance", rebound)
        fixture = replace(fixture, brief=brief)
        _git(fixture.project, "branch", alias, candidate)
        observed = fixture.call_advertised_tool(
            "pinboard_candidate_observe",
            {"project_root": str(fixture.project), "work_root": str(fixture.work), "attempt_id": brief.attempt_id},
        )
        self.assertEqual("commit-required", _as_dict(observed["submission"])["kind"])
        self.assertIn("cannot be established", str(_as_dict(observed["submission"])["message"]))
        _git(fixture.project, "branch", "-f", alias, old_base)
        actual = read_current_head_candidate(fixture.project, candidate, old_base, excluded_untracked_paths=())
        assert isinstance(actual, CurrentHeadCandidate)

        if legacy_snapshot:
            # Exercise accepted predecessor bytes with an opaque preimage through the normal snapshot reader.
            with patch.object(
                lifecycle_artifacts,
                "read_current_head_candidate",
                return_value=replace(actual, preimage_revision=alias),
            ):
                submitted = _submit_candidate(fixture, candidate)
        else:
            submitted = _submit_candidate(fixture, candidate)
        self.assertEqual("committed", submitted["status"], submitted)
        _git(fixture.project, "branch", "-f", alias, candidate)
        attempt_id = AttemptId(brief.attempt_id)
        fresh = SQLiteWorkStore(fixture.work / "state.sqlite3")
        evidence = candidate_evidence.read_candidate_evidence(fixture.work, fresh, attempt_id, candidate)
        assert isinstance(evidence, CandidateSnapshotEvidence)
        context = fresh.read_attempt_context(attempt_id)
        assert isinstance(context, query_models.NonterminalAttemptContextFacts)
        self.assertEqual(alias, evidence.snapshot.accepted_base_revision)
        self.assertEqual(alias if legacy_snapshot else old_base, evidence.snapshot.preimage_revision)
        self.assertEqual(actual.diff, evidence.snapshot.diff)
        self.assertIsNone(
            fresh.read_bound_base_commit(
                attempt_id, context.brief_artifact_ref_id, alias, snapshot_ref_id=evidence.reference.artifact_ref_id
            )
        )
        expected_lineage = None if legacy_snapshot else query_models.CandidateLineage.COMMIT_CURRENT
        self.assertEqual(expected_lineage, candidate_evidence.observe_candidate_lineage(fixture.project, evidence))

        job = self.review_result(fixture, {"kind": "initial", "candidate_revision": candidate})
        self.assertEqual("ready", job["status"], job)
        packet = _as_dict(job["verification_packet"])
        self.assertEqual(["tracked.txt"], packet["changed_files"])
        self.assertEqual(not legacy_snapshot, packet["checkout_matches_candidate"])
        prompt = _read_bound_prompt(fixture, candidate, job)
        self.assertIn(f"Recorded preimage: {evidence.snapshot.preimage_revision}", prompt)
        if legacy_snapshot:
            self.assertIn("immutable comparison unavailable", prompt)

    def test_named_replacement_base_agrees_across_observation_readiness_and_submission(self) -> None:
        for same_head in (False, True):
            with self.subTest(same_head=same_head):
                self.check_named_replacement_candidate(same_head=same_head)

    def check_named_replacement_candidate(self, *, same_head: bool) -> None:
        fixture = self.checkpoint_fixture(candidate_form="current-head")
        reason = "Reassess the candidate on the replacement base."
        returned = _project_transition(fixture, "return-for-correction", fixture.brief.attempt_id, {"reason": reason})
        self.assertEqual("committed", returned["status"], returned)
        old_base = fixture.brief.base_revision
        bound_base = fixture.candidate_revision
        alias = "replacement-base"
        _git(fixture.project, "branch", alias, bound_base)
        replacement = msgspec.structs.replace(fixture.brief, artifact_revision=2, base_revision=alias)
        rebound = _rebind_brief(fixture, replacement)
        self.assertEqual("committed", rebound["status"], rebound)
        fixture = replace(fixture, brief=replacement)
        if not same_head:
            self.commit_all(fixture.project, "commit beyond the bound replacement base", "--allow-empty")
        head = _git(fixture.project, "rev-parse", "HEAD")
        _git(fixture.project, "branch", "-f", alias, old_base if same_head else head)
        (fixture.project / "tracked.txt").write_text("replacement candidate\n", encoding="utf-8")
        roots: JsonObject = {"project_root": str(fixture.project), "work_root": str(fixture.work)}
        observed = fixture.call_advertised_tool(
            "pinboard_candidate_observe", roots | {"attempt_id": replacement.attempt_id}
        )
        self.assertEqual("observed", observed["status"], observed)
        self.assertEqual(alias, observed["accepted_base_revision"])
        self.assertEqual(head, observed["preimage_revision"])
        self.assertEqual("submittable" if same_head else "commit-required", _as_dict(observed["submission"])["kind"])
        candidate = observed["candidate"]
        assert isinstance(candidate, str)
        ready = self.observe_replacement_readiness(fixture, _as_int(returned["history_id"]), reason, candidate)
        submitted = _submit_candidate(fixture, candidate)
        if not same_head:
            self.assertEqual("DISPATCH_BRIEF_REVIEW_STALE", ready["code"], ready)
            self.assertEqual("TRANSITION_INPUT_INVALID", submitted["code"], submitted)
            self.assertEqual(
                [{"field": "preimage_revision", "expected": bound_base, "observed": head}], ready["mismatches"]
            )
            self.assertEqual(ready["mismatches"], submitted["mismatches"])
            return
        self.assertEqual("replacement-ready", ready["status"], ready)
        self.assertEqual(candidate, ready["candidate_revision"])
        self.assertEqual("committed", submitted["status"], submitted)
        current = SQLiteWorkStore(fixture.work / "state.sqlite3").read_candidate_snapshot_context(
            AttemptId(replacement.attempt_id)
        )
        assert current is not None
        snapshot = verify_candidate_snapshot_context(
            current, candidate, (fixture.work / current.reference.selector).read_bytes()
        ).snapshot
        self.assertEqual((alias, bound_base), (snapshot.accepted_base_revision, snapshot.preimage_revision))

    def test_isolated_replacement_certifies_only_current_clean_head(self) -> None:
        fixture = self.checkpoint_fixture(checkout_selection=work_models.CheckoutSelection.ISOLATED)
        reason = "Reassess the candidate on the replacement base."
        returned = _project_transition(fixture, "return-for-correction", fixture.brief.attempt_id, {"reason": reason})
        self.assertEqual("committed", returned["status"], returned)
        history_id = _as_int(returned["history_id"])
        _git(fixture.project, "restore", "tracked.txt")
        base = self.commit_all(fixture.project, "advance the accepted base", "--allow-empty")
        replacement = msgspec.structs.replace(fixture.brief, artifact_revision=2, base_revision=base)
        rebound = _rebind_brief(fixture, replacement)
        self.assertEqual("committed", rebound["status"], rebound)
        fixture = replace(fixture, brief=replacement)
        before = fixture.store.validated_snapshot()
        artifacts = sorted((fixture.work / "artifacts").rglob("*"))
        (fixture.project / "tracked.txt").write_text("replacement candidate\n", encoding="utf-8")
        observed = read_working_tree_candidate(fixture.project)
        self.assertEqual(base, observed.preimage_revision)
        refused = self.observe_replacement_readiness(fixture, history_id, reason, observed.identity)
        self.assertEqual(
            ("DISPATCH_BRIEF_REVIEW_STALE", "unchanged", [], []),
            (refused["code"], refused["effect"], refused["changed_surfaces"], refused["mismatches"]),
        )
        self.assertIn(base, str(refused["message"]))
        self.assertIn("Commit the tracked changes", str(refused["message"]))
        self.assertIn("independent assessment of the clean HEAD", str(refused["message"]))

        head = self.commit_all(fixture.project, "commit the independently assessed replacement")
        stale = self.observe_replacement_readiness(fixture, history_id, reason, base)
        self.assertEqual(
            ("DISPATCH_BRIEF_REVIEW_STALE", "unchanged", []),
            (stale["code"], stale["effect"], stale["changed_surfaces"]),
        )
        self.assertIn("independently assess its full clean HEAD commit", str(stale["message"]))
        self.assertEqual([{"field": "current_candidate", "expected": base, "observed": head}], stale["mismatches"])
        self.assertEqual(before, SQLiteWorkStore(fixture.work / "state.sqlite3").validated_snapshot())
        self.assertEqual(artifacts, sorted((fixture.work / "artifacts").rglob("*")))

        ready = self.observe_replacement_readiness(fixture, history_id, reason, head)
        self.assertEqual(("replacement-ready", head), (ready["status"], ready["candidate_revision"]), ready)
        submitted = _submit_candidate(fixture, head)
        self.assertEqual("committed", submitted["status"], submitted)

    def test_isolated_early_replacement_requires_the_bound_followup_preimage(self) -> None:
        fixture = self.checkpoint_fixture(
            checkout_selection=work_models.CheckoutSelection.ISOLATED, candidate_form="current-head"
        )
        reason = "Finish the incomplete behavior after landing."
        returned = _project_transition(fixture, "return-for-correction", fixture.brief.attempt_id, {"reason": reason})
        self.assertEqual("committed", returned["status"], returned)
        history_id = _as_int(returned["history_id"])
        _git(fixture.project, "switch", "-c", "main")
        (fixture.project / "target-only.txt").write_text("unrelated target advance\n", encoding="utf-8")
        preimage = self.commit_all(fixture.project, "Unrelated target advance")
        _git(fixture.project, "switch", "-c", "follow-up")
        brief = msgspec.structs.replace(fixture.brief, artifact_revision=2, branch="follow-up")
        rebound = _project_transition(
            fixture,
            "rebind-attempt",
            brief.attempt_id,
            {
                "branch": brief.branch,
                "base_revision": brief.base_revision,
                "brief_artifact_ref_id": _publish_brief(fixture, brief),
                "early_landing": {
                    "target": "main",
                    "pre_landing_revision": brief.base_revision,
                    "landed_revision": fixture.candidate_revision,
                    "pre_landing_depth": 2,
                    "landed_depth": 1,
                    "followup_preimage": preimage,
                    "operator_observation": None,
                },
            },
        )
        self.assertEqual("committed", rebound["status"], rebound)
        fixture = replace(fixture, brief=brief)

        observation_input: JsonObject = {
            "project_root": str(fixture.project),
            "work_root": str(fixture.work),
            "attempt_id": brief.attempt_id,
        }
        _git(fixture.project, "reset", "--hard", brief.base_revision)
        (fixture.project / "divergent.txt").write_text("An unbound candidate change.\n", encoding="utf-8")
        divergent = self.commit_all(fixture.project, "Commit outside the bound follow-up preimage")
        observed = fixture.call_advertised_tool("pinboard_candidate_observe", observation_input)
        stale = self.observe_replacement_readiness(fixture, history_id, reason, divergent)
        submitted = _submit_candidate(fixture, divergent)
        for result, code in (
            (observed, "CANDIDATE_CONTEXT_UNAVAILABLE"),
            (stale, "DISPATCH_BRIEF_REVIEW_STALE"),
            (submitted, "TRANSITION_INPUT_INVALID"),
        ):
            self.assertEqual((code, "unchanged", []), (result["code"], result["effect"], result["changed_surfaces"]))
            facts = result["observed"]
            assert isinstance(facts, list)
            self.assertIn({"field": "checkout_head", "value": divergent}, facts)
            self.assertIn({"field": "followup_preimage", "value": preimage}, facts)
            self.assertIn("Restore that ancestry on the bound branch", str(result["message"]))
            self.assertIn("rebind-attempt", str(result["message"]))

        _git(fixture.project, "reset", "--hard", preimage)
        (fixture.project / "tracked.txt").write_text("corrected candidate\n", encoding="utf-8")
        head = self.commit_all(fixture.project, "Commit the correction")
        observed = fixture.call_advertised_tool("pinboard_candidate_observe", observation_input)
        self.assertEqual(("observed", brief.base_revision), (observed["status"], observed["accepted_base_revision"]))
        submission = _as_dict(observed["submission"])
        self.assertEqual(("submit-head-commit", head), (submission["next_step"], submission["head_revision"]))
        self.assertIn(f"comparison preimage {preimage}", str(submission["message"]))
        ready = self.observe_replacement_readiness(fixture, history_id, reason, head)
        self.assertEqual(("replacement-ready", head), (ready["status"], ready["candidate_revision"]), ready)
        submitted = _submit_candidate(fixture, head)
        self.assertEqual("committed", submitted["status"], submitted)
        current = fixture.store.read_candidate_snapshot_context(AttemptId(brief.attempt_id))
        assert current is not None
        snapshot = verify_candidate_snapshot_context(
            current, head, (fixture.work / current.reference.selector).read_bytes()
        ).snapshot
        self.assertEqual((brief.base_revision, preimage), (snapshot.accepted_base_revision, snapshot.preimage_revision))

    def observe_replacement_readiness(
        self, fixture: CheckpointFixture, history_id: int, reason: str, candidate: str
    ) -> JsonObject:
        roots: JsonObject = {"project_root": str(fixture.project), "work_root": str(fixture.work)}
        attempt_id = fixture.brief.attempt_id
        history = fixture.call_advertised_tool(
            "pinboard_return_context",
            roots | {"attempt_id": attempt_id, "selection": {"kind": "historical", "return_history_id": history_id}},
        )
        self.assertEqual("ready", history["status"], history)
        brief_review: JsonObject = {
            "schema": "pinboard-dispatch-correction-source-review/v1",
            "starting_candidate": _as_dict(history["context"])["starting_candidate"],
            "correction_input": {"reason": reason},
            "assessment": "The replacement preserves the contract and identifies the observed candidate.",
        }
        set_correction_contract_review(brief_review, ready_review(fixture.brief))
        action = self.native_actions(fixture, "dispatch", attempt_id)
        return fixture.call_advertised_tool(
            "pinboard_dispatch",
            roots
            | {
                "dispatch": {
                    "kind": "replacement-readiness",
                    "receipt": {"action_id": action["action_id"], "subject_revision": action["subject_revision"]},
                    "checkpoint_id": fixture.brief.checkpoint.checkpoint_id,
                    "brief_review": brief_review,
                    "review_id": "replacement-review",
                    "correction_history_id": history_id,
                    "current_candidate": candidate,
                }
            },
        )

    def rebound_historical_replacement(self) -> tuple[CheckpointFixture, int, str]:
        fixture = self.checkpoint_fixture(candidate_form="current-head")
        reason = "Reassess the candidate under the replacement brief."
        returned = _project_transition(fixture, "return-for-correction", fixture.brief.attempt_id, {"reason": reason})
        self.assertEqual("committed", returned["status"], returned)
        history_id = _as_int(returned["history_id"])
        brief = msgspec.structs.replace(fixture.brief, artifact_revision=2)
        rebound = _rebind_brief(fixture, brief)
        self.assertEqual("committed", rebound["status"], rebound)
        return replace(fixture, brief=brief), history_id, reason

    def test_historical_replacement_routes_wrong_checkout_before_candidate_observation(self) -> None:
        fixture, history_id, reason = self.rebound_historical_replacement()
        brief = fixture.brief
        roots: JsonObject = {"project_root": str(fixture.project), "work_root": str(fixture.work)}
        observe_candidate = roots | {"attempt_id": brief.attempt_id}
        historical_args: JsonObject = {
            **observe_candidate,
            "selection": {"kind": "historical", "return_history_id": history_id},
        }
        historical = fixture.call_advertised_tool("pinboard_return_context", historical_args)
        self.assertEqual("ready", historical["status"], historical)
        for observed in ("wrong-branch", None):
            with self.subTest(observed=observed):
                if observed is None:
                    _git(fixture.project, "switch", "--detach")
                else:
                    _git(fixture.project, "switch", "-c", observed)
                try:
                    self.assertEqual(
                        historical, fixture.call_advertised_tool("pinboard_return_context", historical_args)
                    )
                    self.check_historical_checkout_mismatch(fixture, history_id, reason, observe_candidate, observed)
                finally:
                    _git(fixture.project, "switch", brief.branch)
        observed_candidate = fixture.call_advertised_tool("pinboard_candidate_observe", observe_candidate)
        self.assertEqual("observed", observed_candidate["status"], observed_candidate)
        ready = self.observe_replacement_readiness(fixture, history_id, reason, fixture.candidate_revision)
        self.assertEqual("replacement-ready", ready["status"], ready)

    def check_historical_checkout_mismatch(
        self,
        fixture: CheckpointFixture,
        history_id: int,
        reason: str,
        observe_candidate: JsonObject,
        branch: str | None,
    ) -> None:
        expected = fixture.brief.branch
        correction_reads: tuple[tuple[str, JsonObject], ...] = (
            ("pinboard_correction_context", {**observe_candidate, "correction_history_id": history_id}),
            (
                "pinboard_return_context",
                {
                    **observe_candidate,
                    "selection": {"kind": "current-candidate", "return_history_id": history_id},
                },
            ),
        )
        mismatch = {"field": "checkout_branch", "expected": expected, "observed": branch}
        guidance_messages = []
        for tool, arguments in correction_reads:
            correction = fixture.call_advertised_tool(tool, arguments)
            self.assertEqual(
                ("DISPATCH_BRIEF_REVIEW_ARGUMENT_INVALID", "unchanged"),
                (correction["code"], correction["effect"]),
                correction,
            )
            mismatches = correction["mismatches"]
            assert isinstance(mismatches, list)
            self.assertIn(mismatch, mismatches)
            guidance_messages.append(str(correction["message"]))
        action = self.native_actions(fixture, "dispatch", fixture.brief.attempt_id)
        if branch is not None:
            rejected = fixture.call_advertised_tool("pinboard_candidate_observe", observe_candidate)
            self.assertEqual("CANDIDATE_BRANCH_MISMATCH", rejected["code"], rejected)
        wrong_branch = self.observe_replacement_readiness(fixture, history_id, reason, fixture.candidate_revision)
        self.assertEqual(
            ("DISPATCH_BRIEF_REVIEW_STALE", "unchanged"), (wrong_branch["code"], wrong_branch["effect"]), wrong_branch
        )
        self.assertEqual(
            [mismatch],
            wrong_branch["mismatches"],
        )
        for guidance in (*guidance_messages, str(action["label"]), str(wrong_branch["message"])):
            observed = "detached HEAD" if branch is None else f"'{branch}'"
            self.assertIn(f"expected '{expected}', observed {observed}", guidance)
            self.assertIn("action_id.kind 'rebind-attempt' in pinboard_actions", guidance)
            self.assertLess(
                guidance.index("before candidate observation"), guidance.index("pinboard_candidate_observe")
            )
            self.assertIn("selection.kind 'historical'", guidance)
            self.assertIn("dispatch.kind 'replacement-readiness'", guidance)

    def test_superseded_return_routes_to_ordinary_dispatch_after_resubmission_and_amendment(self) -> None:
        fixture, history_id, reason = self.rebound_historical_replacement()
        candidate = fixture.candidate_revision
        ready = self.observe_replacement_readiness(fixture, history_id, reason, candidate)
        self.assertEqual("replacement-ready", ready["status"], ready)
        submission = _submit_candidate(fixture, candidate)
        self.assertEqual("committed", submission["status"], submission)
        amendment = _project_transition(
            fixture,
            "record-amendment",
            fixture.brief.attempt_id,
            {
                "schema": "pinboard-attempt-amendment/v1",
                "amendment_class": "in-scope-behavioral",
                "change": "Finish the promised behavior.",
                "reason": "The replacement needs an additional correction.",
                "human_decision": "Approve the correction within the current scope.",
            },
        )
        self.assertEqual("committed", amendment["status"], amendment)

        rejected = self.observe_replacement_readiness(fixture, history_id, reason, candidate)
        self.assertEqual(
            ("DISPATCH_BRIEF_REVIEW_ARGUMENT_INVALID", "unchanged"), (rejected["code"], rejected["effect"]), rejected
        )
        observations = rejected["observed"]
        assert isinstance(observations, list)
        facts = {str(fact["field"]): fact["value"] for fact in map(_as_dict, observations)}
        self.assertEqual(submission["history_id"], facts["current_review_history_id"])
        action = self.native_actions(fixture, "dispatch", fixture.brief.attempt_id)
        roots: JsonObject = {
            "project_root": str(fixture.project),
            "work_root": str(fixture.work),
            "attempt_id": fixture.brief.attempt_id,
        }
        correction = fixture.call_advertised_tool(
            "pinboard_correction_context", roots | {"correction_history_id": history_id}
        )
        current_return = fixture.call_advertised_tool(
            "pinboard_return_context",
            roots | {"selection": {"kind": "current-candidate", "return_history_id": history_id}},
        )
        for stale_read in (correction, current_return):
            self.assertEqual("DISPATCH_BRIEF_REVIEW_ARGUMENT_INVALID", stale_read["code"], stale_read)
        for guidance in (rejected["message"], action["label"], correction["message"], current_return["message"]):
            assert isinstance(guidance, str)
            self.assertIn("pinboard_dispatch dispatch.kind 'ordinary'", guidance)
            self.assertNotIn("'current-candidate'", guidance)

    def test_moved_alias_rebind_uses_the_canonical_base_at_each_snapshot(self) -> None:
        alias = "previous-base"
        for reuse_brief in (False, True):
            with self.subTest(reuse_brief=reuse_brief):
                initial = self.checkpoint_fixture(local=True, candidate_form="current-head", submitted=False)
                old_base = initial.brief.base_revision
                fixture, alias_ref = _bind_base_alias(initial, alias)
                self.assertEqual("committed", _submit_candidate(fixture, fixture.candidate_revision)["status"])
                _, review = _record_commissioned_ready(
                    self, fixture, {"kind": "initial", "candidate_revision": fixture.candidate_revision}
                )
                prior = _as_int(_as_dict(review["candidate_review"])["artifact_ref_id"])
                returned = _project_transition(
                    fixture, "return-for-correction", fixture.brief.attempt_id, {"reason": "Advance target base."}
                )
                self.assertEqual("committed", returned["status"], returned)
                new_base, candidate = _advance_target_and_merge(
                    fixture, base_revision=old_base, target_file="next-target.txt", target_content="new target\n"
                )
                _git(fixture.project, "branch", "-f", alias, new_base)
                if reuse_brief:
                    rebound = _project_transition(
                        fixture,
                        "rebind-attempt",
                        fixture.brief.attempt_id,
                        {"branch": fixture.brief.branch, "base_revision": alias, "brief_artifact_ref_id": alias_ref},
                    )
                else:
                    replacement = msgspec.structs.replace(fixture.brief, artifact_revision=3, base_revision=new_base)
                    rebound = _rebind_brief(fixture, replacement)
                    fixture = replace(fixture, brief=replacement)
                self.assertEqual("committed", rebound["status"], rebound)
                expected: JsonObject = {
                    "kind": "base-advance",
                    "source": "rebind-attempt",
                    "previous_base_revision": old_base,
                    "accepted_base_revision": new_base,
                }
                self.assertEqual(expected, rebound["base_advance"])
                self.assertEqual("committed", _submit_candidate(fixture, candidate)["status"])
                _git(fixture.project, "branch", "-f", alias, old_base)
                attempt_id = AttemptId(fixture.brief.attempt_id)
                evidence = candidate_evidence.read_candidate_evidence(
                    fixture.work, fixture.store, attempt_id, candidate
                )
                assert isinstance(evidence, CandidateSnapshotEvidence)
                self.assertEqual(fixture.brief.base_revision, evidence.snapshot.accepted_base_revision)
                self.assertEqual(new_base, evidence.snapshot.preimage_revision)
                self.assertEqual(
                    query_models.CandidateLineage.COMMIT_CURRENT,
                    candidate_evidence.observe_candidate_lineage(fixture.project, evidence),
                )
                initial_job = self.review_result(fixture, {"kind": "initial", "candidate_revision": candidate})
                self.assertEqual(expected, initial_job["base_context"])
                self.assertIn(
                    "Product-Gap and No-Op Exclusion Audit", _read_bound_prompt(fixture, candidate, initial_job)
                )

                delta_job = self.review_result(
                    fixture,
                    {"kind": "merge-delta", "candidate_revision": candidate, "prior_candidate_review_ref_id": prior},
                )
                self.assertEqual("ready", delta_job["status"], delta_job)
                self.assertEqual(expected | {"source": "merge-delta"}, delta_job["base_context"])
                self.assertEqual(["next-target.txt"], _as_dict(delta_job["review_round"])["target_files"])

    def test_refresh_and_merge_delta_use_bound_commit_after_the_prior_alias_moves(self) -> None:
        alias = "previous-base"
        for move_before_refresh in (False, True):
            with self.subTest(move_before_refresh=move_before_refresh):
                initial = self.checkpoint_fixture(local=True, candidate_form="current-head", submitted=False)
                old_base = initial.brief.base_revision
                fixture, _ = _bind_base_alias(initial, alias)
                self.assertEqual("committed", _submit_candidate(fixture, fixture.candidate_revision)["status"])
                _, review = _record_commissioned_ready(
                    self, fixture, {"kind": "initial", "candidate_revision": fixture.candidate_revision}
                )
                prior = _as_int(_as_dict(review["candidate_review"])["artifact_ref_id"])
                intermediate, _ = _advance_target_and_merge(
                    fixture, base_revision=old_base, target_file="target-first.txt", target_content="first\n"
                )
                new_base, candidate = _advance_target_and_merge(
                    fixture, base_revision=intermediate, target_file="target-second.txt", target_content="second\n"
                )
                if move_before_refresh:
                    _git(fixture.project, "branch", "-f", alias, new_base)
                refreshed = _run_refresh_base(
                    fixture, new_base_revision=new_base, candidate=candidate, prior_candidate_review_ref_id=prior
                )
                self.assertEqual("committed", refreshed["status"], refreshed)
                expected: JsonObject = {
                    "kind": "base-advance",
                    "source": "refresh-base",
                    "previous_base_revision": old_base,
                    "accepted_base_revision": new_base,
                }
                self.assertEqual(expected, refreshed["base_advance"])
                _git(fixture.project, "branch", "-f", alias, intermediate)
                delta_job = self.review_result(
                    fixture,
                    {"kind": "merge-delta", "candidate_revision": candidate, "prior_candidate_review_ref_id": prior},
                )
                self.assertEqual("ready", delta_job["status"], delta_job)
                self.assertEqual(expected | {"source": "merge-delta"}, delta_job["base_context"])
                view = _as_dict(delta_job["review_round"])
                self.assertTrue(view["clean_auto_merge"])
                self.assertEqual([], view["overlapping_files"])
                self.assertEqual(2, view["target_commit_count"])
                self.assertEqual(["target-first.txt", "target-second.txt"], view["target_files"])
                self.assertIn(
                    "Product-Gap and No-Op Exclusion Audit", _read_bound_prompt(fixture, candidate, delta_job)
                )
