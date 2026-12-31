"""Read independent released fixtures through their supported consumers."""

from pathlib import Path
from unittest import TestCase

import msgspec

from pinboard.application import (
    candidate_snapshots,
    close_compatibility,
    definition_compatibility,
    released_receipt_compatibility,
    work_brief_models,
    work_briefs,
)
from pinboard.domain import work_models

ARTIFACTS_DIR = Path(__file__).parent / "fixtures" / "predecessor_corpus" / "artifacts"


class PredecessorCorpusArtifactsTest(TestCase):
    def test_small_brief_and_ready_review_require_canonical_bytes(self) -> None:
        small = (ARTIFACTS_DIR / "small-work-brief-v1.json").read_bytes()
        brief = work_briefs.decode_canonical_accepted_brief(small)
        self.assertIsInstance(brief, work_brief_models.SmallWorkBrief)
        self.assertIsInstance(
            work_briefs.decode_canonical_accepted_brief(small.rstrip()), work_brief_models.WorkBriefFailure
        )
        review_v3 = work_briefs.decode_canonical_work_brief_review(
            (ARTIFACTS_DIR / "work-brief-review-v3.json").read_bytes()
        )
        self.assertIsInstance(review_v3, work_brief_models.WorkBriefReview)

    def test_available_correction_review_forms_supply_current_contract_reviews(self) -> None:
        for name in ("correction-source-review-v1-wrapping-v3.json", "current-correction-source-review-v1.json"):
            with self.subTest(fixture=name):
                review = work_briefs.decode_bound_work_brief_review(
                    (ARTIFACTS_DIR / name).read_bytes(), work_models.BriefReviewBindingKind.MIGRATED_CORRECTION
                )
                self.assertIsInstance(review, work_brief_models.WorkBriefReview)
        reused = msgspec.json.decode(
            (ARTIFACTS_DIR / "correction-source-review-v2.json").read_bytes(),
            type=work_brief_models.ReusedCoverageCorrectionReview,
            strict=True,
        )
        self.assertEqual("pinboard-correction-source-review/v2", reused.schema)

    def test_current_snapshot_forms_and_retired_working_tree_alternative(self) -> None:
        for filename, model in (
            ("candidate-snapshot-v1-commit.json", candidate_snapshots.CommitCandidateSnapshot),
            ("candidate-snapshot-v2-working-tree.json", candidate_snapshots.WorkingTreeCandidateSnapshot),
            ("candidate-snapshot-v3-commit.json", candidate_snapshots.DeclaredCommitCandidateSnapshot),
        ):
            with self.subTest(fixture=filename):
                snapshot = candidate_snapshots.decode_candidate_snapshot((ARTIFACTS_DIR / filename).read_bytes())
                self.assertIsInstance(snapshot, model)

        raw = msgspec.json.decode((ARTIFACTS_DIR / "candidate-snapshot-v2-working-tree.json").read_bytes())
        raw["schema"] = "pinboard-candidate-snapshot/v1"
        with self.assertRaises(msgspec.DecodeError):
            candidate_snapshots.decode_candidate_snapshot(msgspec.json.encode(raw, order="sorted"))

    def test_current_completion_packages(self) -> None:
        pkg_v2 = work_briefs.decode_completion_history_package(
            (ARTIFACTS_DIR / "completion-review-package-v2.json").read_bytes()
        )
        self.assertIsInstance(pkg_v2, work_brief_models.CompletionReviewPackage)
        pkg_v4 = work_briefs.decode_completion_history_package(
            (ARTIFACTS_DIR / "completion-review-package-v4.json").read_bytes()
        )
        self.assertIsInstance(pkg_v4, work_brief_models.VerifiedCompletionReviewPackage)

    def test_historical_sqlite_receipt_inputs_and_definition_decode(self) -> None:
        cov_v1 = msgspec.json.decode(
            (ARTIFACTS_DIR / "covered-completion-receipt-v1.json").read_bytes(),
            type=released_receipt_compatibility.HistoricalCoveredCompletionInput,
            strict=True,
        )
        self.assertEqual("pinboard-covered-completion/v1", cov_v1.schema)
        rev_v2 = msgspec.json.decode(
            (ARTIFACTS_DIR / "reviewed-completion-receipt-v2.json").read_bytes(),
            type=released_receipt_compatibility.HistoricalReviewedCompletionInputV2,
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
