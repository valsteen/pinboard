"""Strict original brief, review and completion facts for historical consumers only."""

from typing import Annotated, Literal

import msgspec

from pinboard.application import action_models, landing_decisions, work_brief_models
from pinboard.domain import history, work_models


class HistoricalCoveredCompletionPackageInputPayload(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Frozen compatibility copy of covered-completion package input decoupled from live action models."""

    history_id: work_brief_models.PositiveInt
    package_sha256: work_brief_models.Sha256
    disposition: Literal["reused", "revalidated"]
    evidence: work_brief_models.NonEmptyLine


class HistoricalCoveredCompletionInput(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Exact original receipt facts, retained while completion history requires them."""

    schema: Literal["pinboard-covered-completion/v1"]
    candidate: work_brief_models.NonEmptyLine
    evidence: work_brief_models.NonEmptyLine
    reviewer_task_id: work_brief_models.NonEmptyLine
    result_sha256: work_brief_models.Sha256
    review_sha256: work_brief_models.Sha256
    packages: Annotated[tuple[HistoricalCoveredCompletionPackageInputPayload, ...], msgspec.Meta(min_length=1)]

    def __post_init__(self) -> None:
        history_ids = tuple(row.history_id for row in self.packages)
        if history_ids != tuple(sorted(set(history_ids))):
            raise ValueError("packages must be unique and strictly ascending by history_id")


class HistoricalReviewedCompletionInputV2(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Original attributed review facts, never a current completion request.

    Retain while supported history validation or export requires receipts without a human decision.
    """

    schema: Literal["pinboard-reviewed-completion/v2"]
    candidate: work_brief_models.NonEmptyLine
    evidence: work_brief_models.NonEmptyLine
    reviewer_task_id: work_brief_models.NonEmptyLine
    result_sha256: work_brief_models.Sha256
    review_sha256: work_brief_models.Sha256
    packages: tuple[HistoricalCoveredCompletionPackageInputPayload, ...]

    def __post_init__(self) -> None:
        history_ids = tuple(row.history_id for row in self.packages)
        if history_ids != tuple(sorted(set(history_ids))):
            raise ValueError("packages must be unique and strictly ascending by history_id")


class HistoricalCompletionReviewPackageV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Original package facts for archive, validation and export; never execution.

    Remove only when no supported retained completion consumer requires them.
    """

    schema: Literal["pinboard-completion-review-package/v1"]
    attempt_id: work_brief_models.KebabId
    item_id: work_brief_models.KebabId
    candidate: work_brief_models.NonEmptyLine
    outcome_evidence: work_brief_models.NonEmptyLine
    reviewer_task_id: work_brief_models.NonEmptyLine
    accepted_scope: work_brief_models.AcceptedScope
    accepted_brief: work_brief_models.AcceptedBriefCompletionIdentity
    terminal_result: work_brief_models.TerminalResultCompletionIdentity
    final_review: work_brief_models.FinalReviewCompletionIdentity
    checkpoint_coverage: Annotated[
        tuple[work_brief_models.CompletionCheckpointCoverage, ...], msgspec.Meta(min_length=1)
    ]

    def __post_init__(self) -> None:
        history_ids = tuple(row.history_id for row in self.checkpoint_coverage)
        if history_ids != tuple(sorted(set(history_ids))):
            raise ValueError("checkpoint_coverage must be unique and strictly ascending by history_id")


type HistoricalCompletionReviewPackage = work_brief_models.CompletionReviewPackage | HistoricalCompletionReviewPackageV1


def canonical_historical_completion_review_package_bytes(package: HistoricalCompletionReviewPackageV1) -> bytes:
    return msgspec.json.encode(package, order="sorted") + b"\n"


class HistoricalLocalCheckpoint(
    msgspec.Struct,
    frozen=True,
    forbid_unknown_fields=True,
    tag="local",
    tag_field="boundary",
):
    checkpoint_id: work_brief_models.KebabId
    title: work_brief_models.NonEmptyLine
    architecture_impact: work_brief_models.ArchitectureImpact
    outcome_description: work_brief_models.NonEmptyText
    acceptance_criteria: Annotated[tuple[work_brief_models.AcceptanceCriterion, ...], msgspec.Meta(min_length=1)]
    verification: Annotated[tuple[work_brief_models.VerificationRecord, ...], msgspec.Meta(min_length=1)]
    deferrals: tuple[work_brief_models.Deferral, ...]


class HistoricalCrossBoundaryCheckpoint(
    msgspec.Struct,
    frozen=True,
    forbid_unknown_fields=True,
    tag="cross-boundary",
    tag_field="boundary",
):
    checkpoint_id: work_brief_models.KebabId
    title: work_brief_models.NonEmptyLine
    architecture_impact: work_brief_models.ArchitectureImpact
    outcome: Literal["independently-buildable"]
    outcome_description: work_brief_models.NonEmptyText
    contracts: Annotated[tuple[work_brief_models.ContractRecord, ...], msgspec.Meta(min_length=1)]
    acceptance_criteria: Annotated[tuple[work_brief_models.AcceptanceCriterion, ...], msgspec.Meta(min_length=1)]
    reviewed_authorities: Annotated[tuple[work_brief_models.ReviewedAuthority, ...], msgspec.Meta(min_length=1)]
    coverage: Annotated[tuple[work_brief_models.CoverageRecord, ...], msgspec.Meta(min_length=1)]
    lifecycle_partition: work_brief_models.LifecyclePartition
    verification: Annotated[tuple[work_brief_models.VerificationRecord, ...], msgspec.Meta(min_length=1)]
    deferrals: tuple[work_brief_models.Deferral, ...]


type HistoricalWorkBriefCheckpoint = HistoricalLocalCheckpoint | HistoricalCrossBoundaryCheckpoint


class _HistoricalWorkBriefBase(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    artifact_revision: work_brief_models.PositiveInt
    attempt_id: work_brief_models.KebabId
    item_id: work_brief_models.KebabId
    branch: work_brief_models.NonEmptyLine
    base_revision: work_brief_models.NonEmptyLine
    owner_task_id: work_brief_models.NonEmptyLine
    accepted_scope: work_brief_models.AcceptedScope
    title: work_brief_models.NonEmptyLine
    outcome: work_brief_models.NonEmptyText
    supported_production_roots: work_brief_models.NonEmptyTexts
    product_decision_and_provenance: work_brief_models.NonEmptyText
    testing_strategy: work_brief_models.NonEmptyText
    scope: work_brief_models.NonEmptyTexts
    bootstrap: tuple[work_brief_models.NonEmptyText, ...]
    compatibility: tuple[work_brief_models.NonEmptyText, ...]
    non_goals: tuple[work_brief_models.NonEmptyText, ...]
    checkpoint: HistoricalWorkBriefCheckpoint
    remaining_work: work_brief_models.NonEmptyText


class HistoricalWorkBriefV3(_HistoricalWorkBriefBase, frozen=True):
    """Exact original facts, never current execution, status or recovery authority.

    Retain while supported archive, package or readable-history consumers require them.
    """

    schema: Literal["pinboard-work-brief/v3"]
    checkout_selection: work_models.CheckoutSelection
    obligation_correspondence: Annotated[
        tuple[work_brief_models.ObligationCorrespondence, ...], msgspec.Meta(min_length=1)
    ]

    def __post_init__(self) -> None:
        work_brief_models.validate_work_brief_relations(
            self,
            self.checkpoint if isinstance(self.checkpoint, HistoricalCrossBoundaryCheckpoint) else None,
            self.obligation_correspondence,
            None,
        )


class HistoricalWorkBriefV2(_HistoricalWorkBriefBase, frozen=True):
    """Original full-field facts for archive and package closure, never execution.

    Retain while original brief bytes have supported historical consumers.
    """

    schema: Literal["pinboard-work-brief/v2"]


class HistoricalWorkBriefReviewV2(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Original nine-field facts, never current readiness or recovery authority.

    Retain while supported historical package closure requires original reviews.
    """

    schema: Literal["pinboard-work-brief-review/v2"]
    attempt_id: work_brief_models.KebabId
    checkpoint_id: work_brief_models.KebabId
    checkpoint_sha256: work_brief_models.Sha256
    reviewed_authority_set_sha256: work_brief_models.Sha256
    reviewer_task_id: work_brief_models.NonEmptyLine
    status: Literal["complete"]
    verdict: Literal["ready"]
    coverage: Annotated[tuple[work_brief_models.ReviewCoverageResult, ...], msgspec.Meta(min_length=1)]

    def __post_init__(self) -> None:
        work_brief_models.validate_review_coverage(self.coverage)


def decode_canonical_historical_work_brief_review(
    data: bytes,
) -> work_brief_models.WorkBriefResult[HistoricalWorkBriefReviewV2]:
    """Read only exact original ready-review facts for historical package closure."""
    try:
        review = msgspec.json.decode(data, type=HistoricalWorkBriefReviewV2)
    except (msgspec.DecodeError, ValueError) as error:
        return work_brief_models.WorkBriefFailure(
            work_brief_models.WorkBriefErrorCode.REVIEW_INVALID,
            f"Cannot decode historical work brief review facts: {error}",
        )
    if data != msgspec.json.encode(review, order="sorted") + b"\n":
        return work_brief_models.WorkBriefFailure(
            work_brief_models.WorkBriefErrorCode.REVIEW_NOT_CANONICAL,
            "Historical work brief review bytes are not the canonical msgspec encoding.",
        )
    return review


class HistoricalPortableArtifactIdentity(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Frozen compatibility copy of portable artifact identity decoupled from live models."""

    role: Literal["accepted-brief", "candidate", "result", "implementation-review", "brief-review"]
    kind: Literal["brief", "result", "evidence"]
    key: work_brief_models.NonEmptyLine
    revision: work_brief_models.PositiveInt
    selector: work_brief_models.NonEmptyLine
    content_sha256: work_brief_models.Sha256
    size_bytes: work_brief_models.NonNegativeInt


class HistoricalReasonInputPayload(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Frozen compatibility copy of return-for-correction input decoupled from live action models."""

    reason: history.RecordText


class HistoricalCorrectionSourceReviewV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Original correction-source review wrapping pinboard-work-brief-review/v2; migration and read-only checks only."""

    schema: Literal["pinboard-correction-source-review/v1"]
    contract_review: HistoricalWorkBriefReviewV2
    starting_candidate: HistoricalPortableArtifactIdentity
    correction_input: HistoricalReasonInputPayload
    assessment: work_brief_models.NonEmptyText

    def __post_init__(self) -> None:
        if (self.starting_candidate.role, self.starting_candidate.kind) != ("candidate", "evidence"):
            raise ValueError("Correction review requires one accepted candidate Evidence identity.")


def decode_canonical_historical_correction_source_review(
    data: bytes,
) -> work_brief_models.WorkBriefResult[HistoricalCorrectionSourceReviewV1]:
    """Decode an exact historical v1 correction-source review wrapping a v2 brief review."""
    try:
        review = msgspec.json.decode(data, type=HistoricalCorrectionSourceReviewV1, strict=True)
    except (msgspec.DecodeError, ValueError) as error:
        return work_brief_models.WorkBriefFailure(
            work_brief_models.WorkBriefErrorCode.REVIEW_INVALID,
            f"Cannot decode historical correction source review facts: {error}",
        )
    if data != msgspec.json.encode(review, order="sorted") + b"\n":
        return work_brief_models.WorkBriefFailure(
            work_brief_models.WorkBriefErrorCode.REVIEW_NOT_CANONICAL,
            "Historical correction source review bytes are not the canonical msgspec encoding.",
        )
    return review


class HistoricalAcceptedCompletionEvidence(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Frozen compatibility copy of accepted completion evidence decoupled from live models."""

    artifact_ref_id: work_brief_models.PositiveInt
    sha256: work_brief_models.Sha256


class HistoricalCompletionLandingEvidenceV3(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Frozen compatibility copy of pre-v19 completion landing evidence decoupled from live models."""

    target: action_models.IntegrationTarget
    target_revision: action_models.FullGitCommit
    target_depths: action_models.LandingTargetDepthsPayload
    pre_landing_revision: action_models.FullGitCommit
    landed_revision: action_models.FullGitCommit
    diff_sha256: work_brief_models.Sha256
    decisions: landing_decisions.LandingDecisionBasis
    difference_review: HistoricalAcceptedCompletionEvidence | None

    def __post_init__(self) -> None:
        work_brief_models.validate_landing_range(
            self.target_revision, self.target_depths, self.pre_landing_revision, self.landed_revision
        )


class HistoricalVerifiedCompletionReviewPackageV3(
    msgspec.Struct,
    tag="pinboard-completion-review-package/v3",
    tag_field="schema",
    frozen=True,
    forbid_unknown_fields=True,
):
    """Sealed pre-v19 completion package whose landing.decisions used single-brief derivation; never live execution."""

    attempt_id: work_brief_models.KebabId
    item_id: work_brief_models.KebabId
    candidate: work_brief_models.NonEmptyLine
    outcome_evidence: work_brief_models.NonEmptyLine
    reviewer_task_id: work_brief_models.NonEmptyLine
    accepted_scope: work_brief_models.AcceptedScope
    accepted_brief: work_brief_models.AcceptedBriefCompletionIdentity
    checkpoint_coverage: tuple[work_brief_models.CompletionCheckpointCoverage, ...]
    snapshot: HistoricalAcceptedCompletionEvidence
    ready_review: HistoricalAcceptedCompletionEvidence
    continued_acceptance_history_id: work_brief_models.PositiveInt | None
    accounting: action_models.CompletionAccountingPayload | None
    landing: HistoricalCompletionLandingEvidenceV3 | None

    def __post_init__(self) -> None:
        history_ids = tuple(row.history_id for row in self.checkpoint_coverage)
        if history_ids != tuple(sorted(set(history_ids))):
            raise ValueError("checkpoint_coverage must be unique and strictly ascending by history_id")
