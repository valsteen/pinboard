from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Annotated, Literal, assert_never

import msgspec

from pinboard.application import (
    artifacts,
    decision_batches,
    definition_compatibility,
    released_receipt_compatibility,
    roadmap,
    stored_state,
    unblockers,
    work_brief_models,
)
from pinboard.domain import authority_models, decision_models, history, work_models
from pinboard.domain.errors import DescribedCode
from pinboard.domain.identifiers import (
    ActionId,
    ArtifactRefId,
    AttemptId,
    HistoryId,
    HistorySubjectId,
    HostId,
    LeaseId,
    ProposalId,
    TaskId,
    WorkItemId,
)
from pinboard.domain.ledger import LedgerSnapshot


@dataclass(frozen=True, slots=True)
class ProjectStatusFacts:
    project_revision: int
    active_attempts: tuple[AttemptId, ...]
    counts: tuple[tuple[str, int], ...]


@dataclass(frozen=True, slots=True)
class RecentReceiptFacts:
    history_id: HistoryId
    project_revision: int
    action_kind: str
    subject_id: HistorySubjectId
    committed_at: datetime


@dataclass(frozen=True, slots=True)
class LivePortfolioFacts:
    """Live items with direct dependency reasons, open attempts, and preparation authority; no attempt authority, receipts, or artifacts.

    Each live item's stored record-change time comes from its item row, so the board shows when things changed without
    reading transition receipts or the project record.
    """

    snapshot: LedgerSnapshot
    proposals: tuple[stored_state.StoredProposal, ...]
    preparations: tuple[PreparationAuthorityStatus, ...]
    item_updated_at: tuple[tuple[WorkItemId, datetime], ...]


@dataclass(frozen=True, slots=True)
class DecisionScope:
    """Exact persisted relationships whose current facts can affect one decision."""

    work_item_ids: tuple[WorkItemId, ...]
    related_work_item_ids: tuple[WorkItemId, ...]
    dependency_closure_roots: tuple[WorkItemId, ...]
    live_dependent_roots: tuple[WorkItemId, ...]
    live_dependent_attempt_ids: tuple[AttemptId, ...]
    attempt_ids: tuple[AttemptId, ...]
    proposal_ids: tuple[ProposalId, ...]
    artifact_ref_ids: tuple[ArtifactRefId, ...]
    completion_history_attempt_ids: tuple[AttemptId, ...]
    read_current_amendments: bool


@dataclass(frozen=True, slots=True)
class AttemptLineage:
    attempt_id: AttemptId
    work_item_id: WorkItemId
    branch: str
    base_revision: str


@dataclass(frozen=True, slots=True)
class DecisionFacts:
    snapshot: LedgerSnapshot
    attempt_lineage: tuple[AttemptLineage, ...]


@dataclass(frozen=True, slots=True)
class ItemReleasedHoldView:
    """One automatically released unstarted items hold and its triggering receipt."""

    history_id: HistoryId
    project_revision: int
    action_id: ActionId
    committed_at: datetime
    previous_state: stored_state.StoredWorkItemState
    previous_subject_revision: int
    unblocker: work_models.WaitingForItemsToFinish


@dataclass(frozen=True, slots=True)
class ItemProjectionFacts:
    work_item: stored_state.StoredWorkItem
    dependencies: tuple[work_models.Dependency, ...]
    overview: OverviewItem | None
    definition: stored_state.ItemDefinitionRevision
    review_history: tuple[stored_state.StoredTransitionReceipt, ...]
    pause_reason: RecordedPauseReason
    decision_batch: decision_batches.DecisionBatchView | None
    released_holds: tuple[ItemReleasedHoldView, ...]


@dataclass(frozen=True, slots=True)
class ItemOverviewFacts:
    work_item: work_models.WorkItem
    dependency_outcomes: tuple[tuple[work_models.Dependency, work_models.PrerequisiteOutcome], ...]
    accepted_checkpoints: frozenset[work_models.CheckpointDependency]
    definition: work_models.DefinitionAnchor
    proposals: tuple[stored_state.StoredProposal, ...]
    preparation: PreparationAuthorityStatus | None
    replacement: work_models.PlannedReplacement | None
    replacement_disposition: work_models.ReplacementDisposition | None


@dataclass(frozen=True, slots=True)
class AttemptProjectionFacts:
    attempt: stored_state.StoredAttempt
    item_state: stored_state.StoredWorkItemState
    brief_reference: artifacts.BriefArtifactRef | None
    archive: tuple[stored_state.ArtifactReference, stored_state.ArchiveHistoryFacts] | None
    hold: unblockers.HoldDescription | None
    """The held attempt's item hold sentence; none while the attempt is not paused or blocked."""
    amendments: tuple[stored_state.StoredAttemptAmendment, ...]
    """Every amendment recorded on the attempt, in recording order."""


@dataclass(frozen=True, slots=True)
class HistoryProjectionFacts:
    receipt: stored_state.StoredTransitionReceipt
    released_holds: tuple[stored_state.StoredReleasedHold, ...]


@dataclass(frozen=True, slots=True)
class GeneratedViewFacts:
    project_revision: int
    items: tuple[ItemProjectionFacts, ...]
    attempts: tuple[AttemptProjectionFacts, ...]
    receipts: tuple[HistoryProjectionFacts, ...]
    amendments: tuple[stored_state.StoredAttemptAmendment, ...]
    """The amendments the selected receipts recorded."""


@dataclass(frozen=True, slots=True)
class AttemptAuthorityStatus:
    attempt_id: AttemptId
    task_id: TaskId
    host_id: HostId
    lease_id: LeaseId
    generation: int
    acquired_at: datetime
    expires_at: datetime
    status: authority_models.AttemptLeaseStatus


