"""Golden predecessor fixture corpus tests covering decoders, migration, validate, and project export."""

import contextlib
import hashlib
import io
import json
import shutil
import sqlite3
import subprocess
import tempfile
from dataclasses import replace
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

import msgspec

from pinboard.adapters.sqlite import database
from pinboard.adapters.sqlite import state as sqlite_state
from pinboard.adapters.sqlite.database import open_database
from pinboard.adapters.sqlite.errors import StorageError
from pinboard.adapters.sqlite.migration import schema_procedure, schema_queue_revision_v19
from pinboard.adapters.sqlite.migration.legacy_artifacts import read_legacy_reference
from pinboard.adapters.sqlite.models import OpenMode
from pinboard.adapters.sqlite.store import SQLiteWorkStore
from pinboard.application import (
    candidate_snapshots,
    checkpoint_packages,
    close_compatibility,
    definition_compatibility,
    history_archives,
    lifecycle_packages,
    project_export,
    work_brief_compatibility_models,
    work_brief_models,
    work_briefs,
)
from pinboard.cli.entrypoint import main as cli_main
from pinboard.domain import decision_models, work_models
from pinboard.mcp import tool_names
from pinboard.mcp.contracts import StorageRecoveryUnchanged
from tests.native_support import call_advertised_tool
from tests.sqlite_support import (
    inspect_state,
)
from tests.support import JsonObject

CORPUS_ROOT = Path(__file__).resolve().parent / "fixtures" / "predecessor_corpus"
ARTIFACTS_DIR = CORPUS_ROOT / "artifacts"
SQLITE_V18_BOARD = CORPUS_ROOT / "sqlite_v18_board"
SQLITE_V19_BOARD = CORPUS_ROOT / "sqlite_v19_board"
SQLITE_V19_DATABASE = CORPUS_ROOT / "sqlite_v19_state.sqlite3"
SQLITE_V20_DATABASE = CORPUS_ROOT / "sqlite_v20_state.sqlite3"
RELEASED_EXPORT_V10 = CORPUS_ROOT / "main-project-export-v10.json"


def _run_cli(args: list[str]) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        status = cli_main(args)
    return status, stdout.getvalue(), stderr.getvalue()


