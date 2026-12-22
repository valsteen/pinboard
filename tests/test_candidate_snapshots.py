import hashlib
import subprocess
import tempfile
import unittest
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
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
    EffectDisposition,
    FailureFact,
    RetryDisposition,
)
from pinboard.domain.identifiers import ActionId, AttemptId, CandidateId
from tests.candidate_diff_support import historical_candidate_diffs
from tests.domain_support import action
from tests.support import SQLITE_NOW, complete_sqlite_state, initialize_store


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
                    CurrentHeadCandidate(head, expected.diff),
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
        evidence = CandidateSnapshotEvidence(snapshot, _evidence_reference(context.reference), context.receipt)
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
        self.assertEqual(CurrentHeadCandidate(head, expected.diff), observed)
        self.assertEqual(
            query_models.CandidateLineage.COMMIT_CURRENT, candidate_evidence.observe_candidate_lineage(source, evidence)
        )
        self.assertEqual(b"", read_working_tree_candidate(source).diff)
        self.assertEqual(
            CurrentHeadCandidate(head, b""),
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
        evidence = CandidateSnapshotEvidence(snapshot, _evidence_reference(context.reference), context.receipt)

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
        evidence = CandidateSnapshotEvidence(snapshot, _evidence_reference(context.reference), context.receipt)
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
                    subprocess.CompletedProcess(["git"], 0, head, ""),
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
        evidence = CandidateSnapshotEvidence(snapshot, _evidence_reference(context.reference), context.receipt)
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
        self.assertIsInstance(
            lifecycle_artifacts._observe_review_candidate(checkout, store, missing, SQLITE_NOW),
            DecisionFailure,
        )

        working_candidate = working_tree_identity("base-revision", b"diff")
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
                lifecycle_artifacts._observe_review_candidate(checkout, store, committed, SQLITE_NOW),
                DecisionFailure,
            )
        with patch.object(lifecycle_artifacts, "observe_checkout_identity", return_value=("wrong", "head")):
            self.assertIsInstance(
                lifecycle_artifacts._observe_review_candidate(checkout, store, committed, SQLITE_NOW),
                DecisionFailure,
            )

        observed_identity = ("codex/work-a", "head")
        with (
            patch.object(lifecycle_artifacts, "observe_checkout_identity", return_value=observed_identity),
            patch.object(lifecycle_artifacts, "read_working_tree_candidate", side_effect=root_error),
        ):
            self.assertIsInstance(
                lifecycle_artifacts._observe_review_candidate(checkout, store, working, SQLITE_NOW),
                DecisionFailure,
            )
        with (
            patch.object(lifecycle_artifacts, "observe_checkout_identity", return_value=observed_identity),
            patch.object(
                lifecycle_artifacts,
                "read_working_tree_candidate",
                return_value=WorkingTreeCandidate("working-tree-sha256:" + "1" * 64, "head", b"diff"),
            ),
        ):
            self.assertIsInstance(
                lifecycle_artifacts._observe_review_candidate(checkout, store, working, SQLITE_NOW),
                DecisionFailure,
            )
        with (
            patch.object(lifecycle_artifacts, "observe_checkout_identity", return_value=observed_identity),
            patch.object(
                lifecycle_artifacts,
                "read_working_tree_candidate",
                return_value=WorkingTreeCandidate(working_candidate, "base-revision", b"diff"),
            ),
        ):
            snapshot = lifecycle_artifacts._observe_review_candidate(checkout, store, working, SQLITE_NOW)
        self.assertIsInstance(snapshot, WorkingTreeCandidateSnapshot)
        assert isinstance(snapshot, WorkingTreeCandidateSnapshot)
        self.assertEqual("base-revision", snapshot.preimage_revision)
        with (
            patch.object(lifecycle_artifacts, "observe_checkout_identity", return_value=observed_identity),
            patch.object(
                lifecycle_artifacts,
                "read_working_tree_candidate",
                return_value=WorkingTreeCandidate(past_base_candidate, "head", b"diff"),
            ),
        ):
            refused = lifecycle_artifacts._observe_review_candidate(checkout, store, past_base, SQLITE_NOW)
        assert isinstance(refused, DecisionFailure) and refused.details is not None
        self.assertIn("HEAD head differs from the accepted base base-revision", refused.message)
        self.assertEqual(
            (RetryDisposition.CORRECT_INPUT, EffectDisposition.UNCHANGED),
            (refused.details.retry, refused.details.effect),
        )

        commit_observations = (
            (CurrentHeadCandidate("commit", b"diff"), CommitCandidateSnapshot),
            (DifferentHeadCandidate("commit", "other"), DecisionFailure),
            (DirtyHeadCandidate("commit"), DecisionFailure),
        )
        for observation, expected_type in commit_observations:
            with (
                self.subTest(observation=observation),
                patch.object(lifecycle_artifacts, "observe_checkout_identity", return_value=observed_identity),
                patch.object(lifecycle_artifacts, "read_current_head_candidate", return_value=observation),
            ):
                result = lifecycle_artifacts._observe_review_candidate(checkout, store, committed, SQLITE_NOW)
                self.assertIsInstance(result, expected_type)
        with (
            patch.object(lifecycle_artifacts, "observe_checkout_identity", return_value=observed_identity),
            patch.object(lifecycle_artifacts, "read_current_head_candidate", side_effect=root_error),
        ):
            self.assertIsInstance(
                lifecycle_artifacts._observe_review_candidate(checkout, store, committed, SQLITE_NOW),
                DecisionFailure,
            )

    def test_candidate_restore_reports_every_supported_outcome(self) -> None:
        store = self.initialized_store()
        checkout = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        work_root = checkout
        snapshot, context, _encoded = self.snapshot_context()
        evidence = CandidateSnapshotEvidence(snapshot, _evidence_reference(context.reference), context.receipt)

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
            "commit",
            snapshot.branch,
            snapshot.preimage_revision,
            snapshot.accepted_base_revision,
            snapshot.recorded_at,
            b"diff",
        )
        commit_evidence = CandidateSnapshotEvidence(commit, _evidence_reference(context.reference), context.receipt)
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
    @patch.object(lifecycle_artifacts, "_read_current_attempt_brief", return_value=object())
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