class CreatedProposalItem(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    item_id: WorkItemId
    state: stored_state.StoredWorkItemState
    queue_position: Annotated[int, msgspec.Meta(ge=1)]


@dataclass(frozen=True, slots=True)
class PreparationAuthorityStatus:
    work_item_id: WorkItemId
    definition_revision: int
    definition_digest: str
    task_id: TaskId
    host_id: HostId
    lease_id: LeaseId
    generation: int
    acquired_at: datetime
    expires_at: datetime
    status: authority_models.PreparationLeaseStatus


class IntegrationRelation(Enum):
    CANDIDATE_INTEGRATED = "candidate-integrated"
    CANDIDATE_PENDING_ON_ACCEPTED_BASE = "candidate-pending-on-accepted-base"
    CANDIDATE_PENDING_ON_SQUASH_EQUIVALENT_BASE = "candidate-pending-on-squash-equivalent-base"
    CANDIDATE_RESIDUAL = "candidate-residual"
    DIVERGED = "diverged"
    TARGET_STALE = "target-stale"


class RepositoryPhase(Enum):
    DISPOSITION = "disposition"
    CLEANUP = "cleanup"
    TERMINAL = "terminal"
    CORRECTION = "correction"
    REFRESH = "refresh"


class RuntimeEffect(Enum):
    SOURCE_CHECKOUT = "source-checkout"
    SHARED_WORK_ROOT = "shared-work-root"
    GIT_METADATA = "git-metadata"


class RuntimeEffectStatus(Enum):
    ALLOWED = "allowed"
    DENIED = "denied"
    UNKNOWN = "unknown"
    NOT_REQUIRED = "not-required"


class CandidateLineage(Enum):
    COMMIT_CURRENT = "commit-current"
    WORKING_TREE_CURRENT = "working-tree-current"
    DRIFTED = "drifted"


class RuntimeEffectObservation(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    effect: RuntimeEffect
    status: RuntimeEffectStatus


type RuntimeEffectObservations = Annotated[
    tuple[RuntimeEffectObservation, ...],
    msgspec.Meta(min_length=3, max_length=3),
]


def _validate_reconciliation_phase(relation: IntegrationRelation, phase: RepositoryPhase) -> None:
    match relation:
        case (
            IntegrationRelation.CANDIDATE_PENDING_ON_ACCEPTED_BASE
            | IntegrationRelation.CANDIDATE_PENDING_ON_SQUASH_EQUIVALENT_BASE
        ):
            legal: tuple[RepositoryPhase, ...] = (RepositoryPhase.DISPOSITION,)
        case IntegrationRelation.CANDIDATE_INTEGRATED:
            legal = (RepositoryPhase.CLEANUP, RepositoryPhase.TERMINAL)
        case IntegrationRelation.CANDIDATE_RESIDUAL | IntegrationRelation.DIVERGED:
            legal = (RepositoryPhase.CORRECTION,)
        case IntegrationRelation.TARGET_STALE:
            legal = (RepositoryPhase.REFRESH,)
        case _ as unreachable:
            assert_never(unreachable)
    if phase not in legal:
        phases = " or ".join(value.value for value in legal)
        raise ValueError(
            f"integration relation {relation.value} does not continue in repository phase {phase.value}; "
            f"it continues only in phase {phases}. Resend the same reconciliation with phase {phases} "
            "and the effect statuses that phase requires"
        )


def _required_runtime_effects(phase: RepositoryPhase) -> tuple[bool, bool, bool]:
    match phase:
        case RepositoryPhase.DISPOSITION:
            return True, True, True
        case RepositoryPhase.CLEANUP:
            return True, False, True
        case RepositoryPhase.TERMINAL:
            return False, True, False
        case RepositoryPhase.CORRECTION | RepositoryPhase.REFRESH:
            return False, False, False
        case _ as unreachable:
            assert_never(unreachable)


def _phase_effect_status(needed: bool) -> str:
    if needed:
        return "its observed runtime permission (allowed, denied or unknown)"
    return RuntimeEffectStatus.NOT_REQUIRED.value


class AttemptReconciliation(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    target_revision: str
    relation: IntegrationRelation
    phase: RepositoryPhase
    effects: RuntimeEffectObservations

    def __post_init__(self) -> None:
        if not self.target_revision:
            raise ValueError("reconciliation target revision must be nonempty")
        if tuple(value.effect for value in self.effects) != (
            RuntimeEffect.SOURCE_CHECKOUT,
            RuntimeEffect.SHARED_WORK_ROOT,
            RuntimeEffect.GIT_METADATA,
        ):
            raise ValueError("runtime effects must be source-checkout, shared-work-root, and git-metadata in order")
        _validate_reconciliation_phase(self.relation, self.phase)
        mismatched = tuple(
            (observation, needed)
            for observation, needed in zip(self.effects, _required_runtime_effects(self.phase), strict=True)
            if needed == (observation.status == RuntimeEffectStatus.NOT_REQUIRED)
        )
        if mismatched:
            phase = self.phase.value
            reported = "; ".join(
                f"{observation.effect.value} was sent as {observation.status.value} "
                f"but phase {phase} requires {_phase_effect_status(needed)}"
                for observation, needed in mismatched
            )
            corrected = ", ".join(
                f"{observation.effect.value} as {_phase_effect_status(needed)}" for observation, needed in mismatched
            )
            raise ValueError(
                f"runtime effect status does not match repository phase {phase}: {reported}. "
                f"Resend the same reconciliation with {corrected}, and every other effect unchanged"
            )


type ContinuationActionTarget = Literal["attempt", "item"]


class ContinuationActionIdentity(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """One legal action of an attempt continuation, relative to the continuation's own attempt or item."""

    target: ContinuationActionTarget
    action_kind: decision_models.ActionKind

    def __post_init__(self) -> None:
        if decision_models.action_semantics(self.action_kind).subject_kind.value != self.target:
            raise ValueError("continuation action target must match its action kind")


def continuation_action_identity(action: decision_models.LiveAttemptAction) -> ContinuationActionIdentity:
    """Name one live-attempt action relative to its attempt or item; the action type admits no ledger action."""
    match action:
        case (
            decision_models.AcceptCheckpointAction()
            | decision_models.AcceptReviewAndContinueAction()
            | decision_models.BlockAttemptAction()
            | decision_models.CompleteAction()
            | decision_models.ContinueAction()
            | decision_models.DispatchAction()
            | decision_models.PauseAction()
            | decision_models.RebindAttemptAction()
            | decision_models.RefreshBaseAction()
            | decision_models.RecordAmendmentAction()
            | decision_models.ReturnForCorrectionAction()
            | decision_models.ReviewCandidateAction()
        ):
            return ContinuationActionIdentity("attempt", action.kind)
        case (
            decision_models.CloseAction()
            | decision_models.RecordReplacementAction()
            | decision_models.ResumeAction()
            | decision_models.RetainTemporarilyAction()
            | decision_models.ReviseWorkItemAction()
        ):
            return ContinuationActionIdentity("item", action.kind)
        case _ as unreachable:
            assert_never(unreachable)


class ActionContinuation(msgspec.Struct, tag="action", tag_field="kind", frozen=True, forbid_unknown_fields=True):
    action: ContinuationActionIdentity
    condition: str


class ReviewContinuation(
    msgspec.Struct, tag="review-subagent", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    attempt_id: str
    candidate_revision: str
    required_capability: Literal["runtime-subagent"]


class DependencyContinuation(
    msgspec.Struct, tag="wait-for-dependencies", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    dependencies: tuple[history.DependencyPayload, ...]


class RefreshTargetContinuation(
    msgspec.Struct, tag="refresh-target", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    target_revision: str


class PermissionRecoveryContinuation(
    msgspec.Struct, tag="permission-recovery", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    target_revision: str
    effect: RuntimeEffect
    status: RuntimeEffectStatus

    def __post_init__(self) -> None:
        if self.status not in (RuntimeEffectStatus.DENIED, RuntimeEffectStatus.UNKNOWN):
            raise ValueError("permission recovery requires a denied or unknown runtime effect")


class RepositoryDispositionContinuation(
    msgspec.Struct, tag="repository-disposition", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    target_revision: str
    relation: IntegrationRelation

    def __post_init__(self) -> None:
        if self.relation not in (
            IntegrationRelation.CANDIDATE_PENDING_ON_ACCEPTED_BASE,
            IntegrationRelation.CANDIDATE_PENDING_ON_SQUASH_EQUIVALENT_BASE,
        ):
            raise ValueError("repository disposition requires a pending candidate relation")


class CommitThenReinspectContinuation(
    msgspec.Struct, tag="commit-then-reinspect", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    target_revision: str
    relation: IntegrationRelation

    def __post_init__(self) -> None:
        if self.relation not in (
            IntegrationRelation.CANDIDATE_PENDING_ON_ACCEPTED_BASE,
            IntegrationRelation.CANDIDATE_PENDING_ON_SQUASH_EQUIVALENT_BASE,
        ):
            raise ValueError("commit then reinspect requires a pending candidate relation")


class RepositoryCleanupContinuation(
    msgspec.Struct, tag="repository-cleanup", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    target_revision: str


class ReconcileRepositoryContinuation(
    msgspec.Struct, tag="reconcile-repository", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    """A favorably reviewed candidate waits for the caller's repository observations."""

    candidate_revision: str
    condition: str


type ReconciliationContinuation = (
    RefreshTargetContinuation
    | PermissionRecoveryContinuation
    | RepositoryDispositionContinuation
    | CommitThenReinspectContinuation
    | RepositoryCleanupContinuation
)
type NonterminalContinuationOperation = (
    ActionContinuation
    | ReviewContinuation
    | ReconcileRepositoryContinuation
    | DependencyContinuation
    | ReconciliationContinuation
)


type NonterminalAttemptState = Literal[
    work_models.AttemptState.ACTIVE,
    work_models.AttemptState.PAUSED,
    work_models.AttemptState.BLOCKED,
    work_models.AttemptState.REVIEW,
]


class AttemptContinuationIdentity(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-attempt-continuation/v2"]
    attempt_id: str
    item_id: str
    revision: int


# The action kinds an active attempt's next operation may name, and those a review attempt's next action may name;
# the MCP continuation contract validates its wire records against the same sets.
ACTIVE_NEXT_ACTION_KINDS = (
    decision_models.ActionKind.CONTINUE,
    decision_models.ActionKind.REBIND_ATTEMPT,
    decision_models.ActionKind.PAUSE,
    decision_models.ActionKind.COMPLETE,
)
REVIEW_NEXT_ACTION_KINDS = (decision_models.ActionKind.COMPLETE, decision_models.ActionKind.RETURN_FOR_CORRECTION)


class TerminalAttemptContinuation(
    AttemptContinuationIdentity,
    tag="done",
    tag_field="state",
    frozen=True,
    forbid_unknown_fields=True,
):
    owner_task_id: None
    terminal: bool
    user_input_required: bool
    next_operation: None
    legal_actions: tuple[()]
    forbidden_routes: tuple[Literal["create-user-task", "wake-user-task", "return-ownership-to-parent"], ...]

    @property
    def state(self) -> work_models.AttemptState:
        return work_models.AttemptState.DONE

    def __post_init__(self) -> None:
        if not self.attempt_id or not self.item_id or not self.terminal or self.user_input_required:
            raise ValueError("a terminal continuation requires exact terminal flags")
        if self.forbidden_routes != ("create-user-task", "wake-user-task", "return-ownership-to-parent"):
            raise ValueError("an attempt continuation requires the exact forbidden routes")


class CancelledAttemptContinuation(
    TerminalAttemptContinuation, tag="dropped", tag_field="state", frozen=True, forbid_unknown_fields=True
):
    """Terminal retained attempt whose parent was dropped, without a completion claim."""


class SupersededAttemptContinuation(
    TerminalAttemptContinuation, tag="superseded", tag_field="state", frozen=True, forbid_unknown_fields=True
):
    """Terminal retained attempt whose work moved to a replacement item."""


class NonterminalAttemptContinuationBase(AttemptContinuationIdentity, frozen=True, forbid_unknown_fields=True):
    owner_task_id: str
    terminal: bool
    user_input_required: bool
    next_operation: NonterminalContinuationOperation
    legal_actions: tuple[ContinuationActionIdentity, ...]
    forbidden_routes: tuple[Literal["create-user-task", "wake-user-task", "return-ownership-to-parent"], ...]
    decision_batch: decision_batches.DecisionBatchView | None

    def _validate_common(self) -> None:
        """Check the continuation's identity and relationships among its projected facts."""
        if (
            not self.attempt_id
            or not self.item_id
            or self.terminal
            or self.user_input_required
            or not self.owner_task_id
            or not self.legal_actions
        ):
            raise ValueError("a nonterminal continuation requires at least one legal action")
        if self.forbidden_routes != ("create-user-task", "wake-user-task", "return-ownership-to-parent"):
            raise ValueError("an attempt continuation requires the exact forbidden routes")
        if len(set(self.legal_actions)) != len(self.legal_actions):
            raise ValueError("continuation legal actions must be unique")
        operation = self.next_operation
        if isinstance(operation, ActionContinuation):
            if operation.action not in self.legal_actions:
                raise ValueError("continuation action must be one of its legal actions")
        elif isinstance(operation, ReviewContinuation):
            if operation.attempt_id != self.attempt_id or not operation.candidate_revision:
                raise ValueError("review continuation must target its parent attempt and candidate")
            review_actions = (
                ContinuationActionIdentity("attempt", decision_models.ActionKind.ACCEPT_CHECKPOINT),
                ContinuationActionIdentity("attempt", decision_models.ActionKind.COMPLETE),
            )
            if not any(action in self.legal_actions for action in review_actions):
                raise ValueError("review continuation requires a matching checkpoint or completion action")


class ActiveAttemptContinuation(
    NonterminalAttemptContinuationBase,
    tag="active",
    tag_field="state",
    frozen=True,
    forbid_unknown_fields=True,
):
    @property
    def state(self) -> work_models.AttemptState:
        return work_models.AttemptState.ACTIVE

    def __post_init__(self) -> None:
        self._validate_common()


class ReviewAttemptContinuation(
    NonterminalAttemptContinuationBase,
    tag="review",
    tag_field="state",
    frozen=True,
    forbid_unknown_fields=True,
):
    @property
    def state(self) -> work_models.AttemptState:
        return work_models.AttemptState.REVIEW

    def __post_init__(self) -> None:
        self._validate_common()


class PausedAttemptContinuation(
    NonterminalAttemptContinuationBase,
    tag="paused",
    tag_field="state",
    frozen=True,
    forbid_unknown_fields=True,
):
    pause_reason: str | None
    """The human reason recorded by the current pause; null for a checkpoint pause or an unrecorded reason."""
    unblocker: unblockers.UnblockerPayload
    """What the paused attempt waits for: named items finishing, a human decision or an outside condition."""

    @property
    def state(self) -> work_models.AttemptState:
        return work_models.AttemptState.PAUSED

    def __post_init__(self) -> None:
        self._validate_common()


class BlockedAttemptContinuation(
    NonterminalAttemptContinuationBase,
    tag="blocked",
    tag_field="state",
    frozen=True,
    forbid_unknown_fields=True,
):
    unblocker: unblockers.UnblockerPayload
    """What the blocked attempt waits for: named items finishing, a human decision or an outside condition."""

    @property
    def state(self) -> work_models.AttemptState:
        return work_models.AttemptState.BLOCKED

    def __post_init__(self) -> None:
        self._validate_common()


type NonterminalAttemptContinuation = (
    ActiveAttemptContinuation | ReviewAttemptContinuation | PausedAttemptContinuation | BlockedAttemptContinuation
)
type AttemptContinuation = (
    TerminalAttemptContinuation
    | CancelledAttemptContinuation
    | SupersededAttemptContinuation
    | NonterminalAttemptContinuation
)


type NonterminalItemState = Literal[
    stored_state.StoredWorkItemState.ACTIVE,
    stored_state.StoredWorkItemState.PAUSED,
    stored_state.StoredWorkItemState.BLOCKED,
    stored_state.StoredWorkItemState.REVIEW,
]


@dataclass(frozen=True, slots=True)
class AttemptContextItemFacts:
    work_item_id: WorkItemId
    subject_revision: str
    state: NonterminalItemState
    current_definition_revision: int
    current_definition_digest: str
    route_facts: work_models.RouteFacts | None
    unsatisfied_dependencies: tuple[work_models.Dependency, ...]
    current_replacement_revision: int | None
    replacement_resolved: bool
    unblocker: work_models.Unblocker | None


@dataclass(frozen=True, slots=True)
class TerminalAttemptContextFacts:
    project_revision: int
    attempt_id: AttemptId
    work_item_id: WorkItemId
    item_state: stored_state.StoredWorkItemState


@dataclass(frozen=True, slots=True)
class AttemptAmendmentFacts:
    """Current approvals in recording order and review-relevant actions after the last approval."""

    current: tuple[stored_state.StoredAttemptAmendment, ...]
    later_review_kinds: tuple[decision_models.ActionKind, ...]
    unbound_resume_history_id: HistoryId | None


@dataclass(frozen=True, slots=True)
class NonterminalAttemptContextFacts:
    project_revision: int
    attempt_id: AttemptId
    subject_revision: str
    work_item_id: WorkItemId
    state: NonterminalAttemptState
    branch: str
    base_revision: str
    accepted_scope_revision: int
    accepted_scope_digest: str
    candidate_revision: str | None
    brief_artifact_ref_id: ArtifactRefId
    work_item: AttemptContextItemFacts
    brief_reference: artifacts.BriefArtifactRef
    pause_reason: str | None
    decision_batch: decision_batches.DecisionBatchView | None
    amendments: AttemptAmendmentFacts


type AttemptContextFacts = TerminalAttemptContextFacts | NonterminalAttemptContextFacts


@dataclass(frozen=True, slots=True)
class ReviewJobContextFacts:
    attempt: AttemptContextFacts
    candidate_snapshot: CandidateSnapshotContextFacts | None
    candidate_review_reference: stored_state.ArtifactReference | None
    checkpoint_receipt: stored_state.StoredTransitionReceipt | None
    checkpoint_package_reference: stored_state.ArtifactReference | None
    checkpoint_candidate_reference: stored_state.ArtifactReference | None
    correction_receipt: stored_state.StoredTransitionReceipt | None
    returned_candidate_snapshot: ReturnedCandidateSnapshotFacts | None


@dataclass(frozen=True, slots=True)
class CandidateSnapshotContextFacts:
    attempt_id: AttemptId
    work_item_id: WorkItemId
    state: work_models.AttemptState
    branch: str
    base_revision: str
    candidate_revision: str | None
    candidate_recorded_at: datetime | None
    receipt: stored_state.StoredTransitionReceipt
    reference: stored_state.ArtifactReference


@dataclass(frozen=True, slots=True)
class ReturnedCandidateContextFacts:
    correction_receipt: stored_state.StoredTransitionReceipt
    returned_candidate_snapshot: ReturnedCandidateSnapshotFacts | None


@dataclass(frozen=True, slots=True)
class ReturnedCandidateSnapshotFacts:
    """Selected historical submission evidence without current checkout qualification."""

    attempt_id: AttemptId
    work_item_id: WorkItemId
    receipt: stored_state.StoredTransitionReceipt
    reference: stored_state.ArtifactReference


@dataclass(frozen=True, slots=True)
class CompletionCheckpointFacts:
    receipt: stored_state.StoredTransitionReceipt
    package_reference: stored_state.ArtifactReference | None


@dataclass(frozen=True, slots=True)
class CompletionContextFacts:
    attempt: AttemptContextFacts
    checkpoints: tuple[CompletionCheckpointFacts, ...]
    continued_submission: ContinuedCompletionSubmission | None


@dataclass(frozen=True, slots=True)
class ContinuedCompletionSubmission:
    acceptance: stored_state.StoredTransitionReceipt
    snapshot: ReturnedCandidateSnapshotFacts
    ready_review: stored_state.ArtifactReference | None


@dataclass(frozen=True, slots=True)
class CompletionCandidateRequired:
    """Terminal completion needs the existing protected review candidate."""

    attempt_id: AttemptId


@dataclass(frozen=True, slots=True)
class CompletionRecoveryRequired:
    attempt_id: AttemptId
    reason: str


type ItemStatusSchema = Literal["pinboard-item-status/v7"]
type ItemStatusAuthority = Literal["sqlite-v17"]


type DamagedReceiptActionKind = Literal[
    decision_models.ActionKind.PAUSE,
    decision_models.ActionKind.REBIND_ATTEMPT,
    decision_models.ActionKind.RETURN_FOR_CORRECTION,
    decision_models.ActionKind.ACCEPT_REVIEW_AND_CONTINUE,
    decision_models.ActionKind.ACCEPT_CHECKPOINT,
]


class DamagedReceiptDiagnosis(Enum):
    """Where a damaged consumed receipt can be diagnosed without repair."""

    VALIDATION = "validation"
    HUMAN = "human"


@dataclass(frozen=True, slots=True)
class DamagedTransitionReceipt:
    """A consumed receipt whose columns decode but whose current-format outcome or input does not."""

    attempt_id: AttemptId
    history_id: HistoryId
    committed_at: datetime
    action_kind: DamagedReceiptActionKind
    defect: str


type RecordedPauseReason = str | DamagedTransitionReceipt | None


@dataclass(frozen=True, slots=True)
class ConsumedTransitionReceipt:
    """One selected transition-history row with its stored JSON text still undecoded."""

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
    input_json: str
    outcome_schema: str
    outcome_json: str
    committed_at: datetime


type ReviewActionKind = Literal[
    decision_models.ActionKind.SUBMIT_REVIEW,
    decision_models.ActionKind.REFRESH_BASE,
    decision_models.ActionKind.RETURN_FOR_CORRECTION,
    decision_models.ActionKind.ACCEPT_REVIEW_AND_CONTINUE,
    decision_models.ActionKind.ACCEPT_CHECKPOINT,
]


@dataclass(frozen=True, slots=True)
class ReviewEventFacts:
    """An attempt's latest review-relevant receipt, its review action, and whether a rebind followed it."""

    action_kind: ReviewActionKind
    receipt: ConsumedTransitionReceipt
    rebound_since: bool


@dataclass(frozen=True, slots=True)
class ItemStatusItemFacts:
    work_item_id: WorkItemId
    state: stored_state.StoredWorkItemState
    timing: work_models.Timing | None
    outcome_evidence: str | None
    next_action: str | None
    source: str | None
    notes: str | None
    queue_position: int | None
    subject_revision: int


@dataclass(frozen=True, slots=True)
class ItemStatusAttemptFacts:
    """The current attempt's row facts, including the identity its current accepted brief must match."""

    attempt_id: AttemptId
    item_id: WorkItemId
    state: work_models.AttemptState
    branch: str
    base_revision: str
    accepted_scope_revision: int
    accepted_scope_digest: str
    candidate_revision: str | None
    brief_reference: stored_state.ArtifactReference
    pause_reason: RecordedPauseReason
    review_event: ReviewEventFacts | None
    amendments: tuple[stored_state.StoredAttemptAmendment, ...]
    """The attempt's current approvals, in recording order."""


@dataclass(frozen=True, slots=True)
class ClosingAttemptFacts:
    attempt_id: AttemptId
    branch: str
    candidate_revision: str | None


@dataclass(frozen=True, slots=True)
class ItemClosureFacts:
    """Row columns of the receipt at a terminal item's subject revision."""

    action_kind: decision_models.ActionKind | released_receipt_compatibility.HistoricalActionKind
    committed_at: datetime
    closing_attempt: ClosingAttemptFacts | None


@dataclass(frozen=True, slots=True)
class ItemStatusLifecycleFacts:
    project_revision: int
    work_item: ItemStatusItemFacts
    definition_title: str | None
    attempts: tuple[ItemStatusAttemptFacts, ...]
    closure: ItemClosureFacts | None
    dependencies: tuple[DependencyStatus, ...]
    dependency_outcomes: tuple[tuple[work_models.Dependency, work_models.PrerequisiteOutcome], ...]


@dataclass(frozen=True, slots=True)
class ItemStatusFacts:
    project_revision: int
    work_item: ItemStatusItemFacts
    definition_title: str | None
    attempts: tuple[ItemStatusAttemptFacts, ...]
    closure: ItemClosureFacts | None
    preparation: PreparationAuthorityStatus | None
    dependencies: tuple[DependencyStatus, ...]
    dependency_outcomes: tuple[tuple[work_models.Dependency, work_models.PrerequisiteOutcome], ...]
    batches_by_attempt: dict[AttemptId, decision_batches.DecisionBatchView]
    proposals: tuple[stored_state.StoredProposal, ...]
    replacement: work_models.PlannedReplacement | None
    replacement_disposition: work_models.ReplacementDisposition | None
    unblocker: work_models.Unblocker | None


@dataclass(frozen=True, slots=True)
class ReadyCandidateReview:
    candidate_revision: str
    reference: stored_state.ArtifactReference


class ContinuingCurrentCheckpoint(
    msgspec.Struct, tag="continue", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    """The current accepted brief's checkpoint and its recorded remaining work, exactly as accepted."""

    checkpoint_id: str
    title: str
    remaining_work: str


class TerminalCurrentCheckpoint(
    msgspec.Struct, tag="terminal", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    """The current accepted brief's checkpoint, after which no further checkpoint is recorded."""

    checkpoint_id: str
    title: str


class UnreadableCurrentCheckpoint(
    msgspec.Struct, tag="unreadable", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    """The current accepted brief could not be read, decoded or matched to the attempt."""

    message: str


class FinalHumanStepsCurrentCheckpoint(
    msgspec.Struct, tag="final-human-steps", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    checkpoint_id: str
    title: str
    steps: tuple[work_brief_models.FinalHumanStep, ...]


type CurrentCheckpoint = (
    ContinuingCurrentCheckpoint
    | TerminalCurrentCheckpoint
    | FinalHumanStepsCurrentCheckpoint
    | UnreadableCurrentCheckpoint
)


class AttemptAmendmentView(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """One human-approved incidental repair recorded as part of the attempt's current contract."""

    history_id: int
    brief_artifact_ref_id: int
    """The brief reference in effect when the human's approval was recorded."""
    recorded_at: str
    amendment_class: work_models.AmendmentClass
    change: str
    reason: str
    human_decision: str
    """The human's exact authorizing words."""
    cleared_candidate: str | None
    """The reviewed candidate this amendment returned to active, if it was recorded while the attempt was in review."""


def amendment_view(value: stored_state.StoredAttemptAmendment) -> AttemptAmendmentView:
    amendment = value.amendment
    return AttemptAmendmentView(
        int(value.history_id),
        int(amendment.brief_artifact_ref_id),
        value.recorded_at.isoformat(),
        amendment.amendment_class,
        amendment.change,
        amendment.reason,
        amendment.human_decision,
        None if amendment.cleared_candidate is None else str(amendment.cleared_candidate),
    )


class ItemStatusAttempt(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    attempt_id: str
    state: work_models.AttemptState
    branch: str
    candidate_revision: str | None
    pause_reason: str | None
    """The reason recorded when the attempt was paused; null unless a recorded pause is current."""
    decision_batch: decision_batches.DecisionBatchView | None
    current_checkpoint: CurrentCheckpoint
    """The current accepted brief's checkpoint.

    Checkpoint acceptance keeps the brief, so this matches a checkpoint-accepted verdict's checkpoint until a rebind
    or revised-brief resume replaces the brief and this names the new, unaccepted checkpoint.
    """
    amendments: tuple[AttemptAmendmentView, ...]
    """The current approvals, which form the attempt's contract alongside the accepted brief."""


class IntakeContext(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Proposal-time next action and notes recorded at intake; original context, never the current plan."""

    label: Literal["original-context"]
    next_action: str | None
    notes: str | None


class NoReviewVerdict(msgspec.Struct, tag="none", tag_field="kind", frozen=True, forbid_unknown_fields=True):
    pass


class ReturnedForCorrectionVerdict(
    msgspec.Struct, tag="returned-for-correction", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    history_id: int
    reason: str | None
    rebound_since_return: bool
    """True when a rebind followed the return: the verdict is then history, not correction authority."""


class CandidateReviewArtifact(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    artifact_ref_id: int
    selector: str
    sha256: str
    size_bytes: int
    accepted_revision: int


class ReadyReviewVerdict(msgspec.Struct, tag="ready", tag_field="kind", frozen=True, forbid_unknown_fields=True):
    candidate_revision: str
    candidate_review: CandidateReviewArtifact


class AcceptedAndContinuedVerdict(
    msgspec.Struct, tag="accepted-and-continued", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    evidence: str | None


class CheckpointAcceptedVerdict(
    msgspec.Struct, tag="checkpoint-accepted", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    checkpoint: str | None


type ReviewVerdict = (
    NoReviewVerdict
    | ReturnedForCorrectionVerdict
    | ReadyReviewVerdict
    | AcceptedAndContinuedVerdict
    | CheckpointAcceptedVerdict
)


class ItemClosureAction(Enum):
    CONSOLIDATE = "consolidate"
    CANCEL = "cancel"
    COMPLETE = "complete"
    CLOSE = "close"
    MERGE_PROPOSAL = "merge-proposal"
    CLOSE_PR_REVIEW = "close-pr-review"


class ClosingAttempt(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    attempt_id: str
    branch: str
    candidate_revision: str | None


class ItemClosure(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """When and by which action a terminal item closed; never a claim that its change was integrated."""

    action: ItemClosureAction
    committed_at: str
    closing_attempt: ClosingAttempt | None


class PreparationStatusView(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    definition_revision: int
    definition_digest: str
    task_id: str
    host_id: str
    lease_id: str
    generation: int
    expires_at: str
    status: authority_models.PreparationLeaseStatus


class BoardPages(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Absolute paths of the two generated board projections under the selected work root.

    The paths name where the board is written, not proof that it has been written yet.
    """

    markdown: str
    html: str


class UnreviewedMergeReadiness(
    msgspec.Struct, tag="unreviewed", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    base_revision: str
    guidance: str


class ReadyReviewedMergeReadiness(
    msgspec.Struct, tag="ready-reviewed", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    candidate_revision: str
    base_revision: str
    guidance: str


type MergeReadiness = UnreviewedMergeReadiness | ReadyReviewedMergeReadiness


def unreviewed_merge_readiness(base_revision: str) -> UnreviewedMergeReadiness:
    return UnreviewedMergeReadiness(
        base_revision,
        "No current ready candidate review covers this branch head. Keep any PR draft; "
        "do not mark it ready or invite merge until an independent ready review covers "
        "the exact current head on the current target base.",
    )


def ready_reviewed_merge_readiness(
    candidate_revision: str,
    base_revision: str,
    disposition: work_brief_models.CheckpointDisposition,
) -> ReadyReviewedMergeReadiness:
    match disposition:
        case work_brief_models.ContinueCheckpointDisposition():
            guidance = (
                f"Independent ready review covers continuing checkpoint candidate {candidate_revision} on base "
                f"{base_revision}. This is an intermediate checkpoint with remaining work; do not invite landing "
                "or mark a PR ready yet. Advance to the next checkpoint step (accept-checkpoint / "
                "accept-review-and-continue) or state the next checkpoint step and any pending decision."
            )
        case work_brief_models.TerminalCheckpointDisposition() | work_brief_models.FinalHumanStepsDisposition():
            guidance = (
                f"Independent ready review covers candidate {candidate_revision} on base {base_revision}. "
                f"Closeout next step: verify the target branch has not moved past {base_revision} "
                f"(and any PR head matches {candidate_revision}); if the target moved, refresh onto current "
                "target and obtain a fresh review before marking a PR ready or inviting merge. Otherwise, report "
                "what changed, review coverage, and agreed work left (or none), recommend an available draft PR, "
                "and offer permitted direct merge."
            )
        case _ as unreachable:
            assert_never(unreachable)
    return ReadyReviewedMergeReadiness(candidate_revision, base_revision, guidance)


class ItemStatus(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: ItemStatusSchema
    authority: ItemStatusAuthority
    revision: str
    item_id: str
    label: str
    state: stored_state.StoredWorkItemState
    timing: work_models.Timing | None
    outcome_evidence: str | None
    source: str | None
    queue_position: int | None
    intake_context: IntakeContext
    attempts: tuple[ItemStatusAttempt, ...]
    review_verdict: ReviewVerdict
    merge_readiness: MergeReadiness | None
    closure: ItemClosure | None
    preparation: PreparationStatusView | None
    board: BoardPages
    dependencies: tuple[DependencyStatus, ...]
    dependency_reasons: tuple[DependencyReason, ...]
    proposal_origin: ProposalOrigin | None
    planned_replacement: PlannedReplacementWarning | None
    hold: unblockers.HoldStatus | None
    """While the item is paused or blocked: the plain hold sentence and what it structurally waits for."""


@dataclass(frozen=True, slots=True)
class BranchOwnerFacts:
    work_item_id: WorkItemId
    item_state: stored_state.StoredWorkItemState
    attempt_id: AttemptId
    attempt_state: work_models.AttemptState


@dataclass(frozen=True, slots=True)
class BranchOwnersFacts:
    project_revision: int
    owners: tuple[BranchOwnerFacts, ...]


class BranchOwner(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    item_id: str
    item_state: stored_state.StoredWorkItemState
    attempt_id: str
    attempt_state: Annotated[
        str, msgspec.Meta(pattern=r"\A(?:active|paused|blocked|review|done|cancelled|superseded)\z")
    ]


class BranchOwners(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-branch-owners/v1"]
    authority: ItemStatusAuthority
    revision: str
    branch: str
    owners: Annotated[tuple[BranchOwner, ...], msgspec.Meta(min_length=1)]


@dataclass(frozen=True, slots=True)
class IntegrationCheckpointFacts:
    """The current attempt's latest checkpoint-acceptance receipt and its linked package reference."""

    receipt: ConsumedTransitionReceipt
    package_reference: stored_state.ArtifactReference | None


@dataclass(frozen=True, slots=True)
class IntegrationLiveAttemptFacts:
    attempt_id: AttemptId
    candidate_revision: str | None
    candidate_snapshot: CandidateSnapshotContextFacts | None
    latest_checkpoint: IntegrationCheckpointFacts | None


@dataclass(frozen=True, slots=True)
class IntegrationClosingAttemptFacts:
    attempt_id: AttemptId
    candidate_revision: str | None
    candidate_snapshot: CandidateSnapshotContextFacts | None


@dataclass(frozen=True, slots=True)
class IntegrationFacts:
    """Keyed facts from which the item's reviewed candidate for an integration check is selected."""

    project_revision: int
    work_item_id: WorkItemId
    state: stored_state.StoredWorkItemState
    current_attempt: IntegrationLiveAttemptFacts | None
    closure_action: decision_models.ActionKind | released_receipt_compatibility.HistoricalActionKind | None
    closing_attempt: IntegrationClosingAttemptFacts | None


@dataclass(frozen=True, slots=True)
class ProtectedReviewSelection:
    snapshot: CandidateSnapshotContextFacts


@dataclass(frozen=True, slots=True)
class CheckpointSelection:
    attempt_id: AttemptId
    work_item_id: WorkItemId
    checkpoint: str
    candidate: str
    receipt: stored_state.StoredTransitionReceipt
    package_reference: stored_state.ArtifactReference


@dataclass(frozen=True, slots=True)
class CompletionSelection:
    snapshot: CandidateSnapshotContextFacts


type IntegrationSourceSelection = ProtectedReviewSelection | CheckpointSelection | CompletionSelection


class IntegrationUnavailableReason(DescribedCode):
    NO_REVIEWED_CANDIDATE = (
        "no-reviewed-candidate",
        "There is no reviewed candidate whose content can be compared with the target.",
    )
    CLOSURE_UNKNOWN = (
        "closure-unknown",
        "The terminal item's closing receipt is missing, so its closure outcome is unknown.",
    )
    CLOSED_WITHOUT_COMPLETION = (
        "closed-without-completion",
        "The item closed without a completion candidate to compare with the target.",
    )
    CHECKPOINT_WITHOUT_CANDIDATE_SNAPSHOT = (
        "checkpoint-without-candidate-snapshot",
        "The selected checkpoint lacks a complete candidate snapshot for content comparison.",
    )
    PRE_SNAPSHOT_CANDIDATE = (
        "pre-snapshot-candidate",
        "The retained candidate predates complete snapshot evidence required for comparison.",
    )


@dataclass(frozen=True, slots=True)
class IntegrationCandidateUnavailable:
    """No reviewed candidate with accepted snapshot bytes exists for the item's integration check."""

    work_item_id: WorkItemId
    state: stored_state.StoredWorkItemState
    attempt_id: AttemptId | None
    reason: IntegrationUnavailableReason


class IntegrationPresence(Enum):
    CONTENT_PRESENT = "content-present"
    CONTENT_NOT_PRESENT = "content-not-present"
    NO_CHANGE = "no-change"


class ProtectedReviewIntegrationSource(
    msgspec.Struct, tag="protected-review", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    attempt_id: str
    candidate_revision: str
    compared_from_revision: str


class AcceptedCheckpointIntegrationSource(
    msgspec.Struct, tag="accepted-checkpoint", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    attempt_id: str
    checkpoint: str
    candidate_revision: str
    compared_from_revision: str


class CompletionIntegrationSource(
    msgspec.Struct, tag="completion", tag_field="kind", frozen=True, forbid_unknown_fields=True
):
    attempt_id: str
    candidate_revision: str
    compared_from_revision: str


type IntegrationSource = (
    ProtectedReviewIntegrationSource | AcceptedCheckpointIntegrationSource | CompletionIntegrationSource
)


class ItemIntegration(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Whether one reviewed candidate's accepted diff is present in a caller-named target's current content.

    content-present means the recorded diff reverse-applies cleanly to the target commit's tree;
    content-not-present never proves that the change was not integrated.
    """

    schema: Literal["pinboard-item-integration/v1"]
    authority: ItemStatusAuthority
    revision: str
    item_id: str
    target: str
    target_revision: str
    source: IntegrationSource
    presence: IntegrationPresence


class ParallelSelection(Enum):
    ALL_SAFE = "all-safe"
    SELECTED = "selected"


class ParallelReasonCode(DescribedCode):
    ATTEMPT_OWNED = ("attempt-owned", "Another worker currently owns the item's attempt.")
    DEPENDENCY_UNSATISFIED = ("dependency-unsatisfied", "A required dependency is live or dropped.")
    STATE_NOT_LAUNCHABLE = ("state-not-launchable", "The item's current lifecycle state does not permit a new launch.")
    PREPARATION_OWNED = ("preparation-owned", "Another preparer currently owns this item's preparation.")


@dataclass(frozen=True, slots=True)
class ParallelSelectionInvalid:
    message: str


@dataclass(frozen=True, slots=True)
class ParallelPreparationFacts:
    status: authority_models.PreparationLeaseStatus
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class ParallelAttemptFacts:
    attempt_id: AttemptId
    state: NonterminalAttemptState
    authority_status: authority_models.AttemptLeaseStatus | None
    authority_expires_at: datetime | None


@dataclass(frozen=True, slots=True)
class ParallelPreviewItemFacts:
    work_item_id: WorkItemId
    label: str
    state: work_models.WorkState
    unsatisfied_dependencies: tuple[work_models.Dependency, ...]
    preparation: ParallelPreparationFacts | None
    attempt: ParallelAttemptFacts | None
    dependency_conditions: tuple[DependencyStatus, ...]


@dataclass(frozen=True, slots=True)
class ParallelPreviewFacts:
    project_revision: int
    items: tuple[ParallelPreviewItemFacts, ...]


class DependencyReason(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    item_id: str
    reason: str
    checkpoint: str | None
    checkpoint_accepted: bool

    @property
    def target(self) -> history.DependencyPayload:
        if self.checkpoint is None:
            return self.item_id
        return history.CheckpointDependencyPayload(self.item_id, self.checkpoint)


class DependencyStatus(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    target: history.DependencyPayload
    satisfied: bool
    checkpoint_accepted: bool


def dependency_label(value: history.DependencyPayload) -> str:
    if isinstance(value, str):
        return value
    return f"{value.item} checkpoint {value.checkpoint}"


class ProposalOrigin(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    source_task_id: str
    trigger: str
    relation_kind: work_models.ProposalRelationKind
    related_item: str | None
    why_it_matters: str
    disposition: work_models.ProposalDispositionKind | None
    disposition_reason: str | None


class PlannedReplacementWarning(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    relation_revision: int
    replacement_item_id: str
    replacement_cost: str
    temporarily_retained: bool


class OverviewItem(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    item_id: str
    label: str
    effect: str
    unlock: str
    state: work_models.WorkState
    position: int | None
    eligible: bool
    timing: str | None
    depends_on: tuple[history.DependencyPayload, ...]
    unsatisfied_dependencies: tuple[history.DependencyPayload, ...]
    dependency_reasons: tuple[DependencyReason, ...]
    proposal_origin: ProposalOrigin | None
    attempt_id: str | None
    next_action: str | None
    source: str | None
    notes: str | None
    planned_replacement: PlannedReplacementWarning | None
    preparation: PreparationStatusView | None
    hold: unblockers.HoldDescription | None
    """The plain hold sentence while the item is paused or blocked; none for work that is not held."""


@dataclass(frozen=True, slots=True)
class BoardAttemptRecords:
    """One open attempt's records selected for its board card, still undecoded.

    The brief reference names the attempt's current accepted brief. The latest receipt is the one that names the
    attempt's condition: the receipt committed at its subject revision, or, when that receipt recorded an amendment
    that left the attempt active, the receipt that amendment left in place; none when no receipt is recorded there.
    Amendments are every amendment recorded on the attempt, in recording order. Checkpoint acceptances are this attempt's
    checkpoint-acceptance/v2 receipts, newest first. The candidate snapshot reference is present only for a
    review-state attempt whose protected candidate has an accepted snapshot.
    """

    attempt_id: AttemptId
    item_id: WorkItemId
    state: NonterminalAttemptState
    branch: str
    base_revision: str
    accepted_scope_revision: int
    accepted_scope_digest: str
    candidate_revision: str | None
    brief_reference: stored_state.ArtifactReference
    latest_receipt: ConsumedTransitionReceipt | None
    checkpoint_acceptances: tuple[stored_state.StoredTransitionReceipt, ...]
    candidate_snapshot: stored_state.ArtifactReference | None
    decision_batch: decision_batches.DecisionBatchView | None
    amendments: tuple[stored_state.StoredAttemptAmendment, ...]


@dataclass(frozen=True, slots=True)
class BoardDefinitionHistory:
    """Every accepted definition revision of one live item, contiguous from revision 1 in ascending order."""

    item_id: WorkItemId
    revisions: tuple[stored_state.ItemDefinitionRevision, ...]


@dataclass(frozen=True, slots=True)
class BoardRecords:
    """Selected per-item records the board shows beyond the live portfolio."""

    attempts: tuple[BoardAttemptRecords, ...]
    definition_histories: tuple[BoardDefinitionHistory, ...]


@dataclass(frozen=True, slots=True)
class LiveBoardRecords:
    """The live portfolio, selected board records, and roadmap projection read in one SQLite transaction."""

    portfolio: LivePortfolioFacts
    records: BoardRecords
    roadmap: roadmap.Projection


@dataclass(frozen=True, slots=True)
class ReadyRecordAcceptance:
    """A valid ready review recorded for an attempt's current candidate and evidence, and when it was accepted."""

    accepted_at: datetime


@dataclass(frozen=True, slots=True)
class BoardAttemptFacts:
    """One open attempt's records with its decoded, identity-checked current brief and ready-review decision."""

    records: BoardAttemptRecords
    brief: work_brief_models.AcceptedBrief | work_brief_models.WorkBriefFailure
    ready_record: ReadyRecordAcceptance | None


@dataclass(frozen=True, slots=True)
class BoardHistoryFacts:
    """Decoded board facts that the live refresh and complete-state derivation project identically."""

    attempts: tuple[BoardAttemptFacts, ...]
    definition_histories: tuple[BoardDefinitionHistory, ...]


@dataclass(frozen=True, slots=True)
class ActivatedCondition:
    at: datetime


@dataclass(frozen=True, slots=True)
class ResumedCondition:
    at: datetime


@dataclass(frozen=True, slots=True)
class PausedCondition:
    at: datetime
    reason: str | None


@dataclass(frozen=True, slots=True)
class BlockedCondition:
    """A block receipt; a block released before named unblockers were required recorded no reason at the time."""

    at: datetime
    reason_recorded: bool


@dataclass(frozen=True, slots=True)
class ReboundCondition:
    at: datetime
    attempt_state: NonterminalAttemptState
    pause_reason: str | None
    """The pause reason a rebind carried forward; recorded only while the attempt stays paused."""


@dataclass(frozen=True, slots=True)
class SubmittedForReviewCondition:
    """A review submission with no valid ready review recorded for the current candidate and evidence."""

    at: datetime


@dataclass(frozen=True, slots=True)
class ReviewedReadyCondition:
    """A review submission whose current candidate and evidence have a valid recorded ready review."""

    submitted_at: datetime
    ready_at: datetime


@dataclass(frozen=True, slots=True)
class ReturnedCondition:
    """A return-for-correction/v1 receipt and its recorded reason."""

    at: datetime
    reason: str


@dataclass(frozen=True, slots=True)
class RetainedReturnedCondition:
    """A retained decision/v1 return whose transition-receipt/v1 outcome may carry a reason."""

    at: datetime
    reason: str | None


@dataclass(frozen=True, slots=True)
class AmendedFromReviewCondition:
    """An amendment that returned a reviewed attempt to active, shown until the attempt is submitted again."""

    at: datetime
    amendment_class: work_models.AmendmentClass
    change: str


@dataclass(frozen=True, slots=True)
class ContinuedCondition:
    """Review accepted with the attempt continuing, and the recorded acceptance evidence."""

    at: datetime
    evidence: str | None


@dataclass(frozen=True, slots=True)
class CheckpointAcceptedCondition:
    """A checkpoint-acceptance/v2 receipt."""

    at: datetime
    checkpoint: str
    evidence: str


@dataclass(frozen=True, slots=True)
class RetainedCheckpointAcceptedCondition:
    """A retained transition-receipt/v1 checkpoint acceptance with whatever facts its outcome recorded."""

    at: datetime
    checkpoint: str | None
    evidence: str | None


@dataclass(frozen=True, slots=True)
class RecordedActionCondition:
    """A receipt at the attempt's subject revision whose action carries no attempt condition, named as recorded."""

    at: datetime
    action_kind: decision_models.ActionKind | released_receipt_compatibility.HistoricalActionKind


@dataclass(frozen=True, slots=True)
class UnreadableCondition:
    """A current-format latest receipt whose outcome or input does not decode."""

    history_id: HistoryId
    at: datetime
    defect: str


@dataclass(frozen=True, slots=True)
class NoReceiptCondition:
    """No receipt is recorded at the attempt's subject revision."""


type BoardCondition = (
    ActivatedCondition
    | ResumedCondition
    | PausedCondition
    | BlockedCondition
    | ReboundCondition
    | SubmittedForReviewCondition
    | ReviewedReadyCondition
    | ReturnedCondition
    | RetainedReturnedCondition
    | AmendedFromReviewCondition
    | ContinuedCondition
    | CheckpointAcceptedCondition
    | RetainedCheckpointAcceptedCondition
    | RecordedActionCondition
    | UnreadableCondition
    | NoReceiptCondition
)


@dataclass(frozen=True, slots=True)
class RecordedRemainingWork:
    """The current brief's continue disposition text, exactly as recorded."""

    text: str


@dataclass(frozen=True, slots=True)
class FinalCheckpoint:
    """The current brief's terminal disposition: no further checkpoint is recorded."""


@dataclass(frozen=True, slots=True)
class BoardCheckpoint:
    """The current accepted brief's checkpoint and the acceptance of that brief artifact revision."""

    checkpoint_id: str
    title: str
    brief_revision: int
    brief_accepted_at: datetime
    remaining_work: RecordedRemainingWork | FinalCheckpoint | work_brief_models.FinalHumanStepsDisposition


@dataclass(frozen=True, slots=True)
class UnreadableBrief:
    """The attempt's current brief could not be read, decoded or matched to the attempt."""

    attempt_id: AttemptId
    message: str


@dataclass(frozen=True, slots=True)
class BoardMilestone:
    """One recorded checkpoint acceptance; acceptance is not integration into a target branch."""

    history_id: HistoryId
    accepted_at: datetime
    checkpoint_id: str
    evidence: str


@dataclass(frozen=True, slots=True)
class UnreadableMilestone:
    history_id: HistoryId
    committed_at: datetime
    defect: str


@dataclass(frozen=True, slots=True)
class BoardAttemptProgress:
    """Where an open attempt stands, from its current brief, latest receipt and checkpoint acceptances."""

    checkpoint: BoardCheckpoint | UnreadableBrief
    condition: BoardCondition
    milestones: tuple[BoardMilestone | UnreadableMilestone, ...]
    decision_batch: decision_batches.DecisionBatchView | None


class DefinitionTextField(Enum):
    TITLE = "title"
    OBJECTIVE = "objective"
    HYPOTHESIS = "hypothesis"
    EFFECT = "effect"
    UNLOCK = "unlock"
    CHECKOUT_POLICY = "checkout_policy"


class DefinitionListField(Enum):
    SCOPE = "scope"
    NON_SCOPE = "non_scope"
    ACCEPTANCE_CRITERIA = "acceptance_criteria"
    EVIDENCE = "evidence"
    DEPENDENCIES = "dependencies"
    CHECKPOINTS = "checkpoints"


@dataclass(frozen=True, slots=True)
class TextFieldChange:
    """A text field whose stored value differs; None is a field the earlier or later schema does not have."""

    field: DefinitionTextField
    before: str | None
    after: str | None


@dataclass(frozen=True, slots=True)
class ListFieldChange:
    field: DefinitionListField
    added: tuple[str, ...]
    removed: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ObligationChange:
    """One obligation identity whose statement or deferral policy differs between consecutive revisions."""

    before: work_models.DefinitionObligation
    after: work_models.DefinitionObligation


@dataclass(frozen=True, slots=True)
class ScopeRevisionChanges:
    """Mechanical differences from the previous stored definition; an edited list entry is a removal and an addition."""

    texts: tuple[TextFieldChange, ...]
    lists: tuple[ListFieldChange, ...]
    obligations_added: tuple[work_models.DefinitionObligation, ...]
    obligations_removed: tuple[work_models.DefinitionObligation, ...]
    obligations_changed: tuple[ObligationChange, ...]


@dataclass(frozen=True, slots=True)
class OriginalScope:
    """Definition revision 1, the scope accepted when the item was saved."""


@dataclass(frozen=True, slots=True)
class BoardScopeRevision:
    revision: int
    accepted_at: datetime
    reason: str
    changes: ScopeRevisionChanges | OriginalScope


@dataclass(frozen=True, slots=True)
class BoardItem:
    """One live item with the time its stored record last changed and its selected history.

    ``attempt`` is absent when the item has no open attempt. Scope revisions run oldest first and end at
    ``definition``, the current accepted definition.
    """

    overview: OverviewItem
    updated_at: datetime
    attempt: BoardAttemptProgress | None
    scope_revisions: tuple[BoardScopeRevision, ...]
    definition: DefinitionView


@dataclass(frozen=True, slots=True)
class BoardPortfolio:
    """Live items in saved order, as the board projections render them."""

    items: tuple[BoardItem, ...]

    @property
    def updated_at(self) -> datetime | None:
        """The latest record-change time among the live items shown; none for a board without live items."""

        return max((item.updated_at for item in self.items), default=None)


@dataclass(frozen=True, slots=True)
class BoardSnapshot:
    """Consistent board portfolio and roadmap projection read from one SQLite snapshot."""

    board: BoardPortfolio
    roadmap: roadmap.Projection


class DiscoveryItem(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    item_id: str
    state: work_models.WorkState
    position: Annotated[int, msgspec.Meta(ge=1)]
    label: Annotated[str, msgspec.Meta(max_length=160)]
    attempt_id: str | None
    dependency_count: Annotated[int, msgspec.Meta(ge=0)]
    unsatisfied_dependency_count: Annotated[int, msgspec.Meta(ge=0)]
    resume_needed: bool


class DiscoveryNextUnstarted(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    item_id: str


@dataclass(frozen=True, slots=True)
class DiscoveryFacts:
    revision: str
    items: tuple[DiscoveryItem, ...]
    next_unstarted: DiscoveryNextUnstarted | None
    total_items: int
    initiative_count: int
    unassigned_count: int
    off_roadmap_count: int


class OverviewCursor(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    revision: Annotated[str, msgspec.Meta(min_length=1)]
    after_position: Annotated[int, msgspec.Meta(ge=1)]
    work_root: str


class DiscoveryPage(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-overview/v10"]
    authority: Literal["sqlite-v17"]
    revision: str
    items: Annotated[tuple[DiscoveryItem, ...], msgspec.Meta(max_length=25)]
    total_items: Annotated[int, msgspec.Meta(ge=0)]
    initiative_count: Annotated[int, msgspec.Meta(ge=0)]
    unassigned_count: Annotated[int, msgspec.Meta(ge=0)]
    off_roadmap_count: Annotated[int, msgspec.Meta(ge=0)]
    next_unstarted: DiscoveryNextUnstarted | None
    continuation: OverviewCursor | None
    max_items: Annotated[int, msgspec.Meta(ge=1, le=25)]
    max_bytes: Literal[8000]
    detail: Literal["summaries-use-item-status-and-item-definition-for-full-facts"]
    board: BoardPages


@dataclass(frozen=True, slots=True)
class ParallelReason:
    code: ParallelReasonCode
    message: str


@dataclass(frozen=True, slots=True)
class LaunchableParallelItem:
    item_id: str
    label: str
    state: work_models.WorkState
    attempt_id: str | None
    dependency_conditions: tuple[DependencyStatus, ...]


@dataclass(frozen=True, slots=True)
class ExcludedParallelItem:
    item_id: str
    label: str
    state: work_models.WorkState
    attempt_id: str | None
    dependency_conditions: tuple[DependencyStatus, ...]
    reasons: tuple[ParallelReason, ...]


type ParallelItem = LaunchableParallelItem | ExcludedParallelItem


@dataclass(frozen=True, slots=True)
class ParallelPreview:
    schema: str
    revision: str
    selection: ParallelSelection
    safe: bool
    items: tuple[ParallelItem, ...]


class ParallelItemView(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    item_id: str
    label: str
    state: str
    attempt_id: str | None
    outcome: Literal["launchable", "excluded"]
    reasons: tuple[ParallelReason, ...]
    dependency_conditions: tuple[DependencyStatus, ...]


class ParallelPreviewView(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-parallel-preview/v1"]
    revision: str
    selection: Literal["selected", "all-safe"]
    safe: bool
    launchable: tuple[ParallelItemView, ...]
    excluded: tuple[ParallelItemView, ...]


type DefinitionView = history.DefinitionPayload | definition_compatibility.HistoricalDefinitionV1


def project_definition(definition: stored_state.StoredDefinition) -> DefinitionView:
    """Project a stored definition, validated where it entered, through its canonical boundary shape."""
    match definition:
        case definition_compatibility.HistoricalDefinitionV1():
            return definition
        case work_models.WorkItemDefinition():
            return history.accepted_definition_payload(definition)
        case _ as unreachable:
            assert_never(unreachable)


class ItemDefinition(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-item-definition/v1"]
    authority: Literal["sqlite-v17"]
    project_revision: int
    item_id: str
    item_subject_revision: int
    definition_revision: int
    definition_digest: str
    definition: DefinitionView


class ItemDefinitionHistoryRow(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    revision: int
    digest: str
    definition: DefinitionView
    reason: str
    source_task: str
    timestamp: str
    before_digest: str | None
    after_digest: str
    committed_project_revision: int


class ItemDefinitionHistory(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    schema: Literal["pinboard-item-definition-history/v1"]
    authority: Literal["sqlite-v17"]
    project_revision: int
    item_id: str
    revisions: tuple[ItemDefinitionHistoryRow, ...]
    next_before_revision: int | None


@dataclass(frozen=True, slots=True)
class ItemDefinitionFacts:
    project_revision: int
    item_subject_revision: int | None
    definition: stored_state.ItemDefinitionRevision | None


@dataclass(frozen=True, slots=True)
class ItemDefinitionHistoryFacts:
    project_revision: int
    item_exists: bool
    revisions: tuple[stored_state.ItemDefinitionRevision, ...]
