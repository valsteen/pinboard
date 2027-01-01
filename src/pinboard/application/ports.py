from collections.abc import Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Literal, Protocol

from pinboard.application import (
    artifact_identity,
    cancellation_models,
    consolidation_models,
    hotspot_map,
    landing_decisions,
    obligation_coverage,
    query_models,
    roadmap,
    stored_state,
    work_brief_models,
)
from pinboard.application.artifacts import (
    ArtifactPayloadFailure,
    ArtifactRef,
    BriefArtifactRef,
    EvidenceArtifactRef,
    ResultArtifactRef,
    VerifiedArtifactContents,
)
from pinboard.application.errors import WorkStoreError as WorkStoreError
from pinboard.application.mutation_models import (
    CheckpointMutationAllocation,
    CommittedEffect,
    MutationAllocation,
    OrderMutation,
    ProposalCreationMutation,
    StoredStateMutation,
)
from pinboard.application.project_export import ProjectExportState
from pinboard.domain import consolidation, decision_models, initiatives, work_models
from pinboard.domain.errors import DecisionFailureCode, DecisionResult
from pinboard.domain.identifiers import ArtifactRefId, AttemptId, HistoryId, LeaseId, WorkItemId
from pinboard.domain.ledger import LedgerSnapshot

if TYPE_CHECKING:
    from pinboard.application.artifact_publication import ArtifactReader

# A compare-and-set write whose recorded state changed after the transaction read it.
type StaleWriteCode = Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE]
# Lifecycle persistence also refuses a stored definition that no longer validates or matches its revision.
type CommitFailureCode = (
    StaleWriteCode | Literal[DecisionFailureCode.ITEM_DEFINITION_INVALID, DecisionFailureCode.ITEM_DEFINITION_STALE]
)


@dataclass(frozen=True, slots=True)
class DiffShapeContextFacts:
    candidate_snapshot: (
        query_models.CandidateSnapshotContextFacts | query_models.HistoricalCandidateSnapshotFacts | None
    )
    prior_submission_snapshots: tuple[query_models.HistoricalCandidateSnapshotFacts, ...] | None
    returned_candidate_snapshot: query_models.HistoricalCandidateSnapshotFacts | None
    correction_return_count: int


@dataclass(frozen=True, slots=True)
class ReturnedRoundFacts:
    receipt: stored_state.StoredTransitionReceipt
    snapshot: query_models.HistoricalCandidateSnapshotFacts | None


@dataclass(frozen=True, slots=True)
class ProposedCorrectionReturnFacts:
    diff_shape: DiffShapeContextFacts
    returned_rounds: tuple[ReturnedRoundFacts, ...]


@dataclass(frozen=True, slots=True)
class ArtifactReferenceAcceptance:
    reference: stored_state.ArtifactReference
    ledger_changed: bool
    aggregate_scope: hotspot_map.AggregateViewScope


class WorkTransaction(Protocol):
    def read_brief_definitions(
        self, item_ids: tuple[WorkItemId, ...]
    ) -> Mapping[WorkItemId, stored_state.ItemDefinitionRevision]: ...

    def read_membership_intent_facts(
        self, related: initiatives.RelatedDisposition
    ) -> initiatives.MembershipIntentFacts: ...

    def read_consolidation_facts(self, plan: consolidation.Plan, now: datetime) -> consolidation_models.Facts: ...

    def read_obligation_origins(
        self, origins: tuple[work_models.ObligationOrigin, ...]
    ) -> frozenset[work_models.ObligationOrigin]: ...

    def read_cancellation_preview(self, item_id: WorkItemId) -> cancellation_models.CancellationPreview | None: ...

    def read_mutation_allocation(self) -> MutationAllocation: ...

    def read_checkpoint_mutation_allocation(
        self, artifacts: tuple[ArtifactRef | ResultArtifactRef | EvidenceArtifactRef, ...]
    ) -> CheckpointMutationAllocation: ...

    def read_live_item_count(self) -> int: ...

    def read_live_order(self) -> tuple[WorkItemId, ...]: ...

    def read_created_proposal_item(self, work_item_id: WorkItemId) -> query_models.CreatedProposalItem | None: ...

    def read_attempt_authority_status(self, attempt_id: AttemptId) -> query_models.AttemptAuthorityStatus | None: ...

    def read_preparation_authority_status(
        self, work_item_id: WorkItemId
    ) -> query_models.PreparationAuthorityStatus | None: ...

    def read_attempt_generation(self, attempt_id: AttemptId) -> int: ...

    def read_decision_facts(self, scope: query_models.DecisionScope, now: datetime) -> query_models.DecisionFacts: ...

    def read_preparation_generation(self, work_item_id: WorkItemId) -> int: ...

    def commit(self, mutation: StoredStateMutation) -> DecisionResult[CommittedEffect, CommitFailureCode]: ...

    def commit_proposal(self, mutation: ProposalCreationMutation) -> DecisionResult[CommittedEffect, StaleWriteCode]:
        """Commit one proposal creation, whose only expected refusal is a stale compare-and-set write."""
        ...

    def commit_order(self, mutation: OrderMutation) -> DecisionResult[CommittedEffect, StaleWriteCode]:
        """Commit one live-order permutation, whose only expected refusal is a stale compare-and-set write."""
        ...


