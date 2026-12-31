from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Literal, assert_never

import msgspec

from pinboard.application import artifact_identity, definition_compatibility, released_receipt_compatibility
from pinboard.application.design_notes import DesignNoteLink
from pinboard.domain import authority_models, decision_models, initiatives, work_models
from pinboard.domain.errors import DecisionFailure
from pinboard.domain.history import (
    accepted_definition_bytes,
    decode_work_item_definition,
)
from pinboard.domain.identifiers import (
    ActionId,
    ArtifactRefId,
    AttemptId,
    CheckpointId,
    HistoryId,
    HistorySubjectId,
    HostId,
    LeaseId,
    ProposalId,
    TaskId,
    WorkItemId,
)

type StoredDefinition = work_models.WorkItemDefinition | definition_compatibility.HistoricalDefinitionV1


def decode_stored_definition(payload: bytes) -> StoredDefinition:
    schema = msgspec.json.decode(payload, type=dict[str, msgspec.Raw]).get("schema")
    if schema is not None and msgspec.json.decode(schema, type=str) == "pinboard-work-item-definition/v1":
        record = msgspec.json.decode(payload, type=definition_compatibility.HistoricalDefinitionV1, strict=True)
        if msgspec.json.encode(record, order="sorted") + b"\n" != payload:
            raise ValueError("Definition JSON must use the canonical encoding.")
        return record
    definition = decode_work_item_definition(payload)
    if isinstance(definition, DecisionFailure):
        raise ValueError(definition.message)
    return definition


def stored_definition_bytes(definition: StoredDefinition) -> bytes:
    """Encode a stored definition, validated where it entered, to its canonical bytes."""
    match definition:
        case work_models.WorkItemDefinition():
            return accepted_definition_bytes(definition)
        case definition_compatibility.HistoricalDefinitionV1():
            return msgspec.json.encode(definition, order="sorted") + b"\n"
        case _ as unreachable:
            assert_never(unreachable)


class StoredWorkItemState(Enum):
    INTAKE = "intake"
    READY = "ready"
    ACTIVE = "active"
    PAUSED = "paused"
    BLOCKED = "blocked"
    REVIEW = "review"
    DONE = "done"
    SUPERSEDED = "superseded"
    DROPPED = "dropped"


def allowed_current_attempt_states(
    value: StoredWorkItemState,
) -> tuple[work_models.AttemptState | None, ...]:
    match value:
        case StoredWorkItemState.ACTIVE:
            return (work_models.AttemptState.ACTIVE,)
        case StoredWorkItemState.PAUSED:
            return (work_models.AttemptState.PAUSED,)
        case StoredWorkItemState.BLOCKED:
            return (None, work_models.AttemptState.BLOCKED)
        case StoredWorkItemState.REVIEW:
            return (None, work_models.AttemptState.REVIEW)
        case (
            StoredWorkItemState.INTAKE
            | StoredWorkItemState.READY
            | StoredWorkItemState.DONE
            | StoredWorkItemState.SUPERSEDED
            | StoredWorkItemState.DROPPED
        ):
            return (None,)
        case _ as unreachable:
            assert_never(unreachable)


def prerequisite_outcome(value: StoredWorkItemState) -> work_models.PrerequisiteOutcome:
    """Where a stored prerequisite stands: finished when done or superseded, cancelled when dropped, else live."""

    match value:
        case StoredWorkItemState.DONE | StoredWorkItemState.SUPERSEDED:
            return work_models.PrerequisiteOutcome.FINISHED
        case StoredWorkItemState.DROPPED:
            return work_models.PrerequisiteOutcome.CANCELLED
        case (
            StoredWorkItemState.INTAKE
            | StoredWorkItemState.READY
            | StoredWorkItemState.ACTIVE
            | StoredWorkItemState.PAUSED
            | StoredWorkItemState.BLOCKED
            | StoredWorkItemState.REVIEW
        ):
            return work_models.PrerequisiteOutcome.LIVE
        case _ as unreachable:
            assert_never(unreachable)


