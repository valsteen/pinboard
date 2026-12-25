import base64
import contextlib
import hashlib
import json
import sqlite3
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from typing import Literal
from unittest.mock import patch

import msgspec
from mcp.server.mcpserver.exceptions import UnexpectedToolError
from msgspec.structs import replace as replace_struct

from pinboard.adapters.files.errors import ArtifactError, ArtifactErrorCode
from pinboard.adapters.files.file_io import resolve_durable_roots
from pinboard.adapters.files.root import CandidateRestoreSuccess, restore_working_tree_candidate
from pinboard.adapters.sqlite import design_notes
from pinboard.adapters.sqlite import state as sqlite_state
from pinboard.adapters.sqlite import store as sqlite_store
from pinboard.adapters.sqlite.database import open_database
from pinboard.adapters.sqlite.errors import StorageError, StorageErrorCode
from pinboard.adapters.sqlite.models import OpenMode
from pinboard.adapters.sqlite.store import SQLiteWorkStore
from pinboard.application import (
    artifact_identity,
    candidate_snapshots,
    checkpoint_packages,
    stored_state,
    work_brief_compatibility_models,
    work_brief_models,
    work_briefs,
)
from pinboard.application.artifacts import NewArtifact
from pinboard.application.project_export import ProjectExportV11
from pinboard.application.work_briefs import (
    canonical_checkpoint_review_package_bytes,
    canonical_completion_review_package_bytes,
    canonical_work_brief_bytes,
    canonical_work_brief_review_bytes,
    decode_canonical_completion_review_package,
    decode_canonical_work_brief_review,
)
from pinboard.domain import decision_models, history, work_models
from pinboard.domain.errors import DecisionFailure
from pinboard.domain.history import CheckpointAcceptanceOutcome
from pinboard.domain.identifiers import AttemptId, CheckpointId, WorkItemId
from pinboard.mcp import server as mcp_server
from tests.artifact_support import write_revision
from tests.checkpoint_support import AcceptedPackageFixture, CheckpointFixture, CheckpointPackageSupport
from tests.native_support import call_native_tool, native_tools
from tests.support import SQLITE_NOW, JsonObject, JsonValue