class BoardRecordReader(Protocol):
    """Read the live portfolio and the selected records its board cards show, in one SQLite read transaction.

    Beyond live items, their direct dependency reasons, and live preparation authority statuses, the read selects, for
    open attempts only, the current brief references, the receipts at their subject revisions, their checkpoint
    acceptances and, for review-state attempts, their candidate snapshot references, plus every accepted definition
    revision of each live item. It reads no artifact bytes or files and no other retained history.
    """

    def read_board_records(self, now: datetime) -> query_models.LiveBoardRecords: ...


class CandidateReviewReferenceReader(Protocol):
    """Read accepted candidate-review references by exact key; absent keys are omitted from the result."""

    def read_candidate_review_references(
        self, keys: tuple[str, ...]
    ) -> Mapping[str, stored_state.ArtifactReference]: ...


class BoardEvidenceReader(CandidateReviewReferenceReader, Protocol):
    """Read board-selected references and payloads on the board's open read snapshot."""

    def read_artifacts(self, references: tuple[stored_state.ArtifactReference, ...]) -> ArtifactReader: ...


class BoardStore(BoardRecordReader, Protocol):
    """Read the aggregate board facts and their selected evidence from one SQLite snapshot."""

    def board_projection(
        self, scope: hotspot_map.AggregateViewScope, now: datetime
    ) -> AbstractContextManager[
        tuple[query_models.LiveBoardRecords | query_models.AggregateViewRecords, BoardEvidenceReader]
    ]: ...


class BoardReader(Protocol):
    """Read the composed board and map from one consistent snapshot; called under the board lock."""

    def read_aggregate_snapshot(
        self, scope: hotspot_map.AggregateViewScope, now: datetime
    ) -> query_models.AggregateViewSnapshot: ...


class GeneratedViewReader(BoardStore, Protocol):
    def read_available_sibling_digests(self, digests: frozenset[str]) -> frozenset[str]: ...

    def read_generated_view_snapshot(
        self,
        work_item_ids: tuple[WorkItemId, ...],
        attempt_ids: tuple[AttemptId, ...],
        history_ids: tuple[HistoryId, ...],
        now: datetime,
    ) -> query_models.GeneratedViewSnapshot: ...


class CurrentItemDefinitionReader(Protocol):
    def read_item_definition(self, work_item_id: WorkItemId) -> query_models.ItemDefinitionFacts: ...