def live_work_state(value: StoredWorkItemState) -> work_models.WorkState | None:
    match value:
        case StoredWorkItemState.INTAKE:
            # Released SQLite v6 used intake for saved work. Current work has one ready state.
            return work_models.WorkState.READY
        case (
            StoredWorkItemState.READY
            | StoredWorkItemState.ACTIVE
            | StoredWorkItemState.PAUSED
            | StoredWorkItemState.BLOCKED
            | StoredWorkItemState.REVIEW
        ):
            return work_models.WorkState(value.value)
        case StoredWorkItemState.DONE | StoredWorkItemState.SUPERSEDED | StoredWorkItemState.DROPPED:
            return None
        case _ as unreachable:
            assert_never(unreachable)


def stored_live_work_state(
    value: work_models.WorkState,
) -> StoredWorkItemState:
    match value:
        case (
            work_models.WorkState.READY
            | work_models.WorkState.ACTIVE
            | work_models.WorkState.PAUSED
            | work_models.WorkState.BLOCKED
            | work_models.WorkState.REVIEW
        ):
            return StoredWorkItemState(value.value)
        case _ as unreachable:
            assert_never(unreachable)


def stored_close_outcome(value: work_models.CloseOutcome) -> StoredWorkItemState:
    match value:
        case work_models.CloseOutcome.DONE | work_models.CloseOutcome.DROPPED | work_models.CloseOutcome.SUPERSEDED:
            return StoredWorkItemState(value.value)
        case _ as unreachable:
            assert_never(unreachable)


@dataclass(frozen=True, slots=True)
class ProjectRecord:
    application: Literal["pinboard"]
    schema_version: Literal[15, 19, 20, 21, 22, 23]
    revision: int
    host_epoch: int
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class ArtifactReference:
    artifact_ref_id: ArtifactRefId
    key: str
    revision: int
    kind: work_models.ArtifactKind
    selector: str
    content_sha256: str
    size_bytes: int
    accepted_revision: int
    created_at: datetime
    owners: tuple[artifact_identity.Ownership, ...]


@dataclass(frozen=True, slots=True)
class BriefArtifactReference:
    """An accepted reference whose kind is fixed to a brief; `read_accepted_work_brief` converts the stored one."""

    artifact_ref_id: ArtifactRefId
    key: str
    revision: int
    kind: Literal[work_models.ArtifactKind.BRIEF]
    selector: str
    content_sha256: str
    size_bytes: int
    accepted_revision: int
    created_at: datetime
    owners: tuple[artifact_identity.Ownership, ...]


@dataclass(frozen=True, slots=True)
class EvidenceArtifactReference:
    """An accepted reference whose kind is fixed to evidence; `evidence_reference` converts a stored one."""

    artifact_ref_id: ArtifactRefId
    key: str
    revision: int
    kind: Literal[work_models.ArtifactKind.EVIDENCE]
    selector: str
    content_sha256: str
    size_bytes: int
    accepted_revision: int
    created_at: datetime
    owners: tuple[artifact_identity.Ownership, ...]


def evidence_reference(
    reference: ArtifactReference, kind: Literal[work_models.ArtifactKind.EVIDENCE]
) -> EvidenceArtifactReference:
    """Fix the evidence kind that the reference's producer established, by checking it or by selecting under it."""
    return EvidenceArtifactReference(
        reference.artifact_ref_id,
        reference.key,
        reference.revision,
        kind,
        reference.selector,
        reference.content_sha256,
        reference.size_bytes,
        reference.accepted_revision,
        reference.created_at,
        reference.owners,
    )


@dataclass(frozen=True, slots=True)
class StoredWorkItem:
    item_id: WorkItemId
    state: StoredWorkItemState
    timing: work_models.Timing | None
    source: str | None
    outcome_evidence: str | None
    next_action: str | None
    notes: str | None
    subject_revision: int
    recorded_at: datetime
    updated_at: datetime
    queue_position: int | None


@dataclass(frozen=True, slots=True)
class ItemDefinitionRevision[Definition: StoredDefinition = StoredDefinition]:
    """One accepted definition revision of a work item.

    A stored row may hold any `StoredDefinition`, so reads use the default. Every definition write stores a definition
    Pinboard accepted as current, so the write path takes `ItemDefinitionRevision[work_models.WorkItemDefinition]`.
    """

    item_id: WorkItemId
    revision: int
    digest: str
    definition: Definition
    reason: str
    source_task_id: TaskId
    before_digest: str | None
    after_digest: str
    accepted_project_revision: int
    accepted_at: datetime