class PredecessorCorpusArtifactsTest(TestCase):
    def test_released_brief_and_review_fixtures_decode_and_reject_tampering(self) -> None:
        brief_v2 = work_briefs.decode_canonical_historical_work_brief(
            (ARTIFACTS_DIR / "work-brief-v2.json").read_bytes()
        )
        self.assertIsInstance(brief_v2, work_brief_compatibility_models.HistoricalWorkBriefV2)
        brief_v3 = work_briefs.decode_canonical_historical_work_brief(
            (ARTIFACTS_DIR / "work-brief-v3.json").read_bytes()
        )
        self.assertIsInstance(brief_v3, work_brief_compatibility_models.HistoricalWorkBriefV3)
        brief_v4 = work_briefs.decode_canonical_accepted_brief((ARTIFACTS_DIR / "work-brief-v4.json").read_bytes())
        self.assertIsInstance(brief_v4, work_brief_models.CompatibilityWorkBriefV4)
        v5_bytes = (ARTIFACTS_DIR / "work-brief-v5.json").read_bytes()
        brief_v5 = work_briefs.decode_canonical_accepted_brief(v5_bytes)
        assert isinstance(brief_v5, work_brief_models.CompatibilityWorkBriefV5)
        self.assertEqual(v5_bytes, work_briefs.canonical_work_brief_bytes(brief_v5))
        self.assertEqual(brief_v5, work_briefs.decode_canonical_historical_work_brief(v5_bytes))
        self.assertIsInstance(
            work_briefs.decode_canonical_accepted_brief(v5_bytes.rstrip()), work_brief_models.WorkBriefFailure
        )
        small_v1 = work_briefs.decode_canonical_accepted_brief(
            (ARTIFACTS_DIR / "small-work-brief-v1.json").read_bytes()
        )
        self.assertIsInstance(small_v1, work_brief_models.SmallWorkBrief)

        review_v2 = work_brief_compatibility_models.decode_canonical_historical_work_brief_review(
            (ARTIFACTS_DIR / "work-brief-review-v2.json").read_bytes()
        )
        self.assertIsInstance(review_v2, work_brief_compatibility_models.HistoricalWorkBriefReviewV2)
        review_v3 = work_briefs.decode_canonical_work_brief_review(
            (ARTIFACTS_DIR / "work-brief-review-v3.json").read_bytes()
        )
        self.assertIsInstance(review_v3, work_brief_models.WorkBriefReview)

    def test_mixed_nested_correction_source_review_wrappers(self) -> None:
        v1_v2_bytes = (ARTIFACTS_DIR / "correction-source-review-v1-wrapping-v2.json").read_bytes()
        decoded_hist = work_brief_compatibility_models.decode_canonical_historical_correction_source_review(v1_v2_bytes)
        self.assertIsInstance(decoded_hist, work_brief_compatibility_models.HistoricalCorrectionSourceReviewV1)
        # Live CorrectionSourceReview (v3 inner) must reject the v2-wrapped historical artifact.
        with self.assertRaises(msgspec.DecodeError):
            msgspec.json.decode(v1_v2_bytes, type=work_brief_models.CorrectionSourceReview, strict=True)
        # Tampered bytes fail canonicality or schema validation.
        tampered = work_brief_compatibility_models.decode_canonical_historical_correction_source_review(
            v1_v2_bytes.rstrip()
        )
        self.assertIsInstance(tampered, work_brief_models.WorkBriefFailure)

        v1_v3 = msgspec.json.decode(
            (ARTIFACTS_DIR / "correction-source-review-v1-wrapping-v3.json").read_bytes(),
            type=work_brief_models.CorrectionSourceReview,
            strict=True,
        )
        self.assertEqual("pinboard-work-brief-review/v3", v1_v3.contract_review.schema)

        v2_corr = msgspec.json.decode(
            (ARTIFACTS_DIR / "correction-source-review-v2.json").read_bytes(),
            type=work_brief_models.ReusedCoverageCorrectionReview,
            strict=True,
        )
        self.assertEqual("pinboard-correction-source-review/v2", v2_corr.schema)

        current_corr = msgspec.json.decode(
            (ARTIFACTS_DIR / "current-correction-source-review-v1.json").read_bytes(),
            type=work_brief_models.CurrentCorrectionReview,
            strict=True,
        )
        self.assertIsInstance(current_corr, work_brief_models.CurrentCrossBoundaryCorrectionReview)

    def test_dormant_v1_working_tree_snapshot_decodes_read_only_and_refuses_live_paths(self) -> None:
        wt_v1_bytes = (ARTIFACTS_DIR / "candidate-snapshot-v1-working-tree.json").read_bytes()
        decoded = candidate_snapshots.decode_historical_working_tree_candidate_snapshot(wt_v1_bytes)
        self.assertIsInstance(decoded, candidate_snapshots.HistoricalWorkingTreeCandidateSnapshotV1)
        self.assertTrue(decoded.candidate.startswith("working-tree-sha256:"))
        # Live candidate snapshot decoder (used by REVIEW, restore, dispatch) refuses dormant v1 working-tree snapshots.
        with self.assertRaises(msgspec.DecodeError):
            candidate_snapshots.decode_candidate_snapshot(wt_v1_bytes)
        # Tampered diff digest must fail read-only historical decoding too.
        payload = json.loads(wt_v1_bytes)
        payload["candidate"] = "working-tree-sha256:" + ("0" * 64)
        with self.assertRaises((msgspec.DecodeError, ValueError)):
            candidate_snapshots.decode_historical_working_tree_candidate_snapshot(
                msgspec.json.encode(payload, order="sorted")
            )
        # Active v1 commit, v2 working-tree, and v3 commit snapshots still decode via live decoder.
        self.assertIsInstance(
            candidate_snapshots.decode_candidate_snapshot(
                (ARTIFACTS_DIR / "candidate-snapshot-v1-commit.json").read_bytes()
            ),
            candidate_snapshots.CommitCandidateSnapshot,
        )
        self.assertIsInstance(
            candidate_snapshots.decode_candidate_snapshot(
                (ARTIFACTS_DIR / "candidate-snapshot-v2-working-tree.json").read_bytes()
            ),
            candidate_snapshots.WorkingTreeCandidateSnapshot,
        )
        self.assertIsInstance(
            candidate_snapshots.decode_candidate_snapshot(
                (ARTIFACTS_DIR / "candidate-snapshot-v3-commit.json").read_bytes()
            ),
            candidate_snapshots.DeclaredCommitCandidateSnapshot,
        )

    def test_completion_packages_and_historical_receipts_decode_cleanly(self) -> None:
        pkg_v1 = work_briefs.decode_completion_history_package(
            (ARTIFACTS_DIR / "completion-review-package-v1.json").read_bytes()
        )
        self.assertIsInstance(pkg_v1, work_brief_compatibility_models.HistoricalCompletionReviewPackageV1)
        pkg_v2 = work_briefs.decode_completion_history_package(
            (ARTIFACTS_DIR / "completion-review-package-v2.json").read_bytes()
        )
        self.assertIsInstance(pkg_v2, work_brief_models.CompletionReviewPackage)
        pkg_v3 = work_briefs.decode_completion_history_package(
            (ARTIFACTS_DIR / "completion-review-package-v3.json").read_bytes()
        )
        self.assertIsInstance(pkg_v3, work_brief_compatibility_models.HistoricalVerifiedCompletionReviewPackageV3)
        pkg_v4 = work_briefs.decode_completion_history_package(
            (ARTIFACTS_DIR / "completion-review-package-v4.json").read_bytes()
        )
        self.assertIsInstance(pkg_v4, work_brief_models.VerifiedCompletionReviewPackage)

        cov_v1 = msgspec.json.decode(
            (ARTIFACTS_DIR / "covered-completion-receipt-v1.json").read_bytes(),
            type=work_brief_compatibility_models.HistoricalCoveredCompletionInput,
            strict=True,
        )
        self.assertEqual("pinboard-covered-completion/v1", cov_v1.schema)
        rev_v2 = msgspec.json.decode(
            (ARTIFACTS_DIR / "reviewed-completion-receipt-v2.json").read_bytes(),
            type=work_brief_compatibility_models.HistoricalReviewedCompletionInputV2,
            strict=True,
        )
        self.assertEqual("pinboard-reviewed-completion/v2", rev_v2.schema)
        close_v1 = msgspec.json.decode(
            (ARTIFACTS_DIR / "close-decision-dropped-v1.json").read_bytes(),
            type=close_compatibility.StoredCloseDecisionInput,
            strict=True,
        )
        self.assertEqual("dropped", close_v1.outcome.value)
        def_v1 = msgspec.json.decode(
            (ARTIFACTS_DIR / "definition-v1.json").read_bytes(),
            type=definition_compatibility.HistoricalDefinitionV1,
            strict=True,
        )
        self.assertEqual("Historical v1 item", def_v1.title)