class EvidenceSelectionFacts(CurrentItemDefinitionReader, Protocol):
    """Keyed metadata for artifact consumers, whether composed or already on a snapshot."""

    def read_decision_facts(self, scope: query_models.DecisionScope, now: datetime) -> query_models.DecisionFacts: ...

    def read_attempt_inspection_context(
        self, attempt_id: AttemptId
    ) -> query_models.AttemptContextFacts | query_models.DamagedTransitionReceipt | None: ...

    def read_artifact_reference(
        self, kind: work_models.ArtifactKind, key: str, revision: int
    ) -> stored_state.ArtifactReference | None: ...

    def read_latest_artifact_reference(
        self, kind: work_models.ArtifactKind, key: str
    ) -> stored_state.ArtifactReference | None: ...

    def read_evidence_reference(self, key: str, revision: int) -> stored_state.EvidenceArtifactReference | None: ...

    def read_latest_evidence_reference(self, key: str) -> stored_state.EvidenceArtifactReference | None: ...

    def read_artifact_reference_by_id(
        self, artifact_ref_id: ArtifactRefId
    ) -> stored_state.ArtifactReference | None: ...

    def read_artifact_references_by_ids(
        self, artifact_ref_ids: tuple[ArtifactRefId, ...]
    ) -> Mapping[ArtifactRefId, stored_state.ArtifactReference]: ...

    def read_attempt_context(self, attempt_id: AttemptId) -> query_models.AttemptContextFacts | None: ...

    def read_active_routing(
        self, attempt: query_models.NonterminalAttemptContextFacts
    ) -> tuple[query_models.AttemptAuthorityStatus | None, query_models.ContinuedCompletionSubmission | None]: ...

    def read_early_continuation(
        self,
        attempt_id: AttemptId,
        brief_ref_id: ArtifactRefId,
        base_revision: str,
        *,
        snapshot_ref_id: ArtifactRefId | None,
    ) -> work_models.ObservedEarlyContinuation | None: ...

    def read_bound_base_commit(
        self,
        attempt_id: AttemptId,
        brief_ref_id: ArtifactRefId,
        base_revision: str,
        *,
        snapshot_ref_id: ArtifactRefId | None,
    ) -> work_models.GitCommitId | None: ...

    def read_candidate_snapshot_context(
        self, attempt_id: AttemptId
    ) -> query_models.CandidateSnapshotContextFacts | None: ...

    def read_historical_candidate_submission(
        self, attempt_id: AttemptId, history_id: HistoryId
    ) -> query_models.HistoricalCandidateSnapshotFacts | None: ...

    def read_review_job_context(
        self,
        attempt_id: AttemptId,
        checkpoint_history_id: HistoryId | None,
        correction_history_id: HistoryId | None,
        result_sha256: str | None,
        review_sha256: str | None,
    ) -> query_models.ReviewJobContextFacts | None: ...

    def read_returned_candidate_context(
        self, attempt_id: AttemptId, history_id: HistoryId
    ) -> query_models.ReturnedCandidateContextFacts | None: ...

    def read_correction_return_count(self, attempt_id: AttemptId) -> int: ...

    def read_diff_shape_context(
        self, attempt_id: AttemptId, correction_history_id: HistoryId
    ) -> DiffShapeContextFacts | None: ...

    def read_proposed_correction_return(self, attempt_id: AttemptId) -> ProposedCorrectionReturnFacts | None: ...

    def read_completion_context(self, attempt_id: AttemptId) -> query_models.CompletionContextFacts | None: ...

    def read_landing_decisions(
        self, attempt: query_models.NonterminalAttemptContextFacts
    ) -> landing_decisions.LandingDecisionBasis | None: ...

    def read_brief_review_binding(
        self, brief_artifact_ref_id: ArtifactRefId
    ) -> work_models.BriefReviewBinding | None: ...

    def read_brief_derivation_chain(self, brief_artifact_ref_id: ArtifactRefId) -> tuple[ArtifactRefId, ...]: ...

    def has_review_ancestor(self, brief_ref_id: ArtifactRefId, ancestor_ref_id: ArtifactRefId) -> bool: ...

    def read_rebind_evidence_receipt(
        self, reference: stored_state.ArtifactReference
    ) -> stored_state.StoredTransitionReceipt | None: ...

    def read_current_rebind_evidence(self, attempt_id: AttemptId, subject_revision: int) -> ArtifactRefId | None: ...

    def read_brief_lineage_for_attempt(
        self, attempt_id: AttemptId
    ) -> tuple[tuple[work_models.BriefDerivation, ...], tuple[work_models.BriefReviewBinding, ...]]: ...

    def read_attempt_authority_status(self, attempt_id: AttemptId) -> query_models.AttemptAuthorityStatus | None: ...

    def read_brief_definitions(
        self, item_ids: tuple[WorkItemId, ...]
    ) -> Mapping[WorkItemId, stored_state.ItemDefinitionRevision]: ...

    def read_item_status(self, work_item_id: WorkItemId) -> query_models.ItemStatusFacts | None: ...

    def read_integration_facts(self, work_item_id: WorkItemId) -> query_models.IntegrationFacts | None: ...

    def read_branch_owners(self, branch: str) -> query_models.BranchOwnersFacts: ...


class EvidenceSelectionSnapshot(EvidenceSelectionFacts, Protocol):
    """Exact selected SQLite facts and artifact bytes with a shared read lifetime."""

    def read(
        self, reference: stored_state.ArtifactReference | stored_state.EvidenceArtifactReference | BriefArtifactRef
    ) -> bytes: ...

    def read_artifacts(self, references: tuple[stored_state.ArtifactReference, ...]) -> ArtifactReader: ...

    def read_proposal_continuation_attempts(self) -> tuple[query_models.ProposalContinuationAttempt, ...]: ...