@dataclass(frozen=True, slots=True)
class ItemDependency:
    item_id: WorkItemId
    dependency_id: WorkItemId
    position: int
    checkpoint_id: CheckpointId | None = field(kw_only=True)

    @property
    def target(self) -> work_models.Dependency:
        if self.checkpoint_id is None:
            return self.dependency_id
        return work_models.CheckpointDependency(self.dependency_id, self.checkpoint_id)


@dataclass(frozen=True, slots=True)
class CheckpointAcceptance:
    history_id: HistoryId
    item_id: WorkItemId
    checkpoint_id: CheckpointId


@dataclass(frozen=True, slots=True)
class StoredAttempt:
    attempt_id: AttemptId
    item_id: WorkItemId
    state: work_models.AttemptState
    branch: str
    base_revision: str
    provenance: str
    brief_artifact_ref_id: ArtifactRefId
    result_artifact_ref_id: ArtifactRefId | None
    candidate_revision: str | None
    candidate_recorded_at: datetime | None
    accepted_scope_revision: int
    accepted_scope_digest: str
    subject_revision: int
    recorded_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class StoredProposal:
    proposal_id: ProposalId
    created_at: datetime
    recorded_at: datetime
    source_task_id: TaskId
    user_label: str
    trigger: str
    why_it_matters: str
    relation: work_models.ProposalRelation
    effect: str
    unlock: str
    urgency_evidence: str
    disposition: released_receipt_compatibility.StoredProposalDisposition | None
    subject_revision: int


@dataclass(frozen=True, slots=True)
class ProposalEvidence:
    proposal_id: ProposalId
    position: int
    selector: str


@dataclass(frozen=True, slots=True)
class ProposalFreshness:
    proposal_id: ProposalId
    position: int
    assumption: str


@dataclass(frozen=True, slots=True)
class StoredPlannedReplacement:
    affected_item_id: WorkItemId
    relation_revision: int
    replacement_item_id: WorkItemId
    replacement_cost: str
    status: work_models.PlannedReplacementStatus
    recorded_by: TaskId
    recorded_at: datetime
    accepted_project_revision: int


@dataclass(frozen=True, slots=True)
class StoredReplacementDisposition:
    affected_item_id: WorkItemId
    relation_revision: int
    rationale: str
    accepted_cost: str
    recorded_by: TaskId
    recorded_at: datetime
    accepted_project_revision: int


@dataclass(frozen=True, slots=True)
class ReplacementRecords:
    planned_replacements: tuple[StoredPlannedReplacement, ...]
    dispositions: tuple[StoredReplacementDisposition, ...]


@dataclass(frozen=True, slots=True)
class AttemptLeaseCounter:
    attempt_id: AttemptId
    generation_high_water: int


@dataclass(frozen=True, slots=True)
class AttemptLeaseGeneration:
    attempt_id: AttemptId
    generation: int
    lease_id: LeaseId
    task_id: TaskId
    host_id: HostId


@dataclass(frozen=True, slots=True)
class StoredAttemptLease:
    attempt_id: AttemptId
    generation: int
    acquired_at: datetime
    expires_at: datetime
    state: authority_models.AttemptLeaseStatus


@dataclass(frozen=True, slots=True)
class PreparationLeaseCounter:
    item_id: WorkItemId
    generation_high_water: int


@dataclass(frozen=True, slots=True)
class PreparationLeaseGeneration:
    item_id: WorkItemId
    generation: int
    lease_id: LeaseId
    task_id: TaskId
    host_id: HostId


@dataclass(frozen=True, slots=True)
class StoredPreparationLease:
    item_id: WorkItemId
    generation: int
    definition_revision: int
    definition_digest: str
    acquired_at: datetime
    expires_at: datetime
    state: authority_models.PreparationLeaseStatus


@dataclass(frozen=True, slots=True)
class StoredTransitionReceipt:
    history_id: HistoryId
    project_revision: int
    action_id: ActionId
    action_kind: decision_models.ActionKind | released_receipt_compatibility.HistoricalActionKind
    subject_id: HistorySubjectId
    artifact_ref_id: ArtifactRefId | None
    authorization: decision_models.AuthorizationKind
    actor_task_id: TaskId | None
    actor_host_id: HostId | None
    input_schema: str
    input_payload: work_models.CanonicalJson
    outcome_schema: str
    outcome_payload: work_models.CanonicalJson
    committed_at: datetime