class PredecessorSqliteBoardTest(TestCase):
    def _copy_frozen_v18_board(self) -> tuple[Path, Path]:
        temp_root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="pinboard-corpus-v18-"))).resolve()
        project_root = temp_root / "repo"
        project_root.mkdir()
        subprocess.run(["git", "-C", str(project_root), "init", "-q"], check=True)
        work_root = temp_root / ".pinboard"
        shutil.copytree(SQLITE_V18_BOARD, work_root)
        return project_root, work_root

    def test_frozen_v18_board_migrates_validates_exports_and_reverses(self) -> None:
        project_root, work_root = self._copy_frozen_v18_board()
        db_path = work_root / "state.sqlite3"
        original_v18_bytes = db_path.read_bytes()

        # Ordinary read refuses unmigrated sqlite-v18 without auto-migrating.
        with self.assertRaises(StorageError):
            open_database(db_path, OpenMode.READ_ONLY)
        self.assertEqual(original_v18_bytes, db_path.read_bytes())

        # Preview + apply sqlite-v18 -> sqlite-v19 succeeds across Bug 1 (v2-inner correction review) and Bug 2 (sealed v3).
        planned = schema_procedure.preview_schema(db_path)
        assert isinstance(planned, schema_procedure.PlannedSchema), planned
        self.assertEqual("pinboard-schema-plan/v13", planned.plan.schema)
        applied = schema_procedure.apply_schema(db_path, planned.plan_id)
        assert isinstance(applied, schema_procedure.AppliedSchema), applied
        self.assertEqual(19, applied.resulting_version)
        with contextlib.closing(sqlite3.connect(db_path)) as connection:
            database._verify_v19_schema(connection)
        v19_bytes = db_path.read_bytes()
        queue_plan = self.apply_queue_migration(db_path)
        v20_bytes = db_path.read_bytes()
        note_plan = self.apply_design_note_migration(db_path)
        v21_bytes = db_path.read_bytes()
        review_pause_plan = self.apply_review_pause_migration(db_path)
        artifact_plan = self.apply_artifact_migration(db_path)

        # Validate passes with zero errors (preserving sealed pre-v19 v3 completion package under single-brief rule!).
        rc_val, out_val, _ = _run_cli(
            ["--project-root", str(project_root), "--work-root", str(work_root), "validate", "--json"]
        )
        self.assertEqual(0, rc_val, out_val)
        val_json = json.loads(out_val)
        errors = [d for d in val_json["diagnostics"] if d["severity"] == "error"]
        self.assertEqual([], errors)

        # Project export v12 succeeds with explicit brief derivations, carried bindings, and sealed v3 completion package.
        rc_exp, out_exp, err_exp = _run_cli(
            ["--project-root", str(project_root), "--work-root", str(work_root), "export", "--json"]
        )
        self.assertEqual(0, rc_exp, err_exp)
        exported = json.loads(out_exp)
        self.assertEqual("pinboard-project-export/v13", exported["schema"])
        self.assertEqual("sqlite-v23", exported["authority"])
        self.assertEqual(1, len(exported["brief_derivations"]))
        binding_kinds = {row["binding_kind"] for row in exported["brief_review_bindings"]}
        self.assertEqual({"direct", "carried"}, binding_kinds)
        self.assertEqual([], exported["completion_packages"])

        self.reverse_artifact_migration(db_path, artifact_plan)
        self.reverse_review_pause_migration(db_path, review_pause_plan, v21_bytes)
        self.reverse_design_note_migration(db_path, note_plan, v20_bytes)
        self.reverse_queue_migration(db_path, queue_plan, v19_bytes)

        # Reversal restores the exact predecessor v18 database bytes.
        rev_planned = schema_procedure.preview_schema(db_path, reverse_forward_id=planned.plan_id)
        assert isinstance(rev_planned, schema_procedure.PlannedSchema), rev_planned
        reversed_res = schema_procedure.apply_schema(db_path, rev_planned.plan_id)
        assert isinstance(reversed_res, schema_procedure.AppliedSchema), reversed_res
        self.assertEqual(18, reversed_res.resulting_version)
        self.assertEqual(original_v18_bytes, db_path.read_bytes())

    def _copy_frozen_v19_board(self) -> tuple[Path, Path]:
        project_root, work_root = self._copy_frozen_v18_board()
        shutil.copytree(SQLITE_V19_BOARD, work_root, dirs_exist_ok=True)
        return project_root, work_root

    def test_frozen_v19_board_preserves_the_released_archive_through_upgrade_and_reversal(self) -> None:
        project_root, work_root = self._copy_frozen_v19_board()
        roots = ["--project-root", str(project_root), "--work-root", str(work_root)]
        db = work_root / "state.sqlite3"
        frozen = db.read_bytes()
        certificate = work_root / "artifacts/evidence/work-a-1-history-archive/1.json"
        original_archive = certificate.read_bytes()
        status, stdout, stderr = _run_cli([*roots, "migrate-schema", "--json"])
        self.assertEqual(0, status, stderr)
        plan = json.loads(stdout)
        self.assertEqual("sqlite-v19", plan["authority"])
        self.assertEqual(frozen, db.read_bytes())
        status, stdout, stderr = _run_cli([*roots, "migrate-schema", "--apply", plan["plan_id"], "--json"])
        self.assertEqual(0, status, stderr)
        self.assertEqual("sqlite-v20", json.loads(stdout)["authority"])
        v20_bytes = db.read_bytes()
        note_plan = self.apply_design_note_migration(db)
        v21_bytes = db.read_bytes()
        review_pause_plan = self.apply_review_pause_migration(db)
        artifact_plan = self.apply_artifact_migration(db)
        status, stdout, stderr = _run_cli([*roots, "validate", "--json"])
        self.assertEqual(0, status, (stdout, stderr))
        status, stdout, stderr = _run_cli([*roots, "export", "--json"])
        self.assertEqual(0, status, stderr)
        portable = json.loads(stdout)
        self.assertEqual("pinboard-project-export/v13", portable["schema"])
        self.assertEqual([], portable["design_notes"])
        self.assertTrue(
            any(
                row["availability"] == "purged"
                and row["content_sha256"] == hashlib.sha256(original_archive).hexdigest()
                for row in portable["artifact_references"]
            )
        )
        self.assertEqual(original_archive, certificate.read_bytes())
        self.reverse_artifact_migration(db, artifact_plan)
        self.reverse_review_pause_migration(db, review_pause_plan, v21_bytes)
        self.reverse_design_note_migration(db, note_plan, v20_bytes)
        status, stdout, stderr = _run_cli([*roots, "migrate-schema", "--reverse", plan["plan_id"], "--json"])
        self.assertEqual(0, status, stderr)
        reversal_id = json.loads(stdout)["plan_id"]
        status, stdout, stderr = _run_cli([*roots, "migrate-schema", "--apply", reversal_id, "--json"])
        self.assertEqual(0, status, stderr)
        self.assertEqual("sqlite-v19", json.loads(stdout)["authority"])
        self.assertEqual(frozen, db.read_bytes())

    def test_released_archive_rejects_design_as_either_wire_kind_or_attempt_source(self) -> None:
        _project_root, work_root = self._copy_frozen_v19_board()
        db = work_root / "state.sqlite3"
        plan = schema_procedure.preview_schema(db)
        assert isinstance(plan, schema_procedure.PlannedSchema), plan
        self.assertIsInstance(schema_procedure.apply_schema(db, plan.plan_id), schema_procedure.AppliedSchema)
        self.apply_design_note_migration(db)
        self.apply_review_pause_migration(db)
        with contextlib.closing(sqlite3.connect(db)) as connection:
            connection.row_factory = sqlite3.Row
            state = sqlite_state.read_compatibility_state(connection)
        archive_ref = next(ref for ref in state.artifact_references if ref.key.endswith("-history-archive"))
        canonical = (work_root / archive_ref.selector).read_bytes()
        released = history_archives.decode_archive(canonical)
        assert isinstance(released, history_archives.HistoryArchive), released
        self.assertEqual(canonical, history_archives.canonical_archive_bytes(released))
        raw = json.loads(canonical)
        raw["sources"][0]["kind"] = "design"
        changed = history_archives.decode_archive(msgspec.json.encode(raw, order="sorted"))
        self.assertIsInstance(changed, work_brief_models.ReviewEvidenceFailure)
        facts = history_archives.select_archive_facts(
            state.lifecycle.attempts[0],
            state.artifact_references,
            state.transition_receipts,
            state.lifecycle.definition_revisions,
        )
        first, *rest = facts.artifact_references
        invalid = replace(facts, artifact_references=(replace(first, kind=work_models.ArtifactKind.DESIGN), *rest))
        refused = history_archives.derive_archive(invalid, {}, ())
        self.assertIsInstance(refused, work_brief_models.ReviewEvidenceFailure)
        assert isinstance(refused, work_brief_models.ReviewEvidenceFailure), refused
        self.assertIn("cannot be a historical attempt source", refused.message)

    def apply_queue_migration(self, db_path: Path) -> str:
        preview = schema_procedure.preview_schema(db_path)
        assert isinstance(preview, schema_procedure.PlannedSchema), preview
        self.assertIsInstance(preview.plan, schema_procedure.QueueRevisionAdvancePlan)
        applied = schema_procedure.apply_schema(db_path, preview.plan_id)
        assert isinstance(applied, schema_procedure.AppliedSchema), applied
        self.assertEqual(20, applied.resulting_version)
        return preview.plan_id

    def reverse_queue_migration(self, db_path: Path, forward: str, original: bytes) -> None:
        reverse = schema_procedure.preview_schema(db_path, reverse_forward_id=forward)
        assert isinstance(reverse, schema_procedure.PlannedSchema), reverse
        self.assertIsInstance(reverse.plan, schema_procedure.QueueRevisionRestorePlan)
        applied = schema_procedure.apply_schema(db_path, reverse.plan_id)
        assert isinstance(applied, schema_procedure.AppliedSchema), applied
        self.assertEqual(19, applied.resulting_version)
        self.assertEqual(original, db_path.read_bytes())

    def apply_design_note_migration(self, db_path: Path) -> str:
        preview = schema_procedure.preview_schema(db_path)
        assert isinstance(preview, schema_procedure.PlannedSchema), preview
        self.assertIsInstance(preview.plan, schema_procedure.DesignNoteAdvancePlan)
        applied = schema_procedure.apply_schema(db_path, preview.plan_id)
        assert isinstance(applied, schema_procedure.AppliedSchema), applied
        self.assertEqual(21, applied.resulting_version)
        return preview.plan_id

    def reverse_design_note_migration(self, db_path: Path, forward: str, original: bytes) -> None:
        reverse = schema_procedure.preview_schema(db_path, reverse_forward_id=forward)
        assert isinstance(reverse, schema_procedure.PlannedSchema), reverse
        self.assertIsInstance(reverse.plan, schema_procedure.DesignNoteRestorePlan)
        applied = schema_procedure.apply_schema(db_path, reverse.plan_id)
        assert isinstance(applied, schema_procedure.AppliedSchema), applied
        self.assertEqual(20, applied.resulting_version)
        self.assertEqual(original, db_path.read_bytes())

    def apply_review_pause_migration(self, db_path: Path) -> str:
        preview = schema_procedure.preview_schema(db_path)
        assert isinstance(preview, schema_procedure.PlannedSchema), preview
        self.assertIsInstance(preview.plan, schema_procedure.ReviewPauseAdvancePlan)
        applied = schema_procedure.apply_schema(db_path, preview.plan_id)
        assert isinstance(applied, schema_procedure.AppliedSchema), applied
        self.assertEqual(22, applied.resulting_version)
        return preview.plan_id

    def apply_artifact_migration(self, db_path: Path) -> tuple[str, bytes]:
        predecessor = db_path.read_bytes()
        preview = schema_procedure.preview_schema(db_path)
        assert isinstance(preview, schema_procedure.PlannedSchema), preview
        self.assertIsInstance(preview.plan, schema_procedure.ArtifactBlobAdvancePlan)
        applied = schema_procedure.apply_schema(db_path, preview.plan_id)
        assert isinstance(applied, schema_procedure.AppliedSchema), applied
        self.assertEqual(23, applied.resulting_version)
        return preview.plan_id, predecessor

    def reverse_artifact_migration(self, db_path: Path, applied: tuple[str, bytes]) -> None:
        plan, predecessor = applied
        reverse = schema_procedure.preview_schema(db_path, reverse_forward_id=plan)
        assert isinstance(reverse, schema_procedure.PlannedSchema), reverse
        result = schema_procedure.apply_schema(db_path, reverse.plan_id)
        assert isinstance(result, schema_procedure.AppliedSchema), result
        self.assertEqual(22, result.resulting_version)
        self.assertEqual(predecessor, db_path.read_bytes())

    def reverse_review_pause_migration(self, db_path: Path, forward: str, original: bytes) -> None:
        reverse = schema_procedure.preview_schema(db_path, reverse_forward_id=forward)
        assert isinstance(reverse, schema_procedure.PlannedSchema), reverse
        self.assertIsInstance(reverse.plan, schema_procedure.ReviewPauseRestorePlan)
        applied = schema_procedure.apply_schema(db_path, reverse.plan_id)
        assert isinstance(applied, schema_procedure.AppliedSchema), applied
        self.assertEqual(21, applied.resulting_version)
        self.assertEqual(original, db_path.read_bytes())

    def test_independently_produced_v19_board_migrates_and_reverses_exactly(self) -> None:
        project_root, work_root = self._copy_frozen_v18_board()
        db_path = work_root / "state.sqlite3"
        prior = SQLITE_V19_DATABASE.read_bytes()
        db_path.write_bytes(prior)
        common = ["--project-root", str(project_root), "--work-root", str(work_root)]
        with self.assertRaises(StorageError):
            open_database(db_path, OpenMode.READ_ONLY)
        self.assertEqual(prior, db_path.read_bytes())

        _, preview_out, _ = _run_cli([*common, "migrate-schema", "--json"])
        self.assertEqual(prior, db_path.read_bytes())
        forward = json.loads(preview_out)["plan_id"]
        with contextlib.closing(sqlite3.connect(db_path)) as connection, connection:
            connection.execute("CREATE TABLE unrelated (value TEXT)")
        changed = db_path.read_bytes()
        refused = schema_procedure.apply_schema(db_path, forward)
        self.assertIsInstance(refused, schema_procedure.SchemaProcedureFailure)
        self.assertEqual(changed, db_path.read_bytes())
        db_path.write_bytes(prior)

        exact = schema_procedure.preview_schema(db_path)
        assert isinstance(exact, schema_procedure.PlannedSchema), exact
        self.assertIsInstance(exact.plan, schema_procedure.QueueRevisionAdvancePlan)
        assert isinstance(exact.plan, schema_procedure.QueueRevisionAdvancePlan)
        self.assertEqual(
            "b9e86768b8b01ef125f0b43c8d1bcdfaa88af82c5143416fd4dc4fc054ec4885", exact.plan.postimage_sha256
        )
        self.assertEqual(forward, self.apply_queue_migration(db_path))
        replay = schema_procedure.apply_schema(db_path, forward)
        assert isinstance(replay, schema_procedure.AppliedSchema), replay
        self.assertEqual((20, ()), (replay.resulting_version, replay.changed_surfaces))
        self.assertEqual(prior, (work_root / "migration" / f"{forward}.v19").read_bytes())
        v20_bytes = db_path.read_bytes()
        note_plan = self.apply_design_note_migration(db_path)
        v21_bytes = db_path.read_bytes()
        review_pause_plan = self.apply_review_pause_migration(db_path)
        artifact_plan = self.apply_artifact_migration(db_path)
        validate, validation, _ = _run_cli([*common, "validate", "--json"])
        self.assertEqual(0, validate, validation)
        code, export, stderr = _run_cli([*common, "export", "--json"])
        self.assertEqual(0, code, stderr)
        contents = json.loads(export)
        self.assertEqual("pinboard-project-export/v13", contents["schema"])
        self.assertEqual(contents["revision"], contents["queue_revision"])
        self.assertEqual([], contents["completion_packages"])
        self.reverse_artifact_migration(db_path, artifact_plan)
        self.reverse_review_pause_migration(db_path, review_pause_plan, v21_bytes)
        self.reverse_design_note_migration(db_path, note_plan, v20_bytes)
        self.reverse_queue_migration(db_path, forward, prior)

    def _assert_v13_export_matches_v10(self, roots: list[str]) -> None:
        valid, validation, _ = _run_cli([*roots, "validate", "--json"])
        self.assertEqual(0, valid, validation)
        code, export, stderr = _run_cli([*roots, "export", "--json"])
        self.assertEqual(0, code, stderr)
        released_bytes = RELEASED_EXPORT_V10.read_bytes()
        released = msgspec.json.decode(released_bytes, type=project_export.ProjectExportV10, strict=True)
        combined = msgspec.json.decode(export, type=project_export.ProjectExportV13, strict=True)
        self.assertEqual((released.revision, released.queue_revision), (combined.revision, combined.queue_revision))
        self.assertEqual((), combined.design_notes)
        previous = json.loads(released_bytes)
        actual = json.loads(export)
        purged = {
            reference["artifact_ref_id"]
            for reference in actual["artifact_references"]
            if reference.pop("availability") == "purged"
        }
        for kind in ("artifact_contents", "checkpoint_packages", "completion_packages"):
            previous[kind] = [
                row
                for row in previous[kind]
                if row.get("artifact_ref_id", row.get("package_artifact_ref_id")) not in purged
            ]
        self.assertEqual(
            previous,
            {
                **{name: value for name, value in actual.items() if name != "design_notes"},
                "schema": previous["schema"],
                "authority": previous["authority"],
                "project": {**actual["project"], "schema_version": previous["project"]["schema_version"]},
            },
        )

    def test_exact_main_v20_migrates_with_immutable_evidence_and_preserves_export(self) -> None:
        project_root, work_root = self._copy_frozen_v18_board()
        db = work_root / "state.sqlite3"
        source = SQLITE_V20_DATABASE.read_bytes()
        db.write_bytes(source)
        roots = ["--project-root", str(project_root), "--work-root", str(work_root)]
        preview = schema_procedure.preview_schema(db)
        assert isinstance(preview, schema_procedure.PlannedSchema), preview
        self.assertIsInstance(preview.plan, schema_procedure.DesignNoteAdvancePlan)
        self.assertEqual(source, db.read_bytes())

        with contextlib.closing(sqlite3.connect(db)) as connection, connection:
            connection.execute("UPDATE project_meta SET revision = revision + 1")
        later_source = db.read_bytes()
        stale = schema_procedure.apply_schema(db, preview.plan_id)
        self.assertIsInstance(stale, schema_procedure.SchemaProcedureFailure)
        self.assertEqual(later_source, db.read_bytes())
        db.write_bytes(source)

        self.assertEqual(preview.plan_id, self.apply_design_note_migration(db))
        v21_bytes = db.read_bytes()
        review_pause_plan = self.apply_review_pause_migration(db)
        with contextlib.closing(sqlite3.connect(db)) as connection:
            connection.row_factory = sqlite3.Row
            migrated = sqlite_state.read_compatibility_state(connection)
        returned = next(
            receipt
            for receipt in migrated.transition_receipts
            if receipt.action_kind == decision_models.ActionKind.RETURN_FOR_CORRECTION
        )
        decoded = checkpoint_packages.decode_correction_receipt(returned, str(returned.subject_id))
        assert isinstance(decoded, checkpoint_packages.DecodedCorrectionReceipt), decoded
        self.assertEqual("Need human decision before refresh.", decoded.outcome.evidence)
        self.assertIsNone(decoded.human_continue)
        replay = schema_procedure.apply_schema(db, review_pause_plan)
        assert isinstance(replay, schema_procedure.AppliedSchema), replay
        self.assertEqual((22, ()), (replay.resulting_version, replay.changed_surfaces))
        self.reverse_review_pause_migration(db, review_pause_plan, v21_bytes)
        replay = schema_procedure.apply_schema(db, preview.plan_id)
        assert isinstance(replay, schema_procedure.AppliedSchema), replay
        self.assertEqual((21, ()), (replay.resulting_version, replay.changed_surfaces))
        current = db.read_bytes()
        backup = work_root / "migration" / f"{preview.plan_id}.v20"
        self.assertEqual(source, backup.read_bytes())
        backup.write_bytes(source + b"changed")
        refused = schema_procedure.preview_schema(db, reverse_forward_id=preview.plan_id)
        self.assertIsInstance(refused, schema_procedure.SchemaProcedureFailure)
        self.assertEqual(current, db.read_bytes())
        backup.write_bytes(source)

        review_pause_replay = self.apply_review_pause_migration(db)
        artifact_plan = self.apply_artifact_migration(db)
        self._assert_v13_export_matches_v10(roots)
        self.reverse_artifact_migration(db, artifact_plan)
        self.reverse_review_pause_migration(db, review_pause_replay, v21_bytes)
        self.reverse_design_note_migration(db, preview.plan_id, source)

    def test_published_note_on_migrated_main_v20_preserves_queue_and_blocks_reversal(self) -> None:
        project_root, work_root = self._copy_frozen_v18_board()
        db = work_root / "state.sqlite3"
        db.write_bytes(SQLITE_V20_DATABASE.read_bytes())
        self.apply_design_note_migration(db)
        self.apply_review_pause_migration(db)
        artifact_plan, _ = self.apply_artifact_migration(db)
        roots = {"project_root": str(project_root), "work_root": str(work_root)}
        selection = {**roots, "item_id": "intake-work"}
        page = call_advertised_tool(tool_names.OVERVIEW_TOOL, {**roots, "max_items": 1, "continuation": None})
        definition = call_advertised_tool(
            tool_names.ITEM_DEFINITION_TOOL, {"request": {**selection, "operation": "current"}}
        )
        note: JsonObject = {
            "schema": "pinboard-design-note/v1",
            "authority": "advisory",
            "definition_pin": {
                "revision": definition["definition_revision"],
                "digest": definition["definition_digest"],
            },
            "observed_base_revision": "a" * 40,
            "code_anchors": [{"path": "tracked.txt", "observation": "The intended source owner."}],
            "baseline_gaps": ["The consumer lacks a source owner."],
            "target_architecture": "One producer owns the data.",
            "refactor_sequence": ["Move the data to its owner."],
            "dismissed_alternatives": [],
            "open_checks": ["Check the consumer."],
            "verification_strategy": "Exercise the consumer through its public entry point.",
        }
        published = call_advertised_tool(
            tool_names.DESIGN_NOTE_TOOL, {"request": {**selection, "operation": "publish", "note": note}}
        )
        self.assertEqual("published", published["status"], published)
        history = call_advertised_tool(tool_names.DESIGN_NOTE_TOOL, {"request": {**selection, "operation": "history"}})
        self.assertEqual([published["metadata"]], history["notes"])
        state = inspect_state(SQLiteWorkStore(db))
        self.assertEqual(1, len(state.design_notes))
        self.assertEqual("intake-work", state.design_notes[0].item_id)
        current = call_advertised_tool(tool_names.OVERVIEW_TOOL, {**roots, "max_items": 1, "continuation": None})
        self.assertEqual(page["queue_revision"], current["queue_revision"])
        self.assertEqual(page["items"], current["items"])
        self.assertNotEqual(page["revision"], current["revision"])
        continuation = page["continuation"]
        self.assertIsNotNone(continuation)
        resumed = call_advertised_tool(
            tool_names.OVERVIEW_TOOL, {**roots, "max_items": 1, "continuation": continuation}
        )
        self.assertEqual(current["queue_revision"], resumed["queue_revision"])
        after = db.read_bytes()
        refused = schema_procedure.preview_schema(db, reverse_forward_id=artifact_plan)
        self.assertIsInstance(refused, schema_procedure.SchemaProcedureFailure)
        self.assertEqual(after, db.read_bytes())

    def assert_v20_copy_upgrades_exports_and_reverses(self, database: Path, common: list[str]) -> None:
        v20_bytes = database.read_bytes()
        note_plan = self.apply_design_note_migration(database)
        v21_bytes = database.read_bytes()
        review_pause_plan = self.apply_review_pause_migration(database)
        artifact_plan = self.apply_artifact_migration(database)
        self.assertEqual(0, _run_cli([*common, "validate", "--json"])[0])
        self.assertEqual(0, _run_cli([*common, "export", "--json"])[0])
        self.reverse_artifact_migration(database, artifact_plan)
        self.reverse_review_pause_migration(database, review_pause_plan, v21_bytes)
        self.reverse_design_note_migration(database, note_plan, v20_bytes)

    def test_wal_v19_backup_and_reverse_preserve_exact_bytes(self) -> None:
        project, work = self._copy_frozen_v18_board()
        database = work / "state.sqlite3"
        database.write_bytes(SQLITE_V19_DATABASE.read_bytes())
        wal = work / "state.sqlite3-wal"
        shm = work / "state.sqlite3-shm"
        common = ["--project-root", str(project), "--work-root", str(work)]

        with contextlib.closing(sqlite3.connect(database, isolation_level=None)) as writer:
            self.assertEqual("wal", writer.execute("PRAGMA journal_mode = WAL").fetchone()[0])
            writer.execute("PRAGMA wal_autocheckpoint = 0")
            source = schema_procedure.preview_schema(database)
            assert isinstance(source, schema_procedure.PlannedSchema), source
            main_bytes = database.read_bytes()
            writer.execute("UPDATE project_meta SET revision = revision + 1")
            self.assertEqual(main_bytes, database.read_bytes())
            pending = {path: path.read_bytes() for path in (database, wal, shm)}
            for arguments in ((), ("--apply", source.plan_id)):
                code, output, error = _run_cli([*common, "migrate-schema", *arguments, "--json"])
                self.assertEqual(11, code, (output, error))
                failure = json.loads(output)
                self.assertIn(str(wal), failure["message"])
                self.assertEqual([], failure["changed_surfaces"])
                self.assertEqual(pending, {path: path.read_bytes() for path in pending})
                self.assertFalse((work / "migration").exists())

        predecessor = database.read_bytes()
        self.assertNotEqual(main_bytes, predecessor)
        code, output, error = _run_cli([*common, "migrate-schema", "--json"])
        self.assertEqual(0, code, (output, error))
        forward = json.loads(output)["plan_id"]
        self.assertEqual(predecessor, database.read_bytes())
        self.assertFalse(wal.exists())
        self.assertFalse(shm.exists())
        self.assertEqual(0, _run_cli([*common, "migrate-schema", "--apply", forward, "--json"])[0])
        self.assertEqual(predecessor, (work / "migration" / f"{forward}.v19").read_bytes())
        self.assert_v20_copy_upgrades_exports_and_reverses(database, common)
        code, output, error = _run_cli([*common, "migrate-schema", "--reverse", forward, "--json"])
        self.assertEqual(0, code, (output, error))
        reverse = json.loads(output)["plan_id"]
        with contextlib.closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as reader:
            self.assertEqual(20, reader.execute("SELECT schema_version FROM project_meta").fetchone()[0])
            self.assertEqual(0, wal.stat().st_size)
            self.assertTrue(shm.is_file())
        sidecars = {path: path.read_bytes() for path in (wal, shm) if path.exists()}
        code, output, error = _run_cli([*common, "migrate-schema", "--reverse", forward, "--json"])
        self.assertEqual(0, code, (output, error))
        self.assertEqual(sidecars, {path: path.read_bytes() for path in sidecars})
        self.assertEqual(0, _run_cli([*common, "migrate-schema", "--apply", reverse, "--json"])[0])
        self.assertEqual(predecessor, database.read_bytes())
        self.assertFalse(wal.exists())
        self.assertFalse(shm.exists())

    def test_wal_v20_reverse_preserves_later_commits(self) -> None:
        project, work = self._copy_frozen_v18_board()
        database = work / "state.sqlite3"
        database.write_bytes(SQLITE_V20_DATABASE.read_bytes())
        common = ["--project-root", str(project), "--work-root", str(work)]
        self.apply_design_note_migration(database)
        self.apply_review_pause_migration(database)
        artifact_plan, _ = self.apply_artifact_migration(database)
        code, output, error = _run_cli([*common, "migrate-schema", "--reverse", artifact_plan, "--json"])
        self.assertEqual(0, code, (output, error))
        reverse = json.loads(output)["plan_id"]
        wal = work / "state.sqlite3-wal"
        shm = work / "state.sqlite3-shm"
        with contextlib.closing(open_database(database, OpenMode.READ_WRITE)) as writer:
            writer.execute("PRAGMA wal_autocheckpoint = 0")
            writer.execute("UPDATE project_meta SET revision = revision + 1")
            revision = writer.execute("SELECT revision FROM project_meta").fetchone()[0]
            pending = {path: path.read_bytes() for path in (database, wal, shm)}
            code, output, error = _run_cli([*common, "migrate-schema", "--apply", reverse, "--json"])
            self.assertEqual(11, code, (output, error))
            self.assertEqual([], json.loads(output)["changed_surfaces"])
            self.assertEqual(pending, {path: path.read_bytes() for path in pending})
        self.assertEqual(11, _run_cli([*common, "migrate-schema", "--reverse", artifact_plan, "--json"])[0])
        self.assertEqual(11, _run_cli([*common, "migrate-schema", "--apply", reverse, "--json"])[0])
        with contextlib.closing(open_database(database, OpenMode.READ_ONLY)) as reader:
            self.assertEqual(revision, reader.execute("SELECT revision FROM project_meta").fetchone()[0])

    def assert_pending_wal_export_refusal(self, common: list[str], database: Path) -> None:
        status, output, error = _run_cli([*common, "export", "--json"])
        self.assertEqual(12, status, (output, error))
        refusal = json.loads(output)
        self.assertEqual("SQLITE_WAL_RECOVERY_REQUIRED", refusal["code"])
        self.assertEqual([], refusal["changed_surfaces"])
        observed = {entry["field"]: entry["value"] for entry in refusal["observed"]}
        self.assertEqual(str(database), observed["database_path"])
        self.assertIn("Recover a quiescent WAL before preview", observed["storage_recovery"])

    def test_interrupted_wal_migration_reports_unverified_schema_without_effects(self) -> None:
        project, work = self._copy_frozen_v18_board()
        database = work / "state.sqlite3"
        database.write_bytes(SQLITE_V19_DATABASE.read_bytes())
        common = ["--project-root", str(project), "--work-root", str(work)]
        upgrade = schema_queue_revision_v19._upgrade_v19_connection

        def interrupt_after_commit(connection: sqlite3.Connection, expected: str | None) -> bool:
            migrated = upgrade(connection, expected)
            if expected is not None and migrated:
                raise RuntimeError("Interrupted after migration commit")
            return migrated

        def files() -> dict[Path, bytes]:
            return {path: path.read_bytes() for path in work.rglob("*") if path.is_file()}

        # A second open connection keeps the WAL after the migration connection closes.
        with contextlib.closing(sqlite3.connect(database, isolation_level=None)) as keeper:
            self.assertEqual("wal", keeper.execute("PRAGMA journal_mode = WAL").fetchone()[0])
            self.assertEqual(19, keeper.execute("SELECT schema_version FROM project_meta").fetchone()[0])
            prior = database.read_bytes()
            status, output, error = _run_cli([*common, "migrate-schema", "--json"])
            self.assertEqual(0, status, (output, error))
            plan = json.loads(output)["plan_id"]
            with (
                patch.object(schema_queue_revision_v19, "_upgrade_v19_connection", side_effect=interrupt_after_commit),
                self.assertRaisesRegex(RuntimeError, "Interrupted after migration commit"),
            ):
                _run_cli([*common, "migrate-schema", "--apply", plan, "--json"])
            self.assertEqual(prior, database.read_bytes())
            self.assertEqual(prior, (work / "migration" / f"{plan}.v19").read_bytes())
            self.assertEqual(20, keeper.execute("SELECT schema_version FROM project_meta").fetchone()[0])
            pending = files()

            status, output, error = _run_cli([*common, "validate", "--json"])
            self.assertEqual(10, status, (output, error))
            diagnostic = json.loads(output)["diagnostics"][0]
            self.assertEqual("SQLITE_WAL_RECOVERY_REQUIRED", diagnostic["code"])
            self.assertEqual(str(database), diagnostic["path"])
            self.assertIn("Recover a quiescent WAL before preview", diagnostic["message"])
            self.assertNotIn("sqlite-v19", diagnostic["message"])
            self.assertEqual(pending, files())

            self.assert_pending_wal_export_refusal(common, database)
            self.assertEqual(pending, files())

            result = msgspec.convert(
                call_advertised_tool(
                    "pinboard_overview",
                    {"project_root": str(project), "work_root": str(work), "max_items": 25, "continuation": None},
                ),
                type=StorageRecoveryUnchanged,
            )
            self.assertEqual("SQLITE_WAL_RECOVERY_REQUIRED", result.code)
            self.assertEqual(str(database), result.database_path)
            self.assertEqual("unchanged", result.effect)
            self.assertIn("Recover a quiescent WAL before preview", result.repair)
            self.assertEqual(pending, files())

            status, output, error = _run_cli([*common, "migrate-schema", "--json"])
            self.assertEqual(11, status, (output, error))
            self.assertEqual([], json.loads(output)["changed_surfaces"])
            self.assertEqual(pending, files())
            self.assertEqual((0, 0, 0), keeper.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone())

        status, output, error = _run_cli([*common, "migrate-schema", "--apply", plan, "--json"])
        self.assertEqual(0, status, (output, error))
        self.assertEqual(("unchanged", "sqlite-v20"), (json.loads(output)["status"], json.loads(output)["authority"]))
        self.assert_v20_copy_upgrades_exports_and_reverses(database, common)
        self.reverse_queue_migration(database, plan, prior)

    def test_corrupt_historical_v2_correction_review_refuses_migration(self) -> None:
        _project_root, work_root = self._copy_frozen_v18_board()
        db_path = work_root / "state.sqlite3"
        conn = sqlite3.connect(db_path)
        try:
            rel_path = conn.execute(
                "SELECT relative_path FROM artifact_refs WHERE artifact_key LIKE '%historical-v2-wrapper%'"
            ).fetchone()[0]
        finally:
            conn.close()
        target = work_root / rel_path
        payload = json.loads(target.read_bytes())
        payload["contract_review"]["unknown_field"] = "bad"
        corrupt_bytes = msgspec.json.encode(payload, order="sorted") + b"\n"
        target.write_bytes(corrupt_bytes)
        # Update artifact_refs size/sha so digest check passes and schema validation itself rejects it!
        conn = sqlite3.connect(db_path)
        try:
            conn.execute(
                "UPDATE artifact_refs SET content_sha256 = ?, size_bytes = ? WHERE relative_path = ?",
                (hashlib.sha256(corrupt_bytes).hexdigest(), len(corrupt_bytes), rel_path),
            )
            conn.commit()
        finally:
            conn.close()
        result = schema_procedure.preview_schema(db_path)
        self.assertIsInstance(result, schema_procedure.SchemaProcedureFailure)

    def test_retagging_sealed_v3_package_as_v4_fails_chain_decision_validation(self) -> None:
        """Prove v4 enforces refresh-base-chain LandingDecisionBasis while sealed v3 preserves single-brief validation."""
        _project_root, work_root = self._copy_frozen_v18_board()
        db_path = work_root / "state.sqlite3"
        planned = schema_procedure.preview_schema(db_path)
        assert isinstance(planned, schema_procedure.PlannedSchema), planned
        applied = schema_procedure.apply_schema(db_path, planned.plan_id)
        assert isinstance(applied, schema_procedure.AppliedSchema), applied
        self.apply_queue_migration(db_path)
        self.apply_design_note_migration(db_path)
        self.apply_review_pause_migration(db_path)

        conn = sqlite3.connect(db_path)
        try:
            rel_path = conn.execute(
                "SELECT relative_path FROM artifact_refs WHERE artifact_key LIKE '%completion-package%'"
            ).fetchone()[0]
        finally:
            conn.close()
        pkg_path = work_root / rel_path
        payload = json.loads(pkg_path.read_bytes())
        self.assertEqual("pinboard-completion-review-package/v3", payload["schema"])
        self.assertEqual([], payload["landing"]["decisions"]["resolutions"])
        # Re-tag as v4 without including the pre-refresh pause decision resolution: v4 validator MUST reject it!
        payload["schema"] = "pinboard-completion-review-package/v4"
        retagged_bytes = msgspec.json.encode(payload, order="sorted") + b"\n"
        pkg_path.write_bytes(retagged_bytes)
        conn = sqlite3.connect(db_path)
        try:
            conn.execute(
                "UPDATE artifact_refs SET content_sha256 = ?, size_bytes = ? WHERE relative_path = ?",
                (hashlib.sha256(retagged_bytes).hexdigest(), len(retagged_bytes), rel_path),
            )
            conn.commit()
        finally:
            conn.close()

        with contextlib.closing(sqlite3.connect(db_path)) as connection:
            connection.row_factory = sqlite3.Row
            state = sqlite_state.read_compatibility_state(connection)
        contents = {
            reference.artifact_ref_id: read_legacy_reference(work_root, reference)
            for reference in state.artifact_references
        }
        archived = history_archives.verify_archives(state, contents, frozenset())
        assert not isinstance(archived, (work_brief_models.WorkBriefFailure, work_brief_models.ReviewEvidenceFailure))
        checkpoints = lifecycle_packages.validate_checkpoint_review_packages(
            state.lifecycle,
            state.artifact_references,
            state.transition_receipts,
            contents,
            archived,
            frozenset(),
        )
        assert not isinstance(checkpoints, work_brief_models.ReviewEvidenceFailure)
        refused = lifecycle_packages.validate_completion_review_packages(
            state.lifecycle,
            state.artifact_references,
            state.transition_receipts,
            contents,
            checkpoints,
            archived,
            frozenset(),
        )
        assert isinstance(refused, work_brief_models.ReviewEvidenceFailure)
        self.assertIn("landing decisions do not match", refused.message)