class WorkStore(GeneratedViewReader, EvidenceSelectionFacts, Protocol):
    def evidence_snapshot(self) -> AbstractContextManager[EvidenceSelectionSnapshot]: ...

    def read_consolidation_facts(self, plan: consolidation.Plan, now: datetime) -> consolidation_models.Facts: ...

    def read_obligation_origins(
        self, origins: tuple[work_models.ObligationOrigin, ...]
    ) -> frozenset[work_models.ObligationOrigin]: ...

    def read_obligation_coverage(
        self, source_item: WorkItemId, replacement_item: WorkItemId | None
    ) -> obligation_coverage.CoverageFacts: ...

    def read_roadmap(self, now: datetime) -> roadmap.Projection: ...

    def read_cancellation_preview(self, item_id: WorkItemId) -> cancellation_models.CancellationPreview | None: ...

    def read_validation_snapshot(
        self,
    ) -> tuple[stored_state.StoredWorkState, VerifiedArtifactContents | ArtifactPayloadFailure]: ...

    def write(self) -> AbstractContextManager[WorkTransaction]: ...

    def accept_artifact_reference(
        self,
        published: ArtifactRef,
        accepted_at: datetime,
        ownership: artifact_identity.ItemArtifactOwner | None,
    ) -> DecisionResult[ArtifactReferenceAcceptance, StaleWriteCode]: ...

    def record_dispatch_review_binding(
        self, binding: work_models.BriefReviewBinding, action: decision_models.DispatchAction
    ) -> DecisionResult[bool, StaleWriteCode]: ...

    def read_preparation_authority_status(
        self, work_item_id: WorkItemId
    ) -> query_models.PreparationAuthorityStatus | None: ...

    def read_item_definition_history(
        self, work_item_id: WorkItemId, *, limit: int, before_revision: int | None
    ) -> query_models.ItemDefinitionHistoryFacts: ...

    def read_parallel_preview(
        self, work_item_ids: tuple[WorkItemId, ...]
    ) -> query_models.ParallelPreviewFacts | None: ...

    def read_project_status(self) -> query_models.ProjectStatusFacts: ...

    def read_recent_receipts(self, *, through_revision: int) -> tuple[query_models.RecentReceiptFacts, ...]: ...

    def read_current_action_snapshot(self, now: datetime) -> LedgerSnapshot: ...

    def read_leased_action_snapshot(
        self, role: decision_models.LeasedRole, lease_id: LeaseId, generation: int, now: datetime
    ) -> LedgerSnapshot: ...

    def read_current_parallel_snapshot(self, now: datetime) -> LedgerSnapshot: ...

    def read_overview_page(self, after_position: int, max_items: int) -> query_models.DiscoveryFacts: ...


class ProjectExportReader(Protocol):
    def read_project_export_snapshot(self) -> tuple[ProjectExportState, VerifiedArtifactContents]: ...


class ValidatedStateReader(Protocol):
    """Explicit capability for full integrity validation and state assembly."""

    def read_validation_snapshot(
        self,
    ) -> tuple[stored_state.StoredWorkState, VerifiedArtifactContents | ArtifactPayloadFailure]: ...


class ItemDefinitionReader(CurrentItemDefinitionReader, Protocol):
    def read_item_definition_history(
        self, work_item_id: WorkItemId, *, limit: int, before_revision: int | None
    ) -> query_models.ItemDefinitionHistoryFacts: ...


class ItemStatusReader(Protocol):
    def read_item_status(self, work_item_id: WorkItemId) -> query_models.ItemStatusFacts | None: ...


class ItemStatusArtifactReader(Protocol):
    """Read the artifacts item status projects for its current attempt.

    The current brief is read by its accepted reference and identity-checked against the attempt; the ready review
    is the record-ready review bound to the attempt's current candidate, that same decoded brief, result and review.
    """

    def read_attempt_brief(
        self, attempt: query_models.ItemStatusAttemptFacts
    ) -> work_brief_models.AcceptedBrief | work_brief_models.WorkBriefFailure: ...

    def read_ready_candidate_review(
        self, attempt: query_models.ItemStatusAttemptFacts, brief: work_brief_models.AcceptedBrief
    ) -> query_models.ReadyCandidateReview | None: ...


class BranchOwnerReader(Protocol):
    def read_branch_owners(self, branch: str) -> query_models.BranchOwnersFacts: ...


class AttemptContextReader(Protocol):
    def read_attempt_context(self, attempt_id: AttemptId) -> query_models.AttemptContextFacts | None: ...


class AttemptInspectionContextReader(Protocol):
    """Read one attempt context, naming a damaged consumed pause receipt instead of rejecting the state."""

    def read_attempt_inspection_context(
        self, attempt_id: AttemptId
    ) -> query_models.AttemptContextFacts | query_models.DamagedTransitionReceipt | None: ...


class ReviewJobContextReader(Protocol):
    def read_review_job_context(
        self,
        attempt_id: AttemptId,
        checkpoint_history_id: HistoryId | None,
        correction_history_id: HistoryId | None,
        result_sha256: str | None,
        review_sha256: str | None,
    ) -> query_models.ReviewJobContextFacts | None: ...


class ParallelPreviewReader(Protocol):
    def read_parallel_preview(
        self, work_item_ids: tuple[WorkItemId, ...]
    ) -> query_models.ParallelPreviewFacts | None: ...


class GeneratedViewSetReader(BoardStore, Protocol):
    def read_available_sibling_digests(self, digests: frozenset[str]) -> frozenset[str]: ...

    """Project-wide generated-view facts without unrelated stored state."""

    def read_all_generated_view_snapshot(self, now: datetime) -> query_models.GeneratedViewSnapshot: ...

    def read_available_artifact_digests(self) -> frozenset[str]: ...
