from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from pinboard.application import cancellation_models, consolidation_models, hotspot_map, query_models, stored_state
from pinboard.application.artifacts import ArtifactRef, EvidenceArtifactRef, ResultArtifactRef
from pinboard.domain import authority_models, consolidation, decision_models, work_models
from pinboard.domain.identifiers import (
    ArtifactRefId,
    AttemptId,
    HistoryId,
    HistorySubjectId,
    HostId,
    TaskId,
    WorkItemId,
)
from pinboard.domain.ordering import OrderChange
from pinboard.domain.proposal_models import ProposalCreationDecision

if TYPE_CHECKING:
    from pinboard.application.brief_review_lineage import BaseSyncReviewEvidence


@dataclass(frozen=True, slots=True)
class MutationReceipt:
    """Stored-history identity for an ordinary transition receipt."""

    transition: decision_models.TransitionReceipt
    history_id: HistoryId
    project_revision: int
    action_kind: decision_models.ActionKind
    subject_id: HistorySubjectId
    artifact_ref_id: ArtifactRefId | None
    authorization: decision_models.AuthorizationKind
    actor_task_id: TaskId | None
    actor_host_id: HostId | None
    input_schema: str
    input_payload: work_models.CanonicalJson


@dataclass(frozen=True, slots=True)
class MutationAllocation:
    """Exact singleton allocation facts read inside one locked write transaction."""

    project_revision: int
    next_history_id: HistoryId


@dataclass(frozen=True, slots=True)
class CheckpointMutationAllocation(MutationAllocation):
    """Additional identities required only by checkpoint artifact acceptance."""

    next_artifact_ref_id: ArtifactRefId
    accepted_artifacts: tuple[stored_state.ArtifactReference, ...]


@dataclass(frozen=True, slots=True)
class CommittedEffect:
    """One receipt plus the exact generated projections changed by its commit."""

    receipt: MutationReceipt
    work_item_ids: tuple[WorkItemId, ...]
    attempt_ids: tuple[AttemptId, ...]
    continuation_attempt_id: AttemptId | None
    aggregate_scope: hotspot_map.AggregateViewScope
    purged_artifact_digests: frozenset[str]


@dataclass(frozen=True, slots=True)
class PreparationStart:
    effect: CommittedEffect
    authority: authority_models.PreparationLeaseAuthority


@dataclass(frozen=True, slots=True)
class AttemptAuthorityMutationResult:
    effect: CommittedEffect
    authority: query_models.AttemptAuthorityStatus
    work_item_id: WorkItemId


@dataclass(frozen=True, slots=True)
class PreparationAuthorityMutationResult:
    effect: CommittedEffect
    authority: query_models.PreparationAuthorityStatus


@dataclass(frozen=True, slots=True)
class ProposalCreationResult:
    effect: CommittedEffect
    item: query_models.CreatedProposalItem


@dataclass(frozen=True, slots=True)
class ProposalCreationMutation:
    """Persists an authorized proposal intake without deciding its legality."""

    receipt: MutationReceipt
    decision: ProposalCreationDecision


@dataclass(frozen=True, slots=True)
class CompletionArtifactChanges:
    """Historical terminal report and review documents published by ordinary completion."""

    result: ResultArtifactRef
    result_id: ArtifactRefId
    review: EvidenceArtifactRef
    review_id: ArtifactRefId
    package: EvidenceArtifactRef
    package_id: ArtifactRefId


@dataclass(frozen=True, slots=True)
class VerifiedCompletionArtifactChange:
    package: EvidenceArtifactRef
    package_id: ArtifactRefId
    candidate_recorded_at: datetime


@dataclass(frozen=True, slots=True)
class CheckpointAcceptanceArtifactChanges:
    candidate: EvidenceArtifactRef
    candidate_id: ArtifactRefId
    result: ResultArtifactRef
    result_id: ArtifactRefId
    review: EvidenceArtifactRef
    review_id: ArtifactRefId
    package: EvidenceArtifactRef
    package_id: ArtifactRefId


@dataclass(frozen=True, slots=True)
class CompletionAcceptanceMutation:
    decision: decision_models.CompletionAcceptanceDecision
    receipt: MutationReceipt
    completion_artifacts: CompletionArtifactChanges | VerifiedCompletionArtifactChange


@dataclass(frozen=True, slots=True)
class TransitionMutation:
    """Persists one accepted closed lifecycle decision as an exact relational delta."""

    decision: decision_models.TransitionDecision
    receipt: MutationReceipt
    rebind_review_evidence: PreparedRebindReviewEvidence | None


@dataclass(frozen=True, slots=True)
class PreparedRebindReviewEvidence:
    witness: BaseSyncReviewEvidence
    artifact: ArtifactRef


@dataclass(frozen=True, slots=True)
class ReviewSubmissionMutation:
    """Persists review submission with its accepted immutable candidate snapshot."""

    decision: decision_models.TransitionDecision
    receipt: MutationReceipt
    candidate_snapshot: EvidenceArtifactRef
    candidate_snapshot_id: ArtifactRefId


@dataclass(frozen=True, slots=True)
class RefreshBaseMutation:
    """Persists a coordinator base refresh with its base-refreshed brief and new candidate snapshot."""

    decision: decision_models.TransitionDecision
    receipt: MutationReceipt
    refreshed_brief: ArtifactRef
    refreshed_brief_id: ArtifactRefId
    candidate_snapshot: EvidenceArtifactRef
    candidate_snapshot_id: ArtifactRefId


@dataclass(frozen=True, slots=True)
class CheckpointAcceptanceMutation:
    """Persists checkpoint acceptance with its required result, review, and package artifacts."""

    decision: decision_models.CheckpointAcceptanceDecision
    receipt: MutationReceipt
    checkpoint_artifacts: CheckpointAcceptanceArtifactChanges


@dataclass(frozen=True, slots=True)
class AttemptAuthorityMutation:
    """Persists an authorized attempt-authority change without deciding its legality."""

    receipt: MutationReceipt
    decision: authority_models.AttemptAuthorityDecision
    aggregate_scope: hotspot_map.AggregateViewScope


@dataclass(frozen=True, slots=True)
class PreparationAuthorityMutation:
    """Persists an authorized preparation-authority change without deciding its legality."""

    receipt: MutationReceipt
    decision: authority_models.PreparationAuthorityDecision
    aggregate_scope: hotspot_map.AggregateViewScope


@dataclass(frozen=True, slots=True)
class OrderMutation:
    receipt: MutationReceipt
    change: OrderChange


@dataclass(frozen=True, slots=True)
class CancellationMutation:
    receipt: MutationReceipt
    preview: cancellation_models.CancellationPreview


@dataclass(frozen=True, slots=True)
class ConsolidationMutation:
    receipt: MutationReceipt
    change: consolidation.Change
    queue_changes: tuple[consolidation_models.QueueChange, ...]


type StoredStateMutation = (
    ConsolidationMutation
    | CancellationMutation
    | OrderMutation
    | TransitionMutation
    | ReviewSubmissionMutation
    | RefreshBaseMutation
    | CheckpointAcceptanceMutation
    | ProposalCreationMutation
    | AttemptAuthorityMutation
    | PreparationAuthorityMutation
    | CompletionAcceptanceMutation
)
