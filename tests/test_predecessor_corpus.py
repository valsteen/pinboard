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

import msgspec

from pinboard.adapters.sqlite import database
from pinboard.adapters.sqlite.database import open_database
from pinboard.adapters.sqlite.errors import StorageError
from pinboard.adapters.sqlite.migration import schema_procedure
from pinboard.adapters.sqlite.models import OpenMode
from pinboard.adapters.sqlite.store import SQLiteWorkStore
from pinboard.application import (
    candidate_snapshots,
    close_compatibility,
    definition_compatibility,
    history_archives,
    work_brief_compatibility_models,
    work_brief_models,
    work_briefs,
)
from pinboard.cli.entrypoint import main as cli_main
from pinboard.domain import work_models

CORPUS_ROOT = Path(__file__).resolve().parent / "fixtures" / "predecessor_corpus"
ARTIFACTS_DIR = CORPUS_ROOT / "artifacts"
SQLITE_V18_BOARD = CORPUS_ROOT / "sqlite_v18_board"
SQLITE_V19_BOARD = CORPUS_ROOT / "sqlite_v19_board"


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
        brief_v5 = work_briefs.decode_canonical_work_brief((ARTIFACTS_DIR / "work-brief-v5.json").read_bytes())
        self.assertIsInstance(brief_v5, work_brief_models.WorkBrief)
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
        temp_root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="pinboard-corpus-v18-")))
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
        plan_v20 = schema_procedure.preview_schema(db_path)
        assert isinstance(plan_v20, schema_procedure.PlannedSchema), plan_v20
        self.assertEqual("pinboard-schema-plan/v14", plan_v20.plan.schema)
        applied_v20 = schema_procedure.apply_schema(db_path, plan_v20.plan_id)
        assert isinstance(applied_v20, schema_procedure.AppliedSchema), applied_v20
        self.assertEqual(20, applied_v20.resulting_version)

        # Validate passes with zero errors (preserving sealed pre-v19 v3 completion package under single-brief rule!).
        rc_val, out_val, _ = _run_cli(
            ["--project-root", str(project_root), "--work-root", str(work_root), "validate", "--json"]
        )
        self.assertEqual(0, rc_val, out_val)
        val_json = json.loads(out_val)
        errors = [d for d in val_json["diagnostics"] if d["severity"] == "error"]
        self.assertEqual([], errors)

        # Project export v10 succeeds with explicit brief derivations, carried bindings, and sealed v3 completion package.
        rc_exp, out_exp, err_exp = _run_cli(
            ["--project-root", str(project_root), "--work-root", str(work_root), "export", "--json"]
        )
        self.assertEqual(0, rc_exp, err_exp)
        exported = json.loads(out_exp)
        self.assertEqual("pinboard-project-export/v10", exported["schema"])
        self.assertEqual("sqlite-v20", exported["authority"])
        self.assertEqual(1, len(exported["brief_derivations"]))
        binding_kinds = {row["binding_kind"] for row in exported["brief_review_bindings"]}
        self.assertEqual({"direct", "carried"}, binding_kinds)
        self.assertEqual(1, len(exported["completion_packages"]))
        self.assertEqual("pinboard-completion-review-package/v3", exported["completion_packages"][0]["schema"])

        reversal_v20 = schema_procedure.preview_schema(db_path, reverse_forward_id=plan_v20.plan_id)
        assert isinstance(reversal_v20, schema_procedure.PlannedSchema), reversal_v20
        restored_v19 = schema_procedure.apply_schema(db_path, reversal_v20.plan_id)
        assert isinstance(restored_v19, schema_procedure.AppliedSchema), restored_v19
        self.assertEqual(19, restored_v19.resulting_version)
        self.assertEqual(v19_bytes, db_path.read_bytes())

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
        status, stdout, stderr = _run_cli([*roots, "validate", "--json"])
        self.assertEqual(0, status, (stdout, stderr))
        status, stdout, stderr = _run_cli([*roots, "export", "--json"])
        self.assertEqual(0, status, stderr)
        portable = json.loads(stdout)
        self.assertEqual("pinboard-project-export/v10", portable["schema"])
        self.assertEqual([], portable["design_notes"])
        self.assertTrue(any(row["content"].encode() == original_archive for row in portable["artifact_contents"]))
        self.assertEqual(original_archive, certificate.read_bytes())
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
        state = SQLiteWorkStore(db).validated_snapshot()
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
        project_root, work_root = self._copy_frozen_v18_board()
        db_path = work_root / "state.sqlite3"
        planned = schema_procedure.preview_schema(db_path)
        assert isinstance(planned, schema_procedure.PlannedSchema), planned
        applied = schema_procedure.apply_schema(db_path, planned.plan_id)
        assert isinstance(applied, schema_procedure.AppliedSchema), applied
        plan_v20 = schema_procedure.preview_schema(db_path)
        assert isinstance(plan_v20, schema_procedure.PlannedSchema), plan_v20
        self.assertIsInstance(schema_procedure.apply_schema(db_path, plan_v20.plan_id), schema_procedure.AppliedSchema)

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

        rc_val, out_val, _ = _run_cli(
            ["--project-root", str(project_root), "--work-root", str(work_root), "validate", "--json"]
        )
        self.assertNotEqual(0, rc_val)
        val_json = json.loads(out_val)
        error_messages = [d["message"] for d in val_json["diagnostics"] if d["severity"] == "error"]
        self.assertTrue(
            any("landing decisions do not match" in msg for msg in error_messages),
            error_messages,
        )