@dataclass(frozen=True, slots=True)
class StoredUnblocker:
    """A held item's current unblocker, decoded once from its stored canonical form."""

    item_id: WorkItemId
    unblocker: work_models.Unblocker


@dataclass(frozen=True, slots=True)
class MigratedAmendmentEnd:
    """The approval was already historical when its ledger advanced from v15."""


@dataclass(frozen=True, slots=True)
class SupersededAmendment:
    history_id: HistoryId
    human_decision: str


@dataclass(frozen=True, slots=True)
class StoredAttemptAmendment:
    """One recorded attempt amendment, keyed by the receipt that recorded it.

    prior_attempt_revision is the attempt's subject revision before the amendment, so a reader can find the
    condition the amendment left in place.
    """

    history_id: HistoryId
    attempt_id: AttemptId
    prior_attempt_revision: int
    recorded_at: datetime
    amendment: work_models.AttemptAmendment
    end: MigratedAmendmentEnd | SupersededAmendment | None


@dataclass(frozen=True, slots=True)
class StoredReleasedHold:
    """One unstarted items hold released automatically at the named transition receipt."""

    history_id: HistoryId
    item_id: WorkItemId
    previous_state: StoredWorkItemState
    previous_subject_revision: int
    unblocker: work_models.WaitingForItemsToFinish


@dataclass(frozen=True, slots=True)
class LifecycleRecords:
    project: ProjectRecord
    decision_batch_references: tuple[DecisionBatchReference, ...] = field(kw_only=True)
    checkpoint_acceptances: tuple[CheckpointAcceptance, ...] = field(kw_only=True)
    unblockers: tuple[StoredUnblocker, ...] = field(kw_only=True)
    amendments: tuple[StoredAttemptAmendment, ...] = field(kw_only=True)
    released_holds: tuple[StoredReleasedHold, ...] = field(kw_only=True)
    brief_derivations: tuple[work_models.BriefDerivation, ...] = field(kw_only=True)
    brief_review_bindings: tuple[work_models.BriefReviewBinding, ...] = field(kw_only=True)
    work_items: tuple[StoredWorkItem, ...] = ()
    dependencies: tuple[ItemDependency, ...] = ()
    attempts: tuple[StoredAttempt, ...] = ()
    definition_revisions: tuple[ItemDefinitionRevision, ...] = ()


@dataclass(frozen=True, slots=True)
class DecisionBatchReference:
    attempt_id: AttemptId
    pause_history_id: HistoryId
    resume_history_id: HistoryId | None


@dataclass(frozen=True, slots=True)
class ProposalRecords:
    proposals: tuple[StoredProposal, ...] = ()
    evidence: tuple[ProposalEvidence, ...] = ()
    freshness: tuple[ProposalFreshness, ...] = ()


@dataclass(frozen=True, slots=True)
class AuthorityRecords:
    attempt_counters: tuple[AttemptLeaseCounter, ...] = ()
    attempt_generations: tuple[AttemptLeaseGeneration, ...] = ()
    attempt_leases: tuple[StoredAttemptLease, ...] = ()
    preparation_counters: tuple[PreparationLeaseCounter, ...] = ()
    preparation_generations: tuple[PreparationLeaseGeneration, ...] = ()
    preparation_leases: tuple[StoredPreparationLease, ...] = ()


@dataclass(frozen=True, slots=True)
class StoredWorkState:
    lifecycle: LifecycleRecords
    proposals: ProposalRecords
    replacements: ReplacementRecords
    artifact_references: tuple[ArtifactReference, ...]
    authority: AuthorityRecords
    transition_receipts: tuple[StoredTransitionReceipt, ...]
    initiatives: tuple[initiatives.Initiative, ...]
    off_roadmap_episodes: tuple[initiatives.OffRoadmapEpisode, ...]
    design_notes: tuple[DesignNoteLink, ...]


@dataclass(frozen=True, slots=True)
class ArchiveHistoryFacts:
    """Original terminal evidence selected for one archival certificate."""

    attempt: StoredAttempt
    artifact_references: tuple[ArtifactReference, ...]
    transition_receipts: tuple[StoredTransitionReceipt, ...]
    definition_revisions: tuple[ItemDefinitionRevision, ...]