class CheckpointPackageTest(CheckpointPackageSupport):
    def historical_package_fixture(self, version: Literal[2, 3, 4]) -> AcceptedPackageFixture:
        original = version == 2
        fixture = self.accepted_package_fixture()
        current = fixture.brief
        payload = msgspec.to_builtins(current)
        assert isinstance(payload, dict)
        payload["non_goals"] = payload.pop("exclusions")
        del payload["edit_boundaries"]
        payload["schema"] = f"pinboard-work-brief/v{version}"
        payload["artifact_revision"] = 2
        checkpoint = payload["checkpoint"]
        assert isinstance(checkpoint, dict)
        if version != 4:
            disposition = checkpoint.pop("disposition")
            assert isinstance(disposition, dict)
            payload["remaining_work"] = disposition["remaining_work"]
        if original:
            del payload["checkout_selection"]
            del payload["obligation_correspondence"]
        brief_bytes = msgspec.json.encode(payload, order="sorted") + b"\n"
        retained = work_briefs.decode_canonical_historical_work_brief(brief_bytes)
        assert not isinstance(retained, (work_brief_models.WorkBriefFailure, work_brief_models.SmallWorkBrief))
        retained_checkpoint = retained.checkpoint
        assert isinstance(
            retained_checkpoint,
            (
                work_brief_compatibility_models.HistoricalCrossBoundaryCheckpoint,
                work_brief_models.CrossBoundaryCheckpoint,
            ),
        )
        checkpoint_sha256 = hashlib.sha256(work_briefs.canonical_checkpoint_bytes(retained_checkpoint)).hexdigest()
        authority_sha256 = hashlib.sha256(
            work_briefs.canonical_reviewed_authority_set_bytes(retained_checkpoint.reviewed_authorities)
        ).hexdigest()
        coverage = retained_checkpoint.coverage[0]
        review_bytes = canonical_work_brief_review_bytes(
            work_brief_models.WorkBriefReview(
                "pinboard-work-brief-review/v3",
                retained.attempt_id,
                retained_checkpoint.checkpoint_id,
                hashlib.sha256(brief_bytes).hexdigest(),
                checkpoint_sha256,
                authority_sha256,
                "retained-v3-reviewer",
                "complete",
                "ready",
                (
                    work_brief_models.ReviewCoverageResult(
                        coverage.authority_id,
                        coverage.family,
                        coverage.owner,
                        "covered",
                        "Retained v3 relationship remains ready.",
                    ),
                ),
            )
        )
        if original:
            review_payload = self.json_object(json.loads(review_bytes))
            review_payload["schema"] = "pinboard-work-brief-review/v2"
            del review_payload["accepted_brief_sha256"]
            review_bytes = msgspec.json.encode(review_payload, order="sorted") + b"\n"
        roots = resolve_durable_roots(fixture.project)

        def accepted_identity(
            role: str,
            kind: work_models.ArtifactKind,
            key: str,
            revision: int,
            content: bytes,
        ) -> work_brief_models.PortableArtifactIdentity:
            published = write_revision(roots, NewArtifact(kind, key, revision, ".json", content))
            accepted = fixture.store.accept_artifact_reference(
                fixture.work,
                published,
                SQLITE_NOW,
                ownership=artifact_identity.AttemptMembership(
                    AttemptId(fixture.brief.attempt_id), artifact_identity.AttemptRole.SOURCE
                ),
            )
            self.assertNotIsInstance(accepted, DecisionFailure)
            return msgspec.convert(
                {
                    "role": role,
                    "kind": kind.value,
                    "key": key,
                    "revision": revision,
                    "selector": published.selector,
                    "content_sha256": published.content_sha256,
                    "size_bytes": published.size_bytes,
                },
                type=work_brief_models.PortableArtifactIdentity,
                strict=True,
            )

        brief_identity = accepted_identity(
            "accepted-brief", work_models.ArtifactKind.BRIEF, retained.attempt_id, 2, brief_bytes
        )
        review_identity = accepted_identity(
            "brief-review",
            work_models.ArtifactKind.EVIDENCE,
            f"{retained.attempt_id}-brief-review-{checkpoint_sha256 if original else hashlib.sha256(brief_bytes).hexdigest()}",
            1,
            review_bytes,
        )
        package = self.package(fixture)
        assert isinstance(package, work_brief_models.CheckpointReviewPackageV3)
        basis = package.review_basis
        assert isinstance(basis, work_brief_models.CrossBoundaryReviewBasis)
        self.replace_package(
            fixture,
            replace_struct(
                package,
                checkpoint=replace_struct(package.checkpoint, sha256=checkpoint_sha256),
                accepted_brief=brief_identity,
                review_basis=replace_struct(
                    basis,
                    brief_review=review_identity,
                    checkpoint_sha256=checkpoint_sha256,
                    reviewed_authority_set_sha256=authority_sha256,
                ),
            ),
        )

        return fixture

    def test_checkpoint_fixture_copies_the_git_base_independently_of_the_test_ledger(self) -> None:
        first = self.checkpoint_fixture()
        committed = self.commit_all(first.project, "mutated first fixture")
        (first.work / "state.sqlite3").unlink()
        first.payload.write_text("changed first fixture", encoding="utf-8")

        second = self.checkpoint_fixture()
        self.assertEqual(first.brief.base_revision, second.brief.base_revision)
        self.assertNotEqual(committed, second.brief.base_revision)
        self.assertEqual(first.candidate_revision, second.candidate_revision)
        self.assertTrue((second.work / "state.sqlite3").is_file())
        self.assertFalse((first.work / "state.sqlite3").exists())
        self.assertNotEqual(first.payload.read_bytes(), second.payload.read_bytes())

    def test_v3_and_v4_briefs_keep_cross_boundary_package_provenance(self) -> None:
        for version in (3, 4):
            with self.subTest(version=version):
                fixture = self.historical_package_fixture(version)
                package = self.package(fixture)
                brief = fixture.work / package.accepted_brief.selector
                original = brief.read_bytes()
                self.run_json_cli(*fixture.common, "validate")
                self.run_json_cli(*fixture.common, "export")
                self.assertEqual(original, brief.read_bytes())

    def test_original_ready_review_facts_validate_and_export_without_current_readiness(self) -> None:
        fixture = self.historical_package_fixture(2)
        self.run_json_cli(*fixture.common, "validate")
        self.run_json_cli(*fixture.common, "export")
        package = self.package(fixture)
        basis = package.review_basis
        assert isinstance(basis, work_brief_models.CrossBoundaryReviewBasis)
        state = SQLiteWorkStore(fixture.work / "state.sqlite3").validated_snapshot()
        reference = next(row for row in state.artifact_references if row.key == basis.brief_review.key)
        data = {row.artifact_ref_id: (fixture.work / row.selector).read_bytes() for row in state.artifact_references}
        self.assertIsInstance(
            decode_canonical_work_brief_review(data[reference.artifact_ref_id]), work_brief_models.WorkBriefFailure
        )
        original_review = work_brief_compatibility_models.decode_canonical_historical_work_brief_review(
            data[reference.artifact_ref_id]
        )
        assert not isinstance(original_review, work_brief_models.WorkBriefFailure)
        self.assertIsNone(
            checkpoint_packages.validate_checkpoint_package_closure(
                package,
                state.artifact_references,
                data,
                brief_derivations=state.lifecycle.brief_derivations,
                brief_review_bindings=state.lifecycle.brief_review_bindings,
            )
        )
        for changed in (
            {"attempt_id": "foreign-attempt"},
            {"checkpoint_id": "foreign-checkpoint"},
            {"checkpoint_sha256": "f" * 64},
            {"reviewed_authority_set_sha256": "f" * 64},
            {"reviewer_task_id": fixture.brief.owner_task_id},
            {"coverage": ()},
            {
                "coverage": (
                    replace_struct(original_review.coverage[0], owner=work_brief_models.AcceptanceCoverageOwner(1)),
                )
            },
        ):
            with self.subTest(changed=changed):
                raw = msgspec.json.encode(replace_struct(original_review, **changed), order="sorted") + b"\n"
                digest = hashlib.sha256(raw).hexdigest()
                references = tuple(
                    replace(row, content_sha256=digest, size_bytes=len(raw)) if row == reference else row
                    for row in state.artifact_references
                )
                changed_package = replace_struct(
                    package,
                    review_basis=replace_struct(
                        basis,
                        brief_review=replace_struct(basis.brief_review, content_sha256=digest, size_bytes=len(raw)),
                    ),
                )
                self.assertIsInstance(
                    checkpoint_packages.validate_checkpoint_package_closure(
                        changed_package,
                        references,
                        {**data, reference.artifact_ref_id: raw},
                        brief_derivations=state.lifecycle.brief_derivations,
                        brief_review_bindings=state.lifecycle.brief_review_bindings,
                    ),
                    work_brief_models.ReviewEvidenceFailure,
                )

    def test_completion_package_round_trips_exact_closed_identities_and_coverage(self) -> None:
        accepted_brief = work_brief_models.AcceptedBriefCompletionIdentity(
            "brief", "attempt-1", 2, "artifacts/briefs/attempt-1/2.json", "a" * 64, 10
        )
        terminal_result = work_brief_models.TerminalResultCompletionIdentity(
            "result", "attempt-1-terminal-result", 1, "artifacts/results/result.md", "b" * 64, 11
        )
        final_review = work_brief_models.FinalReviewCompletionIdentity(
            "evidence", "attempt-1-terminal-review", 1, "artifacts/evidence/review.md", "c" * 64, 12
        )
        checkpoint_package = work_brief_models.CheckpointPackageCompletionIdentity(
            "evidence", "attempt-1-checkpoint-review-package", 1, "artifacts/evidence/package.json", "d" * 64, 13
        )
        package = work_brief_compatibility_models.HistoricalCompletionReviewPackageV1(
            "pinboard-completion-review-package/v1",
            "attempt-1",
            "item-1",
            "candidate",
            "accepted",
            "reviewer-task",
            work_brief_models.AcceptedScope(2, "e" * 64),
            accepted_brief,
            terminal_result,
            final_review,
            (
                work_brief_models.CompletionCheckpointCoverage(
                    7,
                    work_brief_models.CheckpointIdentity("checkpoint-1", "f" * 64),
                    "checkpoint-candidate",
                    checkpoint_package,
                    "revalidated",
                    "relationship rechecked",
                ),
            ),
        )

        encoded = work_brief_compatibility_models.canonical_historical_completion_review_package_bytes(package)

        self.assertEqual(package, work_briefs.decode_canonical_historical_completion_review_package(encoded))
        self.assertIsInstance(
            decode_canonical_completion_review_package(encoded), work_brief_models.ReviewEvidenceFailure
        )
        payload = json.loads(encoded)
        for changes in (
            {"unknown": True},
            {"schema": "pinboard-unknown/v1"},
            {"checkpoint_coverage": list[JsonValue]()},
            {"checkpoint_coverage": [*payload["checkpoint_coverage"], *payload["checkpoint_coverage"]]},
            {
                "checkpoint_coverage": [
                    payload["checkpoint_coverage"][0] | {"history_id": 8},
                    payload["checkpoint_coverage"][0],
                ]
            },
        ):
            with self.subTest(original_completion=changes):
                self.assertIsInstance(
                    work_briefs.decode_canonical_historical_completion_review_package(
                        msgspec.json.encode(payload | changes, order="sorted") + b"\n"
                    ),
                    work_brief_models.ReviewEvidenceFailure,
                )
        self.assertIsInstance(
            work_briefs.decode_canonical_historical_completion_review_package(encoded.rstrip()),
            work_brief_models.ReviewEvidenceFailure,
        )
        mixed = json.loads(encoded)
        assert isinstance(mixed, dict)
        mixed["accepted_brief"]["role"] = "terminal-result"
        self.assertIsInstance(
            work_briefs.decode_canonical_historical_completion_review_package(json.dumps(mixed).encode()),
            work_brief_models.ReviewEvidenceFailure,
        )

    def test_current_completion_package_round_trips_without_checkpoint_history(self) -> None:
        retained = work_brief_compatibility_models.HistoricalCompletionReviewPackageV1(
            "pinboard-completion-review-package/v1",
            "attempt-1",
            "item-1",
            "candidate",
            "accepted",
            "reviewer-task",
            work_brief_models.AcceptedScope(2, "e" * 64),
            work_brief_models.AcceptedBriefCompletionIdentity(
                "brief", "attempt-1", 2, "artifacts/briefs/attempt-1/2.json", "a" * 64, 10
            ),
            work_brief_models.TerminalResultCompletionIdentity(
                "result", "attempt-1-terminal-result", 1, "artifacts/results/result.md", "b" * 64, 11
            ),
            work_brief_models.FinalReviewCompletionIdentity(
                "evidence", "attempt-1-terminal-review", 1, "artifacts/evidence/review.md", "c" * 64, 12
            ),
            (
                work_brief_models.CompletionCheckpointCoverage(
                    7,
                    work_brief_models.CheckpointIdentity("checkpoint-1", "f" * 64),
                    "checkpoint-candidate",
                    work_brief_models.CheckpointPackageCompletionIdentity(
                        "evidence",
                        "attempt-1-checkpoint-review-package",
                        1,
                        "artifacts/evidence/package.json",
                        "d" * 64,
                        13,
                    ),
                    "revalidated",
                    "relationship rechecked",
                ),
            ),
        )
        package = work_brief_models.CompletionReviewPackage(
            "pinboard-completion-review-package/v2",
            retained.attempt_id,
            retained.item_id,
            retained.candidate,
            retained.outcome_evidence,
            retained.reviewer_task_id,
            retained.accepted_scope,
            retained.accepted_brief,
            retained.terminal_result,
            retained.final_review,
            (),
        )

        self.assertEqual(
            package, decode_canonical_completion_review_package(canonical_completion_review_package_bytes(package))
        )

    def test_retired_v2_package_rejects_strict_decoding(self) -> None:
        fixture = self.accepted_package_fixture(local=True, candidate_form="current-head")
        payload = msgspec.to_builtins(self.package(fixture))
        assert isinstance(payload, dict)
        payload["schema"] = "pinboard-checkpoint-review-package/v2"
        rejected = work_briefs.decode_checkpoint_review_package(msgspec.json.encode(payload))
        self.assertIsInstance(rejected, work_brief_models.ReviewEvidenceFailure)
        assert isinstance(rejected, work_brief_models.ReviewEvidenceFailure)
        self.assertEqual(work_brief_models.ReviewEvidenceErrorCode.PACKAGE_INVALID, rejected.code)

    def test_checkpoint_acceptance_preserves_verified_candidate_diff_in_v3_package(self) -> None:
        fixture = self.accepted_package_fixture()
        package = self.package(fixture)

        self.assertIsInstance(package, work_brief_models.CheckpointReviewPackageV3)
        assert isinstance(package, work_brief_models.CheckpointReviewPackageV3)
        candidate = package.candidate_snapshot
        self.assertEqual("candidate", candidate.role)
        self.assertEqual("evidence", candidate.kind)
        self.assertEqual(fixture.checkpoint_key(artifact_identity.CheckpointRole.CANDIDATE), candidate.key)
        self.assertEqual(1, candidate.revision)
        snapshot = candidate_snapshots.decode_candidate_snapshot((fixture.work / candidate.selector).read_bytes())
        self.assertEqual(snapshot.candidate, package.candidate)
        self.assertNotEqual(package.candidate.removeprefix("working-tree-state-sha256:"), candidate.content_sha256)
        self.assertEqual(
            candidate.content_sha256, hashlib.sha256((fixture.work / candidate.selector).read_bytes()).hexdigest()
        )
        fresh = SQLiteWorkStore(fixture.work / "state.sqlite3").validated_snapshot()
        reference = next(
            value
            for value in fresh.artifact_references
            if value.artifact_ref_id == fixture.package_reference.artifact_ref_id
        )
        reloaded = work_briefs.decode_canonical_checkpoint_review_package(
            (fixture.work / reference.selector).read_bytes()
        )
        self.assertEqual(package, reloaded)
        self.assertEqual(
            fixture.store.validated_snapshot().transition_receipts,
            fresh.transition_receipts,
        )

    def test_portable_working_tree_snapshot_reconstructs_actual_committed_context_not_brief_base(self) -> None:
        fixture = self.accepted_package_fixture(local=True, committed_context=True)
        package = self.package(fixture)
        assert isinstance(package, work_brief_models.CheckpointReviewPackageV3)
        portable_bytes = (fixture.work / package.candidate_snapshot.selector).read_bytes()
        snapshot = candidate_snapshots.decode_candidate_snapshot(portable_bytes)
        self.assertNotEqual(fixture.brief.base_revision, snapshot.preimage_revision)
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "reconstructed"
            subprocess.run(["git", "clone", "--quiet", str(fixture.project), str(target)], check=True)
            restored = restore_working_tree_candidate(
                target,
                expected_branch=fixture.brief.branch,
                preimage_revision=snapshot.preimage_revision,
                candidate=snapshot.candidate,
                diff=snapshot.diff,
                excluded_untracked_paths=(),
            )
            self.assertEqual(CandidateRestoreSuccess(True, package.candidate), restored)
            self.assertEqual("committed surrounding state\n", (target / "context.txt").read_text())
            self.assertEqual("candidate\n", (target / "tracked.txt").read_text())
        self.assertEqual(portable_bytes, (fixture.work / package.candidate_snapshot.selector).read_bytes())
        self.run_json_cli(*fixture.common, "validate")
        self.run_json_cli(*fixture.common, "export")

    def test_checkpoint_acceptance_preserves_clean_current_head_from_the_accepted_base(self) -> None:
        fixture = self.accepted_package_fixture(candidate_form="current-head")
        package = self.package(fixture)

        self.assertIsInstance(package, work_brief_models.CheckpointReviewPackageV3)
        assert isinstance(package, work_brief_models.CheckpointReviewPackageV3)
        candidate = package.candidate_snapshot
        self.assertEqual(fixture.candidate_revision, package.candidate)
        snapshot_bytes = (fixture.work / candidate.selector).read_bytes()
        self.assertEqual(fixture.candidate_bytes, candidate_snapshots.decode_candidate_snapshot(snapshot_bytes).diff)
        self.assertEqual(hashlib.sha256(snapshot_bytes).hexdigest(), candidate.content_sha256)
        self.assertTrue(self.run_json_cli(*fixture.common, "validate")["valid"])
        project_export = msgspec.json.decode(
            self.run_cli(*fixture.common, "export", "--json")[1],
            type=ProjectExportV11,
            strict=True,
        )
        self.assertEqual(fixture.candidate_revision, project_export.checkpoint_packages[0].candidate)

    def accept_checkpoint_from_immutable_snapshot(self, fixture: CheckpointFixture) -> None:
        self.record_commissioned_review(fixture, fixture.candidate_revision, "checkpoint-reviewer")
        action = self.project_action(fixture, "accept-checkpoint:work-a-1")
        self.transition_json(fixture, action, fixture.payload)
        reference = next(
            value
            for value in fixture.store.validated_snapshot().artifact_references
            if value.key == fixture.checkpoint_key(artifact_identity.CheckpointRole.CANDIDATE)
        )
        self.assertEqual(
            fixture.candidate_bytes,
            candidate_snapshots.decode_candidate_snapshot((fixture.work / reference.selector).read_bytes()).diff,
        )

    def test_checkpoint_acceptance_ignores_a_later_mutable_head(self) -> None:
        fixture = self.checkpoint_fixture(candidate_form="current-head")
        (fixture.project / "tracked.txt").write_text("later\n", encoding="utf-8")
        self.commit_all(fixture.project, "later")
        self.accept_checkpoint_from_immutable_snapshot(fixture)

    def test_checkpoint_acceptance_ignores_a_dirty_mutable_checkout(self) -> None:
        fixture = self.checkpoint_fixture(candidate_form="current-head")
        (fixture.project / "tracked.txt").write_text("dirty\n", encoding="utf-8")
        self.accept_checkpoint_from_immutable_snapshot(fixture)

    def test_checkpoint_acceptance_needs_no_live_base_comparison(self) -> None:
        fixture = self.checkpoint_fixture(candidate_form="current-head", accepted_base="missing-accepted-base")
        self.accept_checkpoint_from_immutable_snapshot(fixture)

    def test_current_package_missing_candidate_reference_cannot_enter_retired_recovery(self) -> None:
        for supply_patch in (False, True):
            with self.subTest(supply_patch=supply_patch):
                fixture, history_id, _correction_history_id = self.review_job_fixture()
                package = self.package(fixture)
                assert isinstance(package, work_brief_models.CheckpointReviewPackageV3)
                candidate_reference = next(
                    value
                    for value in fixture.store.validated_snapshot().artifact_references
                    if value.key == package.candidate_snapshot.key
                )
                candidate_bytes = (fixture.work / candidate_reference.selector).read_bytes()
                connection = sqlite3.connect(fixture.work / "state.sqlite3")
                try:
                    connection.execute(
                        "DELETE FROM artifact_ownership WHERE artifact_ref_id = ?",
                        (int(candidate_reference.artifact_ref_id),),
                    )
                    connection.execute(
                        "DELETE FROM artifact_refs WHERE artifact_ref_id = ?",
                        (int(candidate_reference.artifact_ref_id),),
                    )
                    connection.commit()
                finally:
                    connection.close()
                (fixture.work / candidate_reference.selector).unlink()
                review: JsonObject = {"kind": "package-initial", "checkpoint_history_id": history_id}
                if supply_patch:
                    review = {
                        "kind": "package-initial-recovery",
                        "checkpoint_history_id": history_id,
                        "candidate_patch": base64.b64encode(candidate_bytes).decode(),
                    }
                before = fixture.store.validated_snapshot()
                rejected = self.review_result(fixture, review)
                self.assertEqual("rejected", rejected["status"])
                self.assertFalse(rejected["state_changed"])
                self.assertEqual([], rejected["changed_surfaces"])
                observed_rows = rejected["observed"]
                if not isinstance(observed_rows, list):
                    self.fail("Expected structured observations")
                observed = {
                    str(row["field"]): row["value"]
                    for value in observed_rows
                    if isinstance(value, dict)
                    for row in (value,)
                }
                self.assertNotIn("recovery_command", observed)
                self.assertEqual(before, fixture.store.validated_snapshot())

    def test_retired_package_and_recovery_leaves_reject_before_publication(self) -> None:
        fixture, history_id, correction_id = self.review_job_fixture()
        package = self.package(fixture)
        retired = msgspec.to_builtins(package)
        assert isinstance(retired, dict)
        retired["schema"] = "pinboard-checkpoint-review-package/v1"
        retired.pop("candidate_snapshot")
        self.replace_artifact_bytes(
            fixture, fixture.package_reference, msgspec.json.encode(retired, order="sorted") + b"\n"
        )
        before = fixture.store.validated_snapshot()
        before_files = tuple(
            sorted(path.relative_to(fixture.work) for path in fixture.work.glob("artifacts/**/*") if path.is_file())
        )
        reviews: tuple[JsonObject, ...] = (
            {"kind": "package-initial", "checkpoint_history_id": history_id},
            {"kind": "package-correction", "checkpoint_history_id": history_id, "correction_history_id": correction_id},
            {"kind": "package-initial-recovery", "checkpoint_history_id": history_id, "candidate_patch": ""},
            {
                "kind": "package-correction-recovery",
                "checkpoint_history_id": history_id,
                "correction_history_id": correction_id,
                "candidate_patch": "",
            },
        )
        for review in reviews:
            with self.subTest(kind=review["kind"]):
                rejected = self.review_result(fixture, review)
                self.assertEqual("rejected", rejected["status"], rejected)
                self.assertFalse(rejected["state_changed"])
                self.assertEqual([], rejected["changed_surfaces"])
                self.assertEqual(before, fixture.store.validated_snapshot())
                self.assertEqual(
                    before_files,
                    tuple(
                        sorted(
                            path.relative_to(fixture.work)
                            for path in fixture.work.glob("artifacts/**/*")
                            if path.is_file()
                        )
                    ),
                )

    def test_native_review_supports_independent_package_and_round_dimensions(self) -> None:
        fixture, package_history_id, correction_history_id = self.review_job_fixture()
        combinations: tuple[tuple[JsonObject, str, str], ...] = (
            ({"kind": "initial"}, "absent", "initial"),
            ({"kind": "package-initial", "checkpoint_history_id": package_history_id}, "present", "initial"),
            ({"kind": "correction", "correction_history_id": correction_history_id}, "absent", "correction"),
            (
                {
                    "kind": "package-correction",
                    "checkpoint_history_id": package_history_id,
                    "correction_history_id": correction_history_id,
                },
                "present",
                "correction",
            ),
        )
        lifecycle_before = fixture.store.validated_snapshot().lifecycle
        for review, package_kind, round_kind in combinations:
            with self.subTest(package=package_kind, round=round_kind):
                job = self.review_result(fixture, review)
                self.assertEqual("ready", job["status"])
                self.assertEqual(package_kind, self.json_object(job["prior_checkpoint_package"])["kind"])
                self.assertEqual(round_kind, self.json_object(job["review_round"])["kind"])
                reference = self.json_object(job["prompt_reference"])
                self.assertTrue((fixture.work / str(reference["selector"])).is_file())
        lifecycle_after = SQLiteWorkStore(fixture.work / "state.sqlite3").validated_snapshot().lifecycle
        self.assertEqual(lifecycle_before.work_items, lifecycle_after.work_items)
        self.assertEqual(lifecycle_before.attempts, lifecycle_after.attempts)

    def test_native_review_rejects_wrong_history_kinds_and_package_identity(self) -> None:
        fixture, package_history_id, correction_history_id = self.review_job_fixture()
        before = fixture.store.validated_snapshot()
        reviews: tuple[JsonObject, ...] = (
            {"kind": "package-initial", "checkpoint_history_id": correction_history_id},
            {"kind": "correction", "correction_history_id": package_history_id},
            {"kind": "package-initial", "checkpoint_history_id": 999999},
            {"kind": "correction", "correction_history_id": 999999},
        )
        for review in reviews:
            with self.subTest(review=review):
                rejected = self.review_result(fixture, review)
                self.assertEqual("rejected", rejected["status"])
                self.assertFalse(rejected["state_changed"])
                self.assertEqual(before, fixture.store.validated_snapshot())
        package = self.package(fixture)
        self.replace_package(fixture, replace_struct(package, attempt_id="foreign-attempt"))
        rejected = self.review_result(
            fixture,
            {
                "kind": "package-initial",
                "checkpoint_history_id": package_history_id,
            },
        )
        self.assertEqual("rejected", rejected["status"])
        self.assertFalse(rejected["state_changed"])

    def test_review_job_rejects_v1_receipt_with_checkpoint_shaped_payload_without_writes(self) -> None:
        fixture, package_history_id, _correction_history_id = self.review_job_fixture()
        connection = sqlite3.connect(fixture.work / "state.sqlite3")
        try:
            connection.execute(
                "UPDATE transition_history SET outcome_schema = 'transition-receipt/v1' WHERE history_id = ?",
                (package_history_id,),
            )
            connection.commit()
        finally:
            connection.close()
        open_database(fixture.work / "state.sqlite3", OpenMode.READ_ONLY).close()
        files_before = {
            path.relative_to(fixture.work).as_posix(): path.read_bytes()
            for path in fixture.work.rglob("*")
            if path.is_file()
        }

        rejected = self.review_result(
            fixture,
            {
                "kind": "package-initial",
                "checkpoint_history_id": package_history_id,
            },
        )
        self.assertEqual("rejected", rejected["status"])
        self.assertFalse(rejected["state_changed"])
        self.assertEqual(
            files_before,
            {
                path.relative_to(fixture.work).as_posix(): path.read_bytes()
                for path in fixture.work.rglob("*")
                if path.is_file()
            },
        )

    def test_review_job_rejects_invalid_correction_input_contract_without_writes(self) -> None:
        cases = (
            ("wrong-schema", "inspect/v1", '{"reason":"Fix the affected sibling."}'),
            ("malformed", "return-for-correction/v1", "[]"),
            ("noncanonical", "return-for-correction/v1", '{"reason": "Fix the affected sibling."}'),
            (
                "unknown-field",
                "return-for-correction/v1",
                '{"reason":"Fix the affected sibling.","unexpected":true}',
            ),
            ("disagreement", "return-for-correction/v1", '{"reason":"A different reason."}'),
        )
        for label, input_schema, input_json in cases:
            with self.subTest(label=label):
                fixture, package_history_id, correction_history_id = self.review_job_fixture()
                connection = sqlite3.connect(fixture.work / "state.sqlite3")
                try:
                    connection.execute(
                        "UPDATE transition_history SET input_schema = ?, input_json = ? WHERE history_id = ?",
                        (input_schema, input_json, correction_history_id),
                    )
                    connection.commit()
                finally:
                    connection.close()
                open_database(fixture.work / "state.sqlite3", OpenMode.READ_ONLY).close()
                files_before = {
                    path.relative_to(fixture.work).as_posix(): path.read_bytes()
                    for path in fixture.work.rglob("*")
                    if path.is_file()
                }

                rejected = self.review_result(
                    fixture,
                    {
                        "kind": "package-correction",
                        "checkpoint_history_id": package_history_id,
                        "correction_history_id": correction_history_id,
                    },
                )
                self.assertEqual("rejected", rejected["status"])
                self.assertFalse(rejected["state_changed"])
                self.assertEqual(
                    files_before,
                    {
                        path.relative_to(fixture.work).as_posix(): path.read_bytes()
                        for path in fixture.work.rglob("*")
                        if path.is_file()
                    },
                )

    def test_review_job_rejects_selected_receipts_owned_by_another_attempt(self) -> None:
        for selected in ("package", "correction"):
            with self.subTest(selected=selected):
                fixture, package_id, correction_id = self.review_job_fixture()
                history_id = package_id if selected == "package" else correction_id
                with contextlib.closing(sqlite3.connect(fixture.work / "state.sqlite3")) as connection, connection:
                    connection.execute(
                        "UPDATE transition_history SET subject_id = ? WHERE history_id = ?",
                        ("another-attempt", history_id),
                    )
                open_database(fixture.work / "state.sqlite3", OpenMode.READ_ONLY).close()
                before = {path: path.read_bytes() for path in fixture.work.rglob("*") if path.is_file()}
                rejected = self.review_result(
                    fixture,
                    {
                        "kind": "package-correction",
                        "checkpoint_history_id": package_id,
                        "correction_history_id": correction_id,
                    },
                )
                self.assertEqual("rejected", rejected["status"], rejected)
                self.assertEqual([], rejected["changed_surfaces"])
                self.assertEqual(
                    before, {path: path.read_bytes() for path in fixture.work.rglob("*") if path.is_file()}
                )

    def test_checkpoint_acceptance_and_return_reload_their_history_bytes_from_a_fresh_store(self) -> None:
        fixture = self.accepted_package_fixture()
        returned_candidate = "b" * 40
        self.record_review_candidate(fixture, returned_candidate)
        reason = "Fix candidate B.\nKeep the sibling unchanged."
        history_id = self.return_for_correction(fixture, reason, "fresh-store")
        reloaded = SQLiteWorkStore(resolve_durable_roots(fixture.project, fixture.work).database_path)
        receipts = {int(value.history_id): value for value in reloaded.validated_snapshot().transition_receipts}
        returned = receipts[history_id]
        self.assertEqual(
            (
                "return-for-correction/v1",
                msgspec.json.encode({"reason": reason}, order="sorted"),
                history.encode_transition_receipt_outcome(
                    evidence=reason,
                    outcome=decision_models.ActionKind.RETURN_FOR_CORRECTION.value,
                    candidate=returned_candidate,
                ),
            ),
            (returned.input_schema, bytes(returned.input_payload), bytes(returned.outcome_payload)),
        )
        accepted_input = json.loads(fixture.payload.read_text(encoding="utf-8"))
        accepted = next(value for value in receipts.values() if value.outcome_schema == "checkpoint-acceptance/v2")
        self.assertEqual(
            history.encode_checkpoint_acceptance_outcome(
                candidate=accepted_input["candidate"],
                checkpoint=accepted_input["checkpoint"],
                evidence=accepted_input["evidence"],
                outcome=decision_models.ActionKind.ACCEPT_CHECKPOINT.value,
            ),
            bytes(accepted.outcome_payload),
        )

    def test_review_job_selects_older_real_return_with_newer_review_and_third_candidate(self) -> None:
        fixture = self.rebind_after_checkpoint(self.accepted_package_fixture())
        package_receipt = next(
            value
            for value in fixture.store.validated_snapshot().transition_receipts
            if value.outcome_schema == "checkpoint-acceptance/v2"
        )

        self.record_review_candidate(fixture, "b" * 40)

        older_history_id = self.return_for_correction(fixture, "Fix candidate B.", "b")
        newer_candidate = self.submit_review(fixture, "candidate-newer", "worker-newer")
        newer_history_id = self.return_for_correction(
            fixture,
            "Fix the newer candidate.",
            "newer",
            consolidation_decision={"kind": "patch-forward", "reason": "Independent finding on newer candidate."},
        )
        review_path = fixture.work / "attempts" / "work-a-1" / "review.md"
        review_path.write_text("Candidate: candidate-newer\nFinding: newer finding.\n", encoding="utf-8")
        candidate_c = self.submit_review(fixture, "candidate-c", "worker-c")
        (fixture.work / "attempts" / "work-a-1" / "result.md").write_text("candidate C result\n", encoding="utf-8")
        before_review = fixture.store.validated_snapshot()
        selected_receipt = next(
            value for value in before_review.transition_receipts if int(value.history_id) == older_history_id
        )
        self.assertEqual(
            (
                decision_models.ActionKind.RETURN_FOR_CORRECTION,
                decision_models.AuthorizationKind.PROJECT,
                "return-for-correction:work-a-1",
                "work-a-1",
                None,
                "return-for-correction/v1",
                "transition-receipt/v1",
            ),
            (
                selected_receipt.action_kind,
                selected_receipt.authorization,
                str(selected_receipt.action_id),
                str(selected_receipt.subject_id),
                selected_receipt.artifact_ref_id,
                selected_receipt.input_schema,
                selected_receipt.outcome_schema,
            ),
        )
        self.assertEqual(b'{"reason":"Fix candidate B."}', bytes(selected_receipt.input_payload))

        job = self.review_result(
            fixture,
            {
                "kind": "package-correction",
                "candidate_revision": candidate_c,
                "checkpoint_history_id": int(package_receipt.history_id),
                "correction_history_id": older_history_id,
            },
        )
        self.assertEqual("ready", job["status"])

        self.assertLess(older_history_id, newer_history_id)
        round_view = self.json_object(job["review_round"])
        self.assertEqual(older_history_id, round_view["history_id"])
        self.assertEqual("b" * 40, round_view["candidate_revision"])
        self.assertEqual("Fix candidate B.", round_view["reason"])
        self.assertEqual(hashlib.sha256(review_path.read_bytes()).hexdigest(), round_view["review_sha256"])
        prompt_reference = self.json_object(job["prompt_reference"])
        prompt = (fixture.work / str(prompt_reference["selector"])).read_text(encoding="utf-8")
        self.assertIn(candidate_c, prompt)
        self.assertIn("candidate-newer", review_path.read_text(encoding="utf-8"))
        reloaded = fixture.store.validated_snapshot()
        receipts = {int(value.history_id): value for value in reloaded.transition_receipts}
        self.assertEqual(
            b'{"consolidation_decision":{"kind":"patch-forward","reason":"Independent finding on newer candidate."},"reason":"Fix the newer candidate.","schema":"pinboard-return-for-correction/v2"}',
            bytes(receipts[newer_history_id].input_payload),
        )
        self.assertEqual("b" * 40, msgspec.json.decode(receipts[older_history_id].outcome_payload)["candidate"])
        self.assertEqual(newer_candidate, msgspec.json.decode(receipts[newer_history_id].outcome_payload)["candidate"])

    def test_review_job_rejects_missing_or_corrupt_selected_package_bytes(self) -> None:
        for failure in ("missing", "corrupt"):
            fixture, package_history_id, _correction_history_id = self.review_job_fixture()
            package_path = fixture.work / fixture.package_reference.selector
            if failure == "missing":
                package_path.unlink()
            else:
                package_path.write_bytes(b"corrupt\n")
            arguments: JsonObject = {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "review": {
                    "attempt_id": fixture.brief.attempt_id,
                    "candidate_revision": "b" * 40,
                    "runtime": "codex",
                    "background": False,
                    "kind": "package-initial",
                    "checkpoint_history_id": package_history_id,
                },
            }
            with self.subTest(failure=failure), self.assertRaises(UnexpectedToolError) as raised:
                fixture.call_native_tool(mcp_server.REVIEW_JOB_TOOL, arguments)
            self.assertIsInstance(raised.exception.__cause__, ArtifactError)
            before = fixture.store.validated_snapshot()
            with native_tools() as native:
                response = native.advertised_reply(mcp_server.REVIEW_JOB_TOOL, arguments)
                self.assertTrue(response.is_error)
            self.assertEqual(before, fixture.store.validated_snapshot())

    def test_review_job_keeps_selected_return_and_current_review_independent(self) -> None:
        fixture, package_history_id, older_correction_history_id = self.review_job_fixture()
        review_path = fixture.work / "attempts" / "work-a-1" / "review.md"
        review_path.write_text("Candidate: candidate-newer\nFinding: newer finding.\n", encoding="utf-8")
        job = self.review_result(
            fixture,
            {
                "kind": "package-correction",
                "checkpoint_history_id": package_history_id,
                "correction_history_id": older_correction_history_id,
            },
        )
        round_view = self.json_object(job["review_round"])
        self.assertEqual("candidate-a", round_view["candidate_revision"])
        self.assertEqual(hashlib.sha256(review_path.read_bytes()).hexdigest(), round_view["review_sha256"])
        prompt_reference = self.json_object(job["prompt_reference"])
        self.assertTrue((fixture.work / str(prompt_reference["selector"])).is_file())

    def test_review_job_accepts_a_local_checkpoint_package(self) -> None:
        fixture = self.accepted_package_fixture(local=True, candidate_form="current-head")
        package_receipt = next(
            value
            for value in fixture.store.validated_snapshot().transition_receipts
            if value.outcome_schema == "checkpoint-acceptance/v2"
        )
        self.record_review_candidate(fixture, "b" * 40)
        job = self.review_result(
            fixture,
            {
                "kind": "package-initial",
                "checkpoint_history_id": int(package_receipt.history_id),
            },
        )
        selected = self.json_object(job["prior_checkpoint_package"])
        self.assertEqual("present", selected["kind"])
        package = self.package(fixture)
        assert isinstance(package, work_brief_models.CheckpointReviewPackageV3)
        self.assertEqual(package.candidate_snapshot.content_sha256, selected["candidate_sha256"])

    def test_package_aware_review_job_uses_one_bounded_read_transaction(self) -> None:
        fixture, package_history_id, correction_history_id = self.review_job_fixture()
        item_id = WorkItemId(fixture.brief.item_id)
        definition = fixture.store.read_item_definition(item_id).definition
        assert definition is not None
        note = fixture.call_advertised_tool(
            mcp_server.DESIGN_NOTE_TOOL,
            {
                "request": {
                    "operation": "publish",
                    "project_root": str(fixture.project),
                    "work_root": str(fixture.work),
                    "item_id": item_id,
                    "note": {
                        "schema": "pinboard-design-note/v1",
                        "authority": "advisory",
                        "definition_pin": {"revision": definition.revision, "digest": definition.digest},
                        "observed_base_revision": fixture.brief.base_revision,
                        "code_anchors": [],
                        "baseline_gaps": [],
                        "target_architecture": "Keep the projection with its current owner.",
                        "refactor_sequence": [],
                        "dismissed_alternatives": [],
                        "open_checks": [],
                        "verification_strategy": "Exercise the package consumer.",
                    },
                },
            },
        )
        self.assertEqual("published", note["status"], note)
        connection = sqlite3.connect(fixture.work / "state.sqlite3")
        try:
            next_history = connection.execute("SELECT max(history_id) + 1 FROM transition_history").fetchone()[0]
            next_revision = connection.execute("SELECT max(project_revision) + 1 FROM transition_history").fetchone()[0]
            connection.executemany(
                """
                INSERT INTO transition_history(
                    history_id, project_revision, action_id, action_kind, subject_id,
                    artifact_ref_id, authorization_kind, actor_task_id, actor_host_id,
                    input_schema, input_json, outcome_schema, outcome_json, committed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    (
                        next_history + index,
                        next_revision + index,
                        f"inspect:unrelated-{index}",
                        decision_models.ActionKind.INSPECT.value,
                        f"unrelated-{index}",
                        None,
                        decision_models.AuthorizationKind.PROJECT.value,
                        "observer",
                        "local",
                        "inspect/v1",
                        "{}",
                        "transition-receipt/v1",
                        '{"evidence":null,"outcome":"inspect"}',
                        SQLITE_NOW.isoformat(),
                    )
                    for index in range(200)
                ),
            )
            connection.commit()
        finally:
            connection.close()

        original_read_operation = sqlite_store.read_operation
        original_receipt_read = sqlite_state.read_history_receipt
        map_path = fixture.work / "views" / "map.html"
        previous_map = map_path.read_bytes()
        with (
            patch.object(SQLiteWorkStore, "validated_snapshot", side_effect=AssertionError("complete state used")),
            patch.object(
                SQLiteWorkStore,
                "read_project_export_batches",
                side_effect=AssertionError("project export used"),
            ),
            patch.object(sqlite_store, "read_operation", wraps=original_read_operation) as transactions,
            patch.object(design_notes, "select_for_review", wraps=design_notes.select_for_review) as note_reads,
            patch.object(sqlite_state, "read_history_receipt", wraps=original_receipt_read) as receipt_reads,
            patch("pinboard.adapters.files.root.subprocess.run", wraps=subprocess.run) as git_calls,
        ):
            job = self.review_result(
                fixture,
                {
                    "kind": "package-correction",
                    "checkpoint_history_id": package_history_id,
                    "correction_history_id": correction_history_id,
                },
            )
        self.assertEqual("ready", job["status"])
        self.assertEqual(4, transactions.call_count)  # Selected review plus single-snapshot post-commit view refresh.
        note_reads.assert_called_once()
        selected_note = note_reads.call_args
        assert selected_note is not None
        self.assertIn(selected_note.args[0], [call.args[0] for call in transactions.call_args_list])
        prompt_reference = self.json_object(job["prompt_reference"])
        prompt = (fixture.work / str(prompt_reference["selector"])).read_text(encoding="utf-8")
        self.assertIn(str(self.json_object(note["metadata"])["selector"]), prompt)
        self.assertNotEqual(previous_map, map_path.read_bytes())
        self.assertEqual(3, receipt_reads.call_count)
        shape = self.json_object(self.json_object(job["verification_packet"])["diff_shape"])
        self.assertEqual(1, shape["correction_return_count"])
        self.assertEqual({"kind": "unavailable"}, shape["retouch_history"])

        # This fixture names an unavailable commit. Allow one exact ancestry
        # check and verify that it does not lead to a history log read.
        ancestry_check = [
            "git",
            "--no-optional-locks",
            "merge-base",
            "--is-ancestor",
            fixture.brief.base_revision,
            "b" * 40,
        ]
        commands = [call.args[0] for call in git_calls.call_args_list]
        self.assertEqual(1, commands.count(ancestry_check), commands)
        allowed_git_prefixes = (
            ["rev-parse", "--path-format=absolute"],
            ["rev-parse", "--verify"],
            ["symbolic-ref", "--quiet"],
            ["--no-optional-locks", "status"],
        )
        self.assertTrue(
            all(command == ancestry_check or command[1:3] in allowed_git_prefixes for command in commands),
            commands,
        )

    def package_failure_codes(self, fixture: AcceptedPackageFixture) -> tuple[str, str]:
        validation_result, validation_stdout, validation_stderr = self.run_cli(*fixture.common, "validate", "--json")
        self.assertEqual(10, validation_result, validation_stderr)
        validation = self.json_object(json.loads(validation_stdout))
        diagnostics = validation["diagnostics"]
        if not isinstance(diagnostics, list):
            self.fail("Validation diagnostics must be a list")
        package_diagnostic = next(
            self.json_object(value)
            for value in diagnostics
            if isinstance(value, dict) and str(value.get("code", "")).startswith("CHECKPOINT_REVIEW_PACKAGE_")
        )
        export_result, export_stdout, export_stderr = self.run_cli(*fixture.common, "export", "--json")
        self.assertEqual(16, export_result, export_stderr)
        project_export = self.json_object(json.loads(export_stdout))
        self.assertNotIn("checkpoint_packages", project_export)
        return str(package_diagnostic["code"]), str(project_export["code"])

    def test_validation_reports_malformed_artifact_timestamp_without_writes(self) -> None:
        fixture = self.accepted_package_fixture()
        path = fixture.work / "state.sqlite3"
        with contextlib.closing(sqlite3.connect(path)) as connection, connection:
            connection.execute(
                "UPDATE artifact_refs SET created_at = ? WHERE artifact_ref_id = ?",
                ("invalid timestamp", fixture.package_reference.artifact_ref_id),
            )
        before = path.read_bytes()
        code, stdout, stderr = self.run_cli(*fixture.common, "validate", "--json")
        self.assertEqual(10, code, stderr)
        validation = self.json_object(json.loads(stdout))
        self.assertFalse(validation["valid"])
        diagnostics = self.json_array(validation["diagnostics"])
        self.assertEqual(
            [StorageErrorCode.INVALID_STATE.value], [self.json_object(value)["code"] for value in diagnostics]
        )
        self.assertEqual(str(path), self.json_object(diagnostics[0])["path"])
        self.assertEqual(before, path.read_bytes())

    def test_installed_commands_validate_and_export_one_linked_package_without_writes(self) -> None:
        fixture = self.accepted_package_fixture()
        database_before = (fixture.work / "state.sqlite3").read_bytes()
        files_before = {
            path.relative_to(fixture.work).as_posix(): path.read_bytes()
            for path in fixture.work.rglob("*")
            if path.is_file() and path.name != "state.sqlite3"
        }
        validation = self.run_json_cli(*fixture.common, "validate")
        self.assertTrue(validation["valid"])

        result, stdout, stderr = self.run_cli(*fixture.common, "export", "--json")
        self.assertEqual(0, result, stderr)
        project_export = msgspec.json.decode(stdout, type=ProjectExportV11, strict=True)
        self.assertEqual("pinboard-project-export/v11", project_export.schema)
        self.assertEqual((), project_export.completion_packages)
        self.assertEqual(1, len(project_export.checkpoint_packages))
        exported = project_export.checkpoint_packages[0]
        receipt = next(
            value for value in project_export.transitions if value.outcome_schema == "checkpoint-acceptance/v2"
        )
        self.assertEqual(
            {"transition-receipt/v1", "checkpoint-acceptance/v2"},
            {value.outcome_schema for value in project_export.transitions},
        )
        self.assertEqual(receipt.history_id, exported.history_id)
        self.assertEqual(int(fixture.package_reference.artifact_ref_id), exported.package_artifact_ref_id)
        self.assertEqual(self.package(fixture).candidate, exported.candidate)
        self.assertEqual(
            {value.artifact_ref_id for value in project_export.artifact_references},
            {value.artifact_ref_id for value in project_export.artifact_contents},
        )
        self.assertIn(
            exported.package_artifact_ref_id, {value.artifact_ref_id for value in project_export.artifact_references}
        )
        self.assertEqual(database_before, (fixture.work / "state.sqlite3").read_bytes())
        self.assertEqual(
            files_before,
            {
                path.relative_to(fixture.work).as_posix(): path.read_bytes()
                for path in fixture.work.rglob("*")
                if path.is_file() and path.name != "state.sqlite3"
            },
        )

    def test_completion_named_checkpoints_validate_and_export_without_writes(self) -> None:
        for checkpoint_id in ("completion", "mapping-observation-completion"):
            with self.subTest(checkpoint_id=checkpoint_id):
                fixture = self.accepted_package_fixture(checkpoint_id=checkpoint_id)
                reloaded = SQLiteWorkStore(fixture.work / "state.sqlite3").validated_snapshot()
                receipt = next(
                    value
                    for value in reloaded.transition_receipts
                    if value.outcome_schema == "checkpoint-acceptance/v2"
                )
                self.assertEqual(fixture.package_reference.artifact_ref_id, receipt.artifact_ref_id)
                files_before = {
                    path.relative_to(fixture.work): path.read_bytes()
                    for path in fixture.work.rglob("*")
                    if path.is_file()
                }
                validation = self.run_json_cli(*fixture.common, "validate")
                self.assertTrue(validation["valid"])
                code, stdout, stderr = self.run_cli(*fixture.common, "export", "--json")
                self.assertEqual(0, code, stderr)
                portable = msgspec.json.decode(stdout, type=ProjectExportV11, strict=True)
                self.assertEqual(checkpoint_id, portable.checkpoint_packages[0].checkpoint.id)
                self.assertEqual((), portable.completion_packages)
                self.assertEqual(
                    files_before,
                    {
                        path.relative_to(fixture.work): path.read_bytes()
                        for path in fixture.work.rglob("*")
                        if path.is_file()
                    },
                )

    def test_orphan_checkpoint_and_completion_packages_still_reject(self) -> None:
        for owner in (
            artifact_identity.CheckpointAddress(
                AttemptId("work-a-1"), CheckpointId("orphan"), artifact_identity.CheckpointRole.PACKAGE, 1
            ),
            artifact_identity.CompletionAddress(AttemptId("work-a-1"), artifact_identity.CompletionRole.PACKAGE, 1),
        ):
            with self.subTest(owner=owner):
                fixture = self.accepted_package_fixture(checkpoint_id="completion")
                published = write_revision(
                    resolve_durable_roots(fixture.project),
                    NewArtifact(
                        work_models.ArtifactKind.EVIDENCE, artifact_identity.artifact_key(owner), 1, ".json", b"{}\n"
                    ),
                )
                accepted = fixture.store.accept_artifact_reference(fixture.work, published, SQLITE_NOW, ownership=owner)
                self.assertNotIsInstance(accepted, DecisionFailure)
                self.assertEqual(
                    ("CHECKPOINT_REVIEW_PACKAGE_PROVENANCE_INVALID",) * 2,
                    self.package_failure_codes(fixture),
                )

    def test_collision_name_acceptance_does_not_relax_wrong_owner_or_role(self) -> None:
        for role, attempt_id in (
            (artifact_identity.CheckpointRole.REVIEW, AttemptId("work-a-1")),
            (artifact_identity.CheckpointRole.CANDIDATE, AttemptId("foreign-attempt")),
        ):
            with self.subTest(role=role, attempt=attempt_id):
                fixture = self.accepted_package_fixture(checkpoint_id="completion")
                self.assertTrue(self.run_json_cli(*fixture.common, "validate")["valid"])
                candidate = self.package(fixture).candidate_snapshot
                reference = fixture.store.read_artifact_reference(
                    work_models.ArtifactKind.EVIDENCE, candidate.key, candidate.revision
                )
                assert reference is not None
                owner = artifact_identity.CheckpointAddress(attempt_id, CheckpointId("completion"), role, 1)
                with sqlite3.connect(fixture.work / "state.sqlite3") as connection:
                    connection.execute(
                        "UPDATE artifact_ownership SET attempt_id = ?, ownership_json = ? WHERE artifact_ref_id = ?",
                        (str(attempt_id), artifact_identity.canonical_ownership(owner), int(reference.artifact_ref_id)),
                    )
                self.assertEqual(
                    ("CHECKPOINT_REVIEW_PACKAGE_PROVENANCE_INVALID",) * 2, self.package_failure_codes(fixture)
                )

    def test_nonterminal_v2_cannot_authorize_review_or_completion(self) -> None:
        fixture = self.accepted_package_fixture(local=True, candidate_form="current-head")
        fixture = self.rebind_after_checkpoint(fixture)
        retained = self.retain_v2_checkpoint(fixture)
        self.assertNotEqual(0, self.run_cli(*fixture.common, "validate", "--json")[0])
        self.assertNotEqual(0, self.run_cli(*fixture.common, "export", "--json")[0])
        candidate = self.submit_review(fixture, "terminal candidate", "worker")
        state = fixture.store.validated_snapshot()
        receipts = tuple(
            value for value in state.transition_receipts if value.outcome_schema == "checkpoint-acceptance/v2"
        )
        rejected = self.review_result(
            fixture,
            {
                "kind": "package-initial",
                "candidate_revision": candidate,
                "checkpoint_history_id": int(receipts[-1].history_id),
            },
        )
        self.assertEqual("rejected", rejected["status"])
        self.assertFalse(rejected["state_changed"])
        self.assertEqual([], rejected["changed_surfaces"])
        self.assertEqual(state, fixture.store.validated_snapshot())
        fixture = self.terminalize_brief(fixture)
        references = {value.artifact_ref_id: value for value in state.artifact_references}
        attempt_root = fixture.work / "attempts" / "work-a-1"
        payload = fixture.project / "completion.json"
        payload.write_text(
            json.dumps(
                {
                    "schema": "pinboard-reviewed-completion/v3",
                    "human_decision": "Complete this item with its reviewed outcome.",
                    "candidate": candidate,
                    "evidence": "Retired execution rejected",
                    "reviewer_task_id": "reviewer",
                    "result_sha256": hashlib.sha256((attempt_root / "result.md").read_bytes()).hexdigest(),
                    "review_sha256": hashlib.sha256((attempt_root / "review.md").read_bytes()).hexdigest(),
                    "packages": [
                        {
                            "history_id": int(row.history_id),
                            "package_sha256": references[row.artifact_ref_id].content_sha256,
                            "disposition": "revalidated",
                            "evidence": "Exact selected history",
                        }
                        for row in receipts
                        if row.artifact_ref_id is not None
                    ],
                }
            )
        )
        before = fixture.store.validated_snapshot()
        result = self.transition_result(
            fixture,
            self.project_action(fixture, "complete:work-a-1"),
            self.json_object(json.loads(payload.read_text())),
        )
        self.assertEqual("rejected", result["status"])
        self.assertEqual([], result["changed_surfaces"])
        self.assertEqual(before, fixture.store.validated_snapshot())
        reference = next(
            value for value in before.artifact_references if value.key == "work-a-1-historical-package-review-package"
        )
        self.assertEqual(retained, (fixture.work / reference.selector).read_bytes())

    def test_covered_completion_consumes_the_complete_checkpoint_set_and_reloads(  # noqa: PLR0915 - one installed terminal journey
        self,
    ) -> None:
        fixture = self.accepted_package_fixture(local=True, candidate_form="current-head")
        fixture = self.terminalize_brief(self.rebind_after_checkpoint(fixture))
        attempt_root = fixture.work / "attempts" / "work-a-1"
        result_bytes = b"terminal result\n"
        review_bytes = b"terminal independent review\n"
        (attempt_root / "result.md").write_bytes(result_bytes)
        (attempt_root / "review.md").write_bytes(review_bytes)
        state = fixture.store.validated_snapshot()
        checkpoint_receipt = next(
            value for value in state.transition_receipts if value.outcome_schema == "checkpoint-acceptance/v2"
        )
        covered_value: JsonObject = {
            "schema": "pinboard-reviewed-completion/v3",
            "human_decision": "Complete this item with its reviewed outcome.",
            "candidate": "terminal-candidate",
            "evidence": "all checkpoint evidence remains complete",
            "reviewer_task_id": "terminal-reviewer",
            "result_sha256": hashlib.sha256(result_bytes).hexdigest(),
            "review_sha256": hashlib.sha256(review_bytes).hexdigest(),
            "packages": [
                {
                    "history_id": int(checkpoint_receipt.history_id),
                    "package_sha256": fixture.package_reference.content_sha256,
                    "disposition": "revalidated",
                    "evidence": "the final relationship was rechecked",
                }
            ],
        }
        active_action = self.project_action(fixture, "continue:work-a-1")
        active_action["action_id"] = {"kind": "complete", "subject": "work-a-1"}
        active_action["authorization"] = "project"
        active_payload = fixture.project / "covered-complete-active.json"
        active_payload.write_text(json.dumps(covered_value), encoding="utf-8")
        before_active_rejection = fixture.store.validated_snapshot()
        with patch(
            "pinboard.adapters.lifecycle_artifacts.ArtifactRepository.publish",
            side_effect=AssertionError("covered active-state cross-use published evidence"),
        ):
            active_result = self.transition_result(fixture, active_action, covered_value)
        self.assertEqual("rejected", active_result["status"])
        self.assertEqual(before_active_rejection, fixture.store.validated_snapshot())

        terminal_candidate = self.submit_review(fixture, "terminal-candidate", "terminal-worker")
        covered_value["candidate"] = terminal_candidate
        self.record_commissioned_review(fixture, terminal_candidate, "terminal-reviewer")
        complete_action = self.project_action(fixture, "complete:work-a-1")

        direct_payload = fixture.project / "direct-complete.json"
        direct_payload.write_text('{"evidence":"must not bypass checkpoint evidence"}', encoding="utf-8")
        before_direct = fixture.store.validated_snapshot()
        direct_result = self.transition_result(
            fixture, complete_action, {"evidence": "must not bypass checkpoint evidence"}
        )
        self.assertEqual("rejected", direct_result["status"])
        self.assertEqual(before_direct, fixture.store.validated_snapshot())

        payload = fixture.project / "covered-complete.json"
        payload.write_text(json.dumps(covered_value), encoding="utf-8")

        prepublication_rejections: tuple[tuple[str, JsonObject, str], ...] = (
            ("candidate", {"candidate": "different-candidate"}, "review-owner"),
            ("brief-owner", {"reviewer_task_id": fixture.brief.owner_task_id}, "different-outcome-owner"),
            ("invoking-task", {}, "terminal-reviewer"),
        )
        for suffix, changes, task_id in prepublication_rejections:
            rejected_payload = fixture.project / f"covered-complete-{suffix}.json"
            rejected_payload.write_text(
                json.dumps(self.json_object(json.loads(payload.read_text(encoding="utf-8"))) | changes),
                encoding="utf-8",
            )
            before_rejection = fixture.store.validated_snapshot()
            with (
                self.subTest(prepublication_rejection=suffix),
                patch(
                    "pinboard.adapters.lifecycle_artifacts.ArtifactRepository.publish",
                    side_effect=AssertionError("publisher called before covered preflight completed"),
                ),
            ):
                request = self.native_transition_request(
                    fixture, complete_action, covered_value | changes, task_id=task_id
                )
                rejected_result = call_native_tool(mcp_server.TRANSITION_TOOL, request)
                self.assertEqual("rejected", rejected_result["status"])
                self.assertEqual(before_rejection, fixture.store.validated_snapshot())

        wrong_digest = fixture.project / "covered-complete-wrong-digest.json"
        wrong_value = self.json_object(json.loads(payload.read_text(encoding="utf-8")))
        wrong_value["review_sha256"] = "0" * 64
        wrong_digest.write_text(json.dumps(wrong_value), encoding="utf-8")
        with patch(
            "pinboard.adapters.lifecycle_artifacts.ArtifactRepository.publish",
            side_effect=AssertionError("publisher called before digest match"),
        ):
            wrong_result = self.transition_result(fixture, complete_action, wrong_value)
        self.assertEqual("rejected", wrong_result["status"])

        before_publication_failure = fixture.store.validated_snapshot()
        with (
            patch(
                "pinboard.adapters.lifecycle_artifacts.ArtifactRepository.publish",
                side_effect=ArtifactError(ArtifactErrorCode.STORAGE_IO_ERROR, "injected first publication failure"),
            ),
            self.assertRaises(UnexpectedToolError) as raised,
        ):
            self.transition_result(fixture, complete_action, covered_value)
        self.assertIsInstance(raised.exception.__cause__, ArtifactError)
        self.assertEqual(before_publication_failure, fixture.store.validated_snapshot())

        before_store_failure = fixture.store.validated_snapshot()
        with patch(
            "pinboard.adapters.lifecycle_artifacts.service.decide_and_commit_covered_completion",
            side_effect=StorageError(StorageErrorCode.OPERATION_FAILED, "injected covered commit failure"),
        ):
            store_failure = self.transition_result(fixture, complete_action, covered_value)
        self.assertEqual(before_store_failure, fixture.store.validated_snapshot())
        self.assertEqual("failed-after-publication", store_failure["status"], store_failure)
        self.assertTrue(store_failure["state_changed"])
        self.assertEqual(["immutable-artifact"], store_failure["changed_surfaces"])
        observed = store_failure["observed"]
        self.assertIsInstance(observed, list)
        assert isinstance(observed, list)
        self.assertEqual(3, len(observed))

        self.transition_json(fixture, complete_action, payload)

        completed = SQLiteWorkStore(fixture.work / "state.sqlite3").validated_snapshot()
        attempt = next(value for value in completed.lifecycle.attempts if value.attempt_id == AttemptId("work-a-1"))
        receipt = completed.transition_receipts[-1]
        self.assertEqual(work_models.AttemptState.DONE, attempt.state)
        self.assertIsNotNone(attempt.result_artifact_ref_id)
        self.assertEqual("pinboard-reviewed-completion/v3", receipt.input_schema)
        self.assertEqual("completion-acceptance/v2", receipt.outcome_schema)
        self.assertIsNotNone(receipt.artifact_ref_id)
        validation = self.run_json_cli(*fixture.common, "validate")
        self.assertTrue(validation["valid"])
        export_result, export_stdout, export_stderr = self.run_cli(*fixture.common, "export", "--json")
        self.assertEqual(0, export_result, export_stderr)
        portable = msgspec.json.decode(export_stdout, type=ProjectExportV11, strict=True)
        self.assertEqual(1, len(portable.completion_packages))
        self.assertEqual(
            int(checkpoint_receipt.history_id), portable.completion_packages[0].checkpoint_coverage[0].history_id
        )

        completion_receipt = completed.transition_receipts[-1]
        original_input = bytes(completion_receipt.input_payload).decode()
        original_value = self.json_object(json.loads(original_input))

        def changed_input(field: str, value: JsonValue) -> str:
            changed = dict(original_value)
            changed[field] = value
            return json.dumps(changed, sort_keys=True, separators=(",", ":"))

        packages = original_value["packages"]
        assert isinstance(packages, list)
        package_row = self.json_object(packages[0])

        def changed_package_row(field: str, value: JsonValue) -> str:
            changed = dict(package_row)
            changed[field] = value
            return changed_input("packages", [changed])

        actor_task_id = str(completion_receipt.actor_task_id)
        actor_host_id = str(completion_receipt.actor_host_id)
        top_level_changes: tuple[tuple[str, JsonValue], ...] = (
            ("schema", "pinboard-unknown/v1"),
            ("candidate", "different-candidate"),
            ("evidence", "different evidence"),
            ("reviewer_task_id", "different-reviewer"),
            ("result_sha256", "0" * 64),
            ("review_sha256", "0" * 64),
        )
        package_changes: tuple[tuple[str, JsonValue], ...] = (
            ("history_id", int(checkpoint_receipt.history_id) + 1),
            ("package_sha256", "0" * 64),
            ("disposition", "reused"),
            ("evidence", "different package evidence"),
        )
        receipt_corruptions: tuple[tuple[str, str, str, str | None, str | None], ...] = (
            ("legacy-input", "decision/v1", "{}", actor_task_id, actor_host_id),
            *(
                (
                    f"wrong-{field}",
                    completion_receipt.input_schema,
                    changed_input(field, value),
                    actor_task_id,
                    actor_host_id,
                )
                for field, value in top_level_changes
            ),
            *(
                (
                    f"wrong-package-{field}",
                    completion_receipt.input_schema,
                    changed_package_row(field, value),
                    actor_task_id,
                    actor_host_id,
                )
                for field, value in package_changes
            ),
            (
                "noncanonical-input",
                completion_receipt.input_schema,
                f"{original_input} ",
                actor_task_id,
                actor_host_id,
            ),
            (
                "stored-reviewer-invoker-collision",
                completion_receipt.input_schema,
                original_input,
                "terminal-reviewer",
                actor_host_id,
            ),
            (
                "missing-actor-task",
                completion_receipt.input_schema,
                original_input,
                None,
                actor_host_id,
            ),
            (
                "missing-actor-host",
                completion_receipt.input_schema,
                original_input,
                actor_task_id,
                None,
            ),
        )
        for label, input_schema, input_json, stored_task_id, stored_host_id in receipt_corruptions:
            with self.subTest(completion_receipt=label):
                connection = sqlite3.connect(fixture.work / "state.sqlite3")
                try:
                    connection.execute(
                        """
                        UPDATE transition_history
                        SET input_schema = ?, input_json = ?, actor_task_id = ?, actor_host_id = ?
                        WHERE history_id = ?
                        """,
                        (
                            input_schema,
                            input_json,
                            stored_task_id,
                            stored_host_id,
                            int(completion_receipt.history_id),
                        ),
                    )
                    connection.commit()
                finally:
                    connection.close()
                validation_code, export_code = self.package_failure_codes(fixture)
                self.assertEqual(validation_code, export_code)
        connection = sqlite3.connect(fixture.work / "state.sqlite3")
        try:
            connection.execute(
                """
                UPDATE transition_history
                SET input_schema = ?, input_json = ?, actor_task_id = ?, actor_host_id = ?
                WHERE history_id = ?
                """,
                (
                    completion_receipt.input_schema,
                    original_input,
                    actor_task_id,
                    actor_host_id,
                    int(completion_receipt.history_id),
                ),
            )
            connection.commit()
        finally:
            connection.close()

    def test_validation_uses_only_its_snapshot_across_a_disjoint_commit(self) -> None:
        fixture = self.accepted_package_fixture()
        original_snapshot = SQLiteWorkStore.validated_snapshot
        snapshot_reads = 0

        def snapshot_then_commit(store: SQLiteWorkStore) -> stored_state.StoredWorkState:
            nonlocal snapshot_reads
            snapshot_reads += 1
            state = original_snapshot(store)
            connection = sqlite3.connect(fixture.work / "state.sqlite3")
            try:
                connection.execute("UPDATE project_meta SET revision = revision + 1")
                connection.commit()
            finally:
                connection.close()
            return state

        with patch.object(SQLiteWorkStore, "validated_snapshot", snapshot_then_commit):
            validation = self.run_json_cli(*fixture.common, "validate")
        self.assertTrue(validation["valid"])
        self.assertEqual(1, snapshot_reads)

    def corrupt_candidate_identity(
        self,
        case: str,
        fixture: AcceptedPackageFixture,
        package: work_brief_models.CheckpointReviewPackageV3,
    ) -> bool:
        if case == "candidate-snapshot":
            assert isinstance(package, work_brief_models.CheckpointReviewPackageV3)
            self.replace_package(
                fixture,
                replace_struct(
                    package,
                    candidate_snapshot=replace_struct(package.candidate_snapshot, key="missing-candidate"),
                ),
            )
        elif case == "candidate-bytes":
            assert isinstance(package, work_brief_models.CheckpointReviewPackageV3)
            candidate_reference = next(
                value
                for value in fixture.store.validated_snapshot().artifact_references
                if value.key == package.candidate_snapshot.key
            )
            self.replace_artifact_bytes(fixture, candidate_reference, b"different candidate bytes\n")
        elif case == "candidate-reference":
            assert isinstance(package, work_brief_models.CheckpointReviewPackageV3)
            candidate_reference = next(
                value
                for value in fixture.store.validated_snapshot().artifact_references
                if value.key == package.candidate_snapshot.key
            )
            with contextlib.closing(sqlite3.connect(fixture.work / "state.sqlite3")) as connection, connection:
                connection.execute(
                    "DELETE FROM artifact_ownership WHERE artifact_ref_id = ?",
                    (int(candidate_reference.artifact_ref_id),),
                )
                connection.execute(
                    "DELETE FROM artifact_refs WHERE artifact_ref_id = ?",
                    (int(candidate_reference.artifact_ref_id),),
                )
        else:
            return False
        return True

    def corrupt_package_identity(
        self,
        case: str,
        fixture: AcceptedPackageFixture,
        package: work_brief_models.CheckpointReviewPackageV3,
    ) -> bool:
        if self.corrupt_candidate_identity(case, fixture, package):
            return True
        if case == "malformed":
            self.replace_artifact_bytes(fixture, fixture.package_reference, b"{}\n")
        elif case == "noncanonical":
            self.replace_artifact_bytes(
                fixture,
                fixture.package_reference,
                b" " + canonical_checkpoint_review_package_bytes(package),
            )
        elif case == "receipt-outcome":
            receipt = next(
                value
                for value in fixture.store.validated_snapshot().transition_receipts
                if value.outcome_schema == "checkpoint-acceptance/v2"
            )
            outcome = msgspec.json.decode(bytes(receipt.outcome_payload), type=CheckpointAcceptanceOutcome)
            connection = sqlite3.connect(fixture.work / "state.sqlite3")
            try:
                connection.execute(
                    "UPDATE transition_history SET outcome_json = ? WHERE history_id = ?",
                    (
                        msgspec.json.encode(replace_struct(outcome, candidate="different"), order="sorted").decode(),
                        int(receipt.history_id),
                    ),
                )
                connection.commit()
            finally:
                connection.close()
        elif case == "attempt-item":
            self.replace_package(fixture, replace_struct(package, item_id="work-c"))
        elif case == "accepted-scope":
            self.replace_package(
                fixture,
                replace_struct(
                    package,
                    accepted_scope=work_brief_models.AcceptedScope(package.accepted_scope.revision, "f" * 64),
                ),
            )
        elif case == "checkpoint-digest":
            basis = package.review_basis
            assert isinstance(basis, work_brief_models.CrossBoundaryReviewBasis)
            digest = "f" * 64
            self.replace_package(
                fixture,
                replace_struct(
                    package,
                    checkpoint=replace_struct(package.checkpoint, sha256=digest),
                    review_basis=replace_struct(basis, checkpoint_sha256=digest),
                ),
            )
        elif case == "accepted-brief":
            self.replace_package(
                fixture,
                replace_struct(
                    package,
                    accepted_brief=replace_struct(package.accepted_brief, key="missing-accepted-brief"),
                ),
            )
        elif case == "result":
            self.replace_package(
                fixture, replace_struct(package, result=replace_struct(package.result, key="missing-result"))
            )
        elif case == "implementation-review":
            self.replace_package(
                fixture,
                replace_struct(
                    package,
                    implementation_review=replace_struct(
                        package.implementation_review,
                        key="missing-implementation-review",
                    ),
                ),
            )
        else:
            return False
        return True

    def corrupt_package_review(
        self,
        case: str,
        fixture: AcceptedPackageFixture,
        package: work_brief_models.CheckpointReviewPackageV3,
    ) -> None:
        basis = package.review_basis
        assert isinstance(basis, work_brief_models.CrossBoundaryReviewBasis)
        if case == "brief-review":
            replacement = replace_struct(basis, brief_review=replace_struct(basis.brief_review, key="missing-review"))
            self.replace_package(fixture, replace_struct(package, review_basis=replacement))
            return
        if case == "authority-set":
            replacement = replace_struct(basis, reviewed_authority_set_sha256="f" * 64)
            self.replace_package(fixture, replace_struct(package, review_basis=replacement))
            return
        references = fixture.store.validated_snapshot().artifact_references
        ready_reference = next(
            value
            for value in references
            if (value.kind.value, value.key, value.revision)
            == (basis.brief_review.kind, basis.brief_review.key, basis.brief_review.revision)
        )
        review = decode_canonical_work_brief_review((fixture.work / ready_reference.selector).read_bytes())
        if isinstance(review, work_brief_models.WorkBriefFailure):
            self.fail(str(review))
        review_bytes = canonical_work_brief_review_bytes(
            replace_struct(review, reviewer_task_id=fixture.brief.owner_task_id)
        )
        self.replace_artifact_bytes(fixture, ready_reference, review_bytes)
        updated_review_identity = replace_struct(
            basis.brief_review,
            content_sha256=hashlib.sha256(review_bytes).hexdigest(),
            size_bytes=len(review_bytes),
        )
        self.replace_package(
            fixture,
            replace_struct(
                package,
                review_basis=replace_struct(basis, brief_review=updated_review_identity),
            ),
        )

    def test_validation_and_export_share_the_package_failure_family(self) -> None:
        cases = (
            "malformed",
            "noncanonical",
            "receipt-outcome",
            "attempt-item",
            "accepted-scope",
            "checkpoint-digest",
            "accepted-brief",
            "candidate-snapshot",
            "candidate-bytes",
            "candidate-reference",
            "result",
            "implementation-review",
            "brief-review",
            "authority-set",
            "reviewer-relationship",
        )
        for case in cases:
            with self.subTest(case=case):
                fixture = self.accepted_package_fixture()
                package = self.package(fixture)
                if not self.corrupt_package_identity(case, fixture, package):
                    self.corrupt_package_review(case, fixture, package)
                validation_code, export_code = self.package_failure_codes(fixture)
                self.assertEqual(validation_code, export_code)

    def test_historical_package_survives_current_brief_link_drift(self) -> None:
        fixture = self.accepted_package_fixture()
        checkpoint = fixture.brief.checkpoint
        assert isinstance(checkpoint, work_brief_models.CrossBoundaryCheckpoint)
        replacement_brief = replace_struct(
            fixture.brief,
            artifact_revision=2,
            branch="codex/later-work-a",
            base_revision="later-base-revision",
            checkpoint=replace_struct(checkpoint, checkpoint_id="later-checkpoint"),
        )
        published = write_revision(
            resolve_durable_roots(fixture.project),
            NewArtifact(
                work_models.ArtifactKind.BRIEF,
                replacement_brief.attempt_id,
                replacement_brief.artifact_revision,
                ".json",
                canonical_work_brief_bytes(replacement_brief),
            ),
        )
        accepted = fixture.store.accept_artifact_reference(
            fixture.work,
            published,
            SQLITE_NOW,
            ownership=artifact_identity.AttemptMembership(
                AttemptId(replacement_brief.attempt_id), artifact_identity.AttemptRole.SOURCE
            ),
        )
        if isinstance(accepted, DecisionFailure):
            self.fail(str(accepted))
        connection = sqlite3.connect(fixture.work / "state.sqlite3")
        try:
            connection.execute(
                """
                UPDATE attempts
                SET brief_artifact_ref_id = ?, branch = ?, base_revision = ?
                WHERE attempt_id = 'work-a-1'
                """,
                (
                    int(accepted.reference.artifact_ref_id),
                    replacement_brief.branch,
                    replacement_brief.base_revision,
                ),
            )
            connection.commit()
        finally:
            connection.close()

        validation = self.run_json_cli(*fixture.common, "validate")
        self.assertTrue(validation["valid"])
        result, stdout, stderr = self.run_cli(*fixture.common, "export", "--json")
        self.assertEqual(0, result, stderr)
        project_export = msgspec.json.decode(stdout, type=ProjectExportV11, strict=True)
        self.assertEqual(fixture.brief.checkpoint.checkpoint_id, project_export.checkpoint_packages[0].checkpoint.id)

    def test_local_package_validates_without_a_ready_review(self) -> None:
        fixture = self.accepted_package_fixture(local=True)

        validation = self.run_json_cli(*fixture.common, "validate")
        self.assertTrue(validation["valid"])
        result, stdout, stderr = self.run_cli(*fixture.common, "export", "--json")
        self.assertEqual(0, result, stderr)
        project_export = msgspec.json.decode(stdout, type=ProjectExportV11, strict=True)
        self.assertEqual("local-package", project_export.checkpoint_packages[0].checkpoint.id)


if __name__ == "__main__":
    unittest.main()
