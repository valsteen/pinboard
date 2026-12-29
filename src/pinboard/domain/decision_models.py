from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Literal, assert_never

from pinboard.domain import work_models
from pinboard.domain.definition_decisions import DefinitionRevisionDecision
from pinboard.domain.identifiers import (
    ActionId,
    ArtifactRefId,
    AttemptId,
    CandidateId,
    CheckpointId,
    LeaseId,
    LedgerId,
    ProposalId,
    SubjectId,
    WorkItemId,
)


class AuthorizationKind(Enum):
    PROJECT = "project"
    ATTEMPT = "attempt"
    PREPARATION = "preparation"


class Role(Enum):
    PROJECT = "project"
    WORKER = "worker"
    OBSERVER = "observer"
    PREPARER = "preparer"


type MutationRole = Literal[Role.PROJECT, Role.WORKER, Role.PREPARER]
type LeasedRole = Literal[Role.WORKER, Role.PREPARER]


class LifecycleEffect(Enum):
    NO_LIFECYCLE_CHANGE = "advisory"
    CHANGES_LIFECYCLE = "mutating"


class ActionSubjectKind(Enum):
    ATTEMPT = "attempt"
    ITEM = "item"
    LEDGER = "ledger"
    PROPOSAL = "proposal"


class ActionLifecyclePrecondition(Enum):
    SELECTED_PROJECT_ROOT = "selected-project-root"
    ACTIVE_ATTEMPT = "active-attempt"
    ACTIVE_ATTEMPT_CURRENT_SCOPE = "active-attempt-current-scope"
    ACTIVE_PAUSED_OR_READY_REVIEWED_ATTEMPT = "active-paused-or-ready-reviewed-attempt"
    ACTIVE_OR_PAUSED_ATTEMPT_CURRENT_SCOPE = "active-or-paused-attempt-current-scope"
    ACTIVE_OR_REVIEW_ATTEMPT = "active-or-review-attempt"
    ACTIVE_OR_REVIEW_ATTEMPT_CURRENT_SCOPE = "active-or-review-attempt-current-scope"
    COMPLETABLE_REVIEWED_ATTEMPT = "completable-reviewed-attempt"
    CLOSABLE_ITEM = "closable-item"
    NONTERMINAL_ITEM = "nonterminal-item"
    PAUSED_OR_BLOCKED_ITEM_WITHOUT_LIVE_DEPENDENCIES = "paused-or-blocked-item-without-live-dependencies"
    READY_ITEM = "ready-item"
    REVIEW_ATTEMPT = "review-attempt"
    VALID_LEDGER = "valid-ledger"
    UNSTARTED_PROPOSAL = "unstarted-proposal"


@dataclass(frozen=True, slots=True)
class ActionSemantics:
    use_case: str
    lifecycle_effect: LifecycleEffect
    permitted_roles: tuple[Role, ...]
    subject_kind: ActionSubjectKind
    lifecycle_precondition: ActionLifecyclePrecondition
    practical_result: str
    requires_recorded_route: bool


class ActionKind(Enum):
    PREVIEW_PARALLEL = "preview-parallel"
    ORDER = "order"
    INSPECT_INITIATIVE = "inspect-initiative"
    REVIEW_CANDIDATE = "review-candidate"
    CREATE_PROPOSAL = "create-proposal"
    PREPARE = "prepare"
    START_PR_REVIEW = "start-pr-review"
    REVIEW_PR_BRIEF = "review-pr-brief"
    OBSERVE_PR_HEAD = "observe-pr-head"
    RECORD_PR_ROUND = "record-pr-round"
    CLOSE_PR_REVIEW = "close-pr-review"
    ACCEPT_CHECKPOINT = "accept-checkpoint"
    ACCEPT_REVIEW_AND_CONTINUE = "accept-review-and-continue"
    ACTIVATE = "activate"
    BLOCK = "block"
    BLOCK_ITEM = "block-item"
    COMPLETE = "complete"
    CANCEL = "cancel"
    CONSOLIDATE = "consolidate"
    CLOSE = "close"
    CONTINUE = "continue"
    DISPATCH = "dispatch"
    INSPECT = "inspect"
    MERGE_PROPOSAL = "merge-proposal"
    PAUSE = "pause"
    REJECT_PROPOSAL = "reject-proposal"
    RECORD_AMENDMENT = "record-amendment"
    RECORD_REPLACEMENT = "record-replacement"
    REBIND_ATTEMPT = "rebind-attempt"
    REFRESH_BASE = "refresh-base"
    REPORT_BLOCKER = "report-blocker"
    RESUME = "resume"
    RETURN_FOR_CORRECTION = "return-for-correction"
    RETAIN_TEMPORARILY = "retain-temporarily"
    REVISE_ITEM = "revise-item"
    SUBMIT_REVIEW = "submit-review"


def action_semantics(kind: ActionKind) -> ActionSemantics:  # noqa: C901, PLR0912
    match kind:
        case ActionKind.PREVIEW_PARALLEL:
            return ActionSemantics(
                "Compare explicitly selected work for a requested parallel run.",
                LifecycleEffect.NO_LIFECYCLE_CHANGE,
                (Role.PROJECT,),
                ActionSubjectKind.LEDGER,
                ActionLifecyclePrecondition.VALID_LEDGER,
                "Return the applicable instructions without performing or authorizing their effects.",
                requires_recorded_route=False,
            )
        case ActionKind.ORDER:
            return ActionSemantics(
                "Read the procedure for an explicitly requested priority change.",
                LifecycleEffect.NO_LIFECYCLE_CHANGE,
                (Role.PROJECT,),
                ActionSubjectKind.LEDGER,
                ActionLifecyclePrecondition.VALID_LEDGER,
                "Return the applicable instructions without performing or authorizing their effects.",
                requires_recorded_route=False,
            )
        case ActionKind.INSPECT_INITIATIVE:
            return ActionSemantics(
                "Read the procedure for an explicit initiative or roadmap request.",
                LifecycleEffect.NO_LIFECYCLE_CHANGE,
                (Role.PROJECT,),
                ActionSubjectKind.LEDGER,
                ActionLifecyclePrecondition.VALID_LEDGER,
                "Return the applicable instructions without performing or authorizing their effects.",
                requires_recorded_route=False,
            )
        case ActionKind.REVIEW_CANDIDATE:
            return ActionSemantics(
                "Read the procedure for commissioning a separate current-candidate review.",
                LifecycleEffect.NO_LIFECYCLE_CHANGE,
                (Role.PROJECT,),
                ActionSubjectKind.ATTEMPT,
                ActionLifecyclePrecondition.REVIEW_ATTEMPT,
                "Return the applicable instructions without performing or authorizing their effects.",
                requires_recorded_route=True,
            )
        case ActionKind.CREATE_PROPOSAL:
            return ActionSemantics(
                "Read the intake procedure before constructing one explicitly requested proposal.",
                LifecycleEffect.NO_LIFECYCLE_CHANGE,
                (Role.PROJECT,),
                ActionSubjectKind.LEDGER,
                ActionLifecyclePrecondition.SELECTED_PROJECT_ROOT,
                "Return intake instructions only; creation, human scope and attributed calls remain separate.",
                requires_recorded_route=False,
            )
        case ActionKind.PREPARE:
            return ActionSemantics(
                "Read the current preparation procedure before acquiring authority or changing the checkout.",
                LifecycleEffect.NO_LIFECYCLE_CHANGE,
                (Role.PROJECT,),
                ActionSubjectKind.ITEM,
                ActionLifecyclePrecondition.READY_ITEM,
                "Return instructions only; preparation, activation and runtime permissions remain separate.",
                requires_recorded_route=True,
            )
        case ActionKind.CONSOLIDATE:
            return ActionSemantics(
                "Consolidate selected live items after separate human confirmation.",
                LifecycleEffect.CHANGES_LIFECYCLE,
                (Role.PROJECT,),
                ActionSubjectKind.ITEM,
                ActionLifecyclePrecondition.VALID_LEDGER,
                "Carry work and waits into a campaign atomically and end the sources as superseded.",
                requires_recorded_route=False,
            )
        case ActionKind.CANCEL:
            return ActionSemantics(
                "Cancel a live commitment after separate exact-item human confirmation.",
                LifecycleEffect.CHANGES_LIFECYCLE,
                (Role.PROJECT,),
                ActionSubjectKind.ITEM,
                ActionLifecyclePrecondition.NONTERMINAL_ITEM,
                "Drop the commitment while retaining history and unsatisfied dependency obligations.",
                requires_recorded_route=False,
            )
        case ActionKind.START_PR_REVIEW:
            return ActionSemantics(
                "Record the brief that starts a human-owned PR review.",
                LifecycleEffect.CHANGES_LIFECYCLE,
                (Role.PROJECT,),
                ActionSubjectKind.ITEM,
                ActionLifecyclePrecondition.READY_ITEM,
                "Begin review without an implementation attempt or worker authority.",
                requires_recorded_route=True,
            )
        case ActionKind.REVIEW_PR_BRIEF:
            return ActionSemantics(
                "Independently check one exact human-owned PR review brief.",
                LifecycleEffect.CHANGES_LIFECYCLE,
                (Role.PROJECT,),
                ActionSubjectKind.ITEM,
                ActionLifecyclePrecondition.NONTERMINAL_ITEM,
                "Record a separate review before a PR review round can begin.",
                requires_recorded_route=True,
            )
        case ActionKind.RECORD_PR_ROUND:
            return ActionSemantics(
                "Record one exact observed PR head and its findings.",
                LifecycleEffect.CHANGES_LIFECYCLE,
                (Role.PROJECT,),
                ActionSubjectKind.ITEM,
                ActionLifecyclePrecondition.NONTERMINAL_ITEM,
                "Append a review round while retaining earlier rounds.",
                requires_recorded_route=True,
            )
        case ActionKind.OBSERVE_PR_HEAD:
            return ActionSemantics(
                "Record a harness-observed PR head without reviewing it.",
                LifecycleEffect.CHANGES_LIFECYCLE,
                (Role.PROJECT,),
                ActionSubjectKind.ITEM,
                ActionLifecyclePrecondition.NONTERMINAL_ITEM,
                "Make an unreviewed newer head visible until another round or human-directed close.",
                requires_recorded_route=True,
            )
        case ActionKind.CLOSE_PR_REVIEW:
            return ActionSemantics(
                "Close a human-owned PR review at the human's direction.",
                LifecycleEffect.CHANGES_LIFECYCLE,
                (Role.PROJECT,),
                ActionSubjectKind.ITEM,
                ActionLifecyclePrecondition.NONTERMINAL_ITEM,
                "Preserve final dispositions and the last reviewed head.",
                requires_recorded_route=False,
            )
        case ActionKind.ACCEPT_CHECKPOINT:
            return ActionSemantics(
                "Accept one independently reviewed checkpoint without completing its item.",
                LifecycleEffect.CHANGES_LIFECYCLE,
                (Role.PROJECT,),
                ActionSubjectKind.ATTEMPT,
                ActionLifecyclePrecondition.REVIEW_ATTEMPT,
                "Archive the checkpoint evidence and fence the worker. Rebind the active attempt to the next checkpoint.",
                requires_recorded_route=True,
            )
        case ActionKind.ACCEPT_REVIEW_AND_CONTINUE:
            return ActionSemantics(
                "Accept a reviewed candidate while other accepted work remains in the same attempt.",
                LifecycleEffect.CHANGES_LIFECYCLE,
                (Role.PROJECT,),
                ActionSubjectKind.ATTEMPT,
                ActionLifecyclePrecondition.REVIEW_ATTEMPT,
                "Record the accepted review, return the attempt to active, and fence its prior worker authority so remaining accepted work can proceed.",
                requires_recorded_route=True,
            )
        case ActionKind.ACTIVATE:
            return ActionSemantics(
                "Start one ready item from an accepted brief.",
                LifecycleEffect.CHANGES_LIFECYCLE,
                (Role.PREPARER,),
                ActionSubjectKind.ITEM,
                ActionLifecyclePrecondition.READY_ITEM,
                "Create and activate the item's attempt.",
                requires_recorded_route=True,
            )
        case ActionKind.REPORT_BLOCKER:
            return ActionSemantics(
                "Preserve blocker evidence for the project.",
                LifecycleEffect.NO_LIFECYCLE_CHANGE,
                (Role.WORKER,),
                ActionSubjectKind.ATTEMPT,
                ActionLifecyclePrecondition.ACTIVE_ATTEMPT,
                "Prepare a blocker report without changing shared lifecycle state.",
                requires_recorded_route=False,
            )
        case ActionKind.BLOCK:
            return ActionSemantics(
                "Hold an active attempt until named accepted dependencies finish, a human answers a question, "
                "or a stated outside condition becomes true.",
                LifecycleEffect.CHANGES_LIFECYCLE,
                (Role.PROJECT,),
                ActionSubjectKind.ATTEMPT,
                ActionLifecyclePrecondition.ACTIVE_ATTEMPT,
                "Move the item and attempt to blocked and record exactly one unblocker without changing accepted "
                "dependencies.",
                requires_recorded_route=False,
            )
        case ActionKind.BLOCK_ITEM:
            return ActionSemantics(
                "Hold unstarted work until named accepted dependencies finish, a human answers a question, "
                "or a stated outside condition becomes true; setting work aside uses an outside condition.",
                LifecycleEffect.CHANGES_LIFECYCLE,
                (Role.PROJECT,),
                ActionSubjectKind.ITEM,
                ActionLifecyclePrecondition.READY_ITEM,
                "Move the item to blocked and record exactly one unblocker without changing accepted dependencies "
                "or creating an attempt.",
                requires_recorded_route=False,
            )
        case ActionKind.COMPLETE:
            return ActionSemantics(
                "Complete an attempt with commissioned review and any required accounting when no authorized external effect remains.",
                LifecycleEffect.CHANGES_LIFECYCLE,
                (Role.PROJECT,),
                ActionSubjectKind.ATTEMPT,
                ActionLifecyclePrecondition.COMPLETABLE_REVIEWED_ATTEMPT,
                "Record terminal completion and remove the item from live work. No later repository effect may remain.",
                requires_recorded_route=True,
            )
        case ActionKind.CLOSE:
            return ActionSemantics(
                "Record the human's explicit decision to close unstarted work as done or absorbed work as superseded.",
                LifecycleEffect.CHANGES_LIFECYCLE,
                (Role.PROJECT,),
                ActionSubjectKind.ITEM,
                ActionLifecyclePrecondition.CLOSABLE_ITEM,
                "Apply only through the dedicated human-confirmed close route, not the general lifecycle transition, "
                "carrying the human's decision in their own words; remove the item from live work as done or "
                "superseded, closing any preserved paused or blocked attempt without claiming completion.",
                requires_recorded_route=False,
            )
        case ActionKind.CONTINUE:
            return ActionSemantics(
                "Continue work already active in an accepted attempt.",
                LifecycleEffect.NO_LIFECYCLE_CHANGE,
                (Role.PROJECT, Role.WORKER),
                ActionSubjectKind.ATTEMPT,
                ActionLifecyclePrecondition.ACTIVE_ATTEMPT,
                "Continue the attempt without changing shared lifecycle state.",
                requires_recorded_route=True,
            )
        case ActionKind.DISPATCH:
            return ActionSemantics(
                "Prepare or verify a worker launch for an active attempt.",
                LifecycleEffect.NO_LIFECYCLE_CHANGE,
                (Role.PROJECT,),
                ActionSubjectKind.ATTEMPT,
                ActionLifecyclePrecondition.ACTIVE_ATTEMPT_CURRENT_SCOPE,
                "Produce a canonical worker launch without changing lifecycle state.",
                requires_recorded_route=True,
            )
        case ActionKind.INSPECT:
            return ActionSemantics(
                "Inspect current work without taking authority.",
                LifecycleEffect.NO_LIFECYCLE_CHANGE,
                (Role.OBSERVER,),
                ActionSubjectKind.LEDGER,
                ActionLifecyclePrecondition.VALID_LEDGER,
                "Return current ledger facts without changing shared state.",
                requires_recorded_route=False,
            )
        case ActionKind.MERGE_PROPOSAL:
            return ActionSemantics(
                "Merge an unstarted proposal into an existing work identity.",
                LifecycleEffect.CHANGES_LIFECYCLE,
                (Role.PROJECT,),
                ActionSubjectKind.PROPOSAL,
                ActionLifecyclePrecondition.UNSTARTED_PROPOSAL,
                "Record merged disposition and supersede its same-identity unstarted item for the existing target.",
                requires_recorded_route=False,
            )
        case ActionKind.PAUSE:
            return ActionSemantics(
                "Preserve an active or review attempt with a reason and what it waits for, or with a decision batch "
                "that waits for a human decision.",
                LifecycleEffect.CHANGES_LIFECYCLE,
                (Role.PROJECT, Role.WORKER),
                ActionSubjectKind.ATTEMPT,
                ActionLifecyclePrecondition.ACTIVE_OR_REVIEW_ATTEMPT,
                "Move the item and attempt to paused with exactly one unblocker for later resume, preserving a "
                "protected candidate when paused from review.",
                requires_recorded_route=False,
            )
        case ActionKind.REJECT_PROPOSAL:
            return ActionSemantics(
                "Reject an unstarted proposal.",
                LifecycleEffect.CHANGES_LIFECYCLE,
                (Role.PROJECT,),
                ActionSubjectKind.PROPOSAL,
                ActionLifecyclePrecondition.UNSTARTED_PROPOSAL,
                "Record rejected disposition and drop its same-identity unstarted item from live work.",
                requires_recorded_route=False,
            )
        case ActionKind.RECORD_AMENDMENT:
            return ActionSemantics(
                "Record a human-approved incidental repair as an amendment to a live attempt's contract.",
                LifecycleEffect.CHANGES_LIFECYCLE,
                (Role.PROJECT,),
                ActionSubjectKind.ATTEMPT,
                ActionLifecyclePrecondition.ACTIVE_OR_REVIEW_ATTEMPT_CURRENT_SCOPE,
                "Add the amendment to the attempt's current contract without revising the definition, brief or "
                "lineage; an attempt in review returns to active with its prior worker authority fenced.",
                requires_recorded_route=True,
            )
        case ActionKind.RECORD_REPLACEMENT:
            return ActionSemantics(
                "Record or withdraw one explicit planned replacement.",
                LifecycleEffect.NO_LIFECYCLE_CHANGE,
                (Role.PROJECT,),
                ActionSubjectKind.ITEM,
                ActionLifecyclePrecondition.NONTERMINAL_ITEM,
                "Advance the exact replacement relation without changing work or attempt lifecycle state.",
                requires_recorded_route=False,
            )
        case ActionKind.REBIND_ATTEMPT:
            return ActionSemantics(
                "Accept current scope and correct an active or paused attempt's Git lineage without restarting it, "
                "sync a ready-reviewed candidate onto a moved base, or clear a superseded protected candidate after a "
                "definition revision.",
                LifecycleEffect.CHANGES_LIFECYCLE,
                (Role.PROJECT,),
                ActionSubjectKind.ATTEMPT,
                ActionLifecyclePrecondition.ACTIVE_PAUSED_OR_READY_REVIEWED_ATTEMPT,
                "Replace the accepted scope, branch, base revision, and brief while preserving an active or paused "
                "state; a base sync or stale-definition rebind from review moves to active and clears its protected "
                "candidate without recording a correction return; a stale-definition rebind from paused clears a "
                "superseded protected candidate when no decision batch is pending and keeps the item paused with its "
                "unblocker; fences prior worker authority when present and leaves absent worker authority absent until "
                "normal acquisition.",
                requires_recorded_route=True,
            )
        case ActionKind.REFRESH_BASE:
            return ActionSemantics(
                "Refresh a ready-reviewed review-state attempt onto a newer ancestor-descendant base with a clean "
                "commit candidate.",
                LifecycleEffect.CHANGES_LIFECYCLE,
                (Role.PROJECT,),
                ActionSubjectKind.ATTEMPT,
                ActionLifecyclePrecondition.REVIEW_ATTEMPT,
                "Publish the base-refreshed brief and new candidate snapshot, update base revision, brief reference "
                "and protected candidate while remaining in review, fence prior worker authority, and invalidate "
                "prior ready coverage.",
                requires_recorded_route=True,
            )
        case ActionKind.RESUME:
            return ActionSemantics(
                "Restore paused or blocked work once what it waits for is resolved and its dependencies are clear.",
                LifecycleEffect.CHANGES_LIFECYCLE,
                (Role.PROJECT,),
                ActionSubjectKind.ITEM,
                ActionLifecyclePrecondition.PAUSED_OR_BLOCKED_ITEM_WITHOUT_LIVE_DEPENDENCIES,
                "Return paused work to review when the paused attempt holds a protected candidate, active when "
                "another attempt exists, otherwise ready.",
                requires_recorded_route=True,
            )
        case ActionKind.RETURN_FOR_CORRECTION:
            return ActionSemantics(
                "Return a reviewed attempt for correction.",
                LifecycleEffect.CHANGES_LIFECYCLE,
                (Role.PROJECT,),
                ActionSubjectKind.ATTEMPT,
                ActionLifecyclePrecondition.REVIEW_ATTEMPT,
                "Return the same attempt to active and fence its prior worker authority.",
                requires_recorded_route=True,
            )
        case ActionKind.RETAIN_TEMPORARILY:
            return ActionSemantics(
                "Accept the cost of temporarily continuing work under its current planned replacement.",
                LifecycleEffect.NO_LIFECYCLE_CHANGE,
                (Role.PROJECT,),
                ActionSubjectKind.ITEM,
                ActionLifecyclePrecondition.NONTERMINAL_ITEM,
                "Record the human rationale and accepted cost for the exact current relation revision.",
                requires_recorded_route=False,
            )
        case ActionKind.REVISE_ITEM:
            return ActionSemantics(
                "Replace one nonterminal item's complete accepted definition.",
                LifecycleEffect.CHANGES_LIFECYCLE,
                (Role.PROJECT,),
                ActionSubjectKind.ITEM,
                ActionLifecyclePrecondition.NONTERMINAL_ITEM,
                "Append an immutable definition revision and atomically replace its dependencies.",
                requires_recorded_route=False,
            )
        case ActionKind.SUBMIT_REVIEW:
            return ActionSemantics(
                "Submit an active attempt's exact candidate for review.",
                LifecycleEffect.CHANGES_LIFECYCLE,
                (Role.WORKER,),
                ActionSubjectKind.ATTEMPT,
                ActionLifecyclePrecondition.ACTIVE_ATTEMPT_CURRENT_SCOPE,
                "Move the item and attempt to review and protect the candidate.",
                requires_recorded_route=True,
            )
        case _ as unreachable:
            assert_never(unreachable)


@dataclass(frozen=True, slots=True)
class ActionCapability[SubjectT: SubjectId]:
    subject: SubjectT
    label: str
    authorization: AuthorizationKind | None = AuthorizationKind.PROJECT
    lease_id: LeaseId | None = None
    command_authority: work_models.CommandAttemptAuthority | None = None
    preparation_authority: work_models.PreparationCommandAuthority | None = None


@dataclass(frozen=True, slots=True)
class MutationActionCapability[SubjectT: SubjectId]:
    subject: SubjectT
    label: str
    subject_revision: str
    authorization: AuthorizationKind = AuthorizationKind.PROJECT
    lease_id: LeaseId | None = None
    command_authority: work_models.CommandAttemptAuthority | None = None
    preparation_authority: work_models.PreparationCommandAuthority | None = None


@dataclass(frozen=True, slots=True)
class AcceptCheckpointAction:
    capability: MutationActionCapability[AttemptId]
    kind: ActionKind = field(init=False, default=ActionKind.ACCEPT_CHECKPOINT)


@dataclass(frozen=True, slots=True)
class AcceptReviewAndContinueAction:
    capability: MutationActionCapability[AttemptId]
    kind: ActionKind = field(init=False, default=ActionKind.ACCEPT_REVIEW_AND_CONTINUE)


@dataclass(frozen=True, slots=True)
class ActivateAction:
    capability: MutationActionCapability[WorkItemId]
    kind: ActionKind = field(init=False, default=ActionKind.ACTIVATE)


@dataclass(frozen=True, slots=True)
class BlockAttemptAction:
    capability: MutationActionCapability[AttemptId]
    kind: ActionKind = field(init=False, default=ActionKind.BLOCK)


@dataclass(frozen=True, slots=True)
class BlockWorkItemAction:
    capability: MutationActionCapability[WorkItemId]
    kind: ActionKind = field(init=False, default=ActionKind.BLOCK_ITEM)


@dataclass(frozen=True, slots=True)
class CompleteAction:
    capability: MutationActionCapability[AttemptId]
    kind: ActionKind = field(init=False, default=ActionKind.COMPLETE)


@dataclass(frozen=True, slots=True)
class CloseAction:
    capability: MutationActionCapability[WorkItemId]
    kind: ActionKind = field(init=False, default=ActionKind.CLOSE)


@dataclass(frozen=True, slots=True)
class CancelAction:
    capability: MutationActionCapability[WorkItemId]
    kind: ActionKind = field(init=False, default=ActionKind.CANCEL)


@dataclass(frozen=True, slots=True)
class ContinueAction:
    capability: MutationActionCapability[AttemptId]
    kind: ActionKind = field(init=False, default=ActionKind.CONTINUE)


@dataclass(frozen=True, slots=True)
class DispatchAction:
    capability: MutationActionCapability[AttemptId]
    kind: ActionKind = field(init=False, default=ActionKind.DISPATCH)


@dataclass(frozen=True, slots=True)
class InspectAction:
    capability: ActionCapability[LedgerId] | MutationActionCapability[LedgerId]
    kind: ActionKind = field(init=False, default=ActionKind.INSPECT)


@dataclass(frozen=True, slots=True)
class PreviewParallelAction:
    capability: ActionCapability[LedgerId]
    kind: ActionKind = field(init=False, default=ActionKind.PREVIEW_PARALLEL)


@dataclass(frozen=True, slots=True)
class OrderAction:
    capability: ActionCapability[LedgerId]
    kind: ActionKind = field(init=False, default=ActionKind.ORDER)


@dataclass(frozen=True, slots=True)
class InspectInitiativeAction:
    capability: ActionCapability[LedgerId]
    kind: ActionKind = field(init=False, default=ActionKind.INSPECT_INITIATIVE)


@dataclass(frozen=True, slots=True)
class ReviewCandidateAction:
    capability: MutationActionCapability[AttemptId]
    kind: ActionKind = field(init=False, default=ActionKind.REVIEW_CANDIDATE)


@dataclass(frozen=True, slots=True)
class ConsolidateAction:
    capability: MutationActionCapability[LedgerId]
    kind: ActionKind = field(init=False, default=ActionKind.CONSOLIDATE)


@dataclass(frozen=True, slots=True)
class CreateProposalAction:
    capability: ActionCapability[LedgerId]
    kind: ActionKind = field(init=False, default=ActionKind.CREATE_PROPOSAL)


@dataclass(frozen=True, slots=True)
class PrepareAction:
    capability: MutationActionCapability[WorkItemId]
    kind: ActionKind = field(init=False, default=ActionKind.PREPARE)


@dataclass(frozen=True, slots=True)
class MergeProposalAction:
    capability: MutationActionCapability[ProposalId]
    kind: ActionKind = field(init=False, default=ActionKind.MERGE_PROPOSAL)


@dataclass(frozen=True, slots=True)
class PauseAction:
    capability: MutationActionCapability[AttemptId]
    kind: ActionKind = field(init=False, default=ActionKind.PAUSE)


@dataclass(frozen=True, slots=True)
class RejectProposalAction:
    capability: MutationActionCapability[ProposalId]
    kind: ActionKind = field(init=False, default=ActionKind.REJECT_PROPOSAL)


@dataclass(frozen=True, slots=True)
class RecordAmendmentAction:
    capability: MutationActionCapability[AttemptId]
    kind: ActionKind = field(init=False, default=ActionKind.RECORD_AMENDMENT)


@dataclass(frozen=True, slots=True)
class RecordReplacementAction:
    capability: MutationActionCapability[WorkItemId]
    kind: ActionKind = field(init=False, default=ActionKind.RECORD_REPLACEMENT)


@dataclass(frozen=True, slots=True)
class RebindAttemptAction:
    capability: MutationActionCapability[AttemptId]
    kind: ActionKind = field(init=False, default=ActionKind.REBIND_ATTEMPT)


@dataclass(frozen=True, slots=True)
class RefreshBaseAction:
    capability: MutationActionCapability[AttemptId]
    kind: ActionKind = field(init=False, default=ActionKind.REFRESH_BASE)


@dataclass(frozen=True, slots=True)
class ReportBlockerAction:
    capability: MutationActionCapability[AttemptId]
    kind: ActionKind = field(init=False, default=ActionKind.REPORT_BLOCKER)


@dataclass(frozen=True, slots=True)
class ResumeAction:
    capability: MutationActionCapability[WorkItemId]
    kind: ActionKind = field(init=False, default=ActionKind.RESUME)


@dataclass(frozen=True, slots=True)
class ReturnForCorrectionAction:
    capability: MutationActionCapability[AttemptId]
    kind: ActionKind = field(init=False, default=ActionKind.RETURN_FOR_CORRECTION)


@dataclass(frozen=True, slots=True)
class RetainTemporarilyAction:
    capability: MutationActionCapability[WorkItemId]
    kind: ActionKind = field(init=False, default=ActionKind.RETAIN_TEMPORARILY)


@dataclass(frozen=True, slots=True)
class ReviseWorkItemAction:
    capability: MutationActionCapability[WorkItemId]
    kind: ActionKind = field(init=False, default=ActionKind.REVISE_ITEM)


@dataclass(frozen=True, slots=True)
class SubmitReviewAction:
    capability: MutationActionCapability[AttemptId]
    kind: ActionKind = field(init=False, default=ActionKind.SUBMIT_REVIEW)


type LifecycleAction = (
    AcceptCheckpointAction
    | AcceptReviewAndContinueAction
    | ActivateAction
    | BlockAttemptAction
    | BlockWorkItemAction
    | CompleteAction
    | CloseAction
    | MergeProposalAction
    | PauseAction
    | RejectProposalAction
    | RebindAttemptAction
    | RefreshBaseAction
    | RecordAmendmentAction
    | RecordReplacementAction
    | ResumeAction
    | ReturnForCorrectionAction
    | RetainTemporarilyAction
    | ReviseWorkItemAction
    | SubmitReviewAction
)
type TransitionAction = LifecycleAction
type NonCheckpointTransitionAction = (
    AcceptReviewAndContinueAction
    | ActivateAction
    | BlockAttemptAction
    | BlockWorkItemAction
    | CompleteAction
    | CloseAction
    | MergeProposalAction
    | PauseAction
    | RejectProposalAction
    | RebindAttemptAction
    | RefreshBaseAction
    | RecordAmendmentAction
    | RecordReplacementAction
    | ResumeAction
    | ReturnForCorrectionAction
    | RetainTemporarilyAction
    | ReviseWorkItemAction
    | SubmitReviewAction
)
type Action = (
    TransitionAction
    | CancelAction
    | ContinueAction
    | DispatchAction
    | InspectAction
    | PrepareAction
    | CreateProposalAction
    | PreviewParallelAction
    | OrderAction
    | InspectInitiativeAction
    | ReviewCandidateAction
    | ConsolidateAction
    | ReportBlockerAction
)
# The actions a live attempt's projection can offer while its item is in each live state. Each targets that attempt
# or its item, never the ledger, and each union is the one owner of its state's action kinds.
type ActiveAttemptLegalAction = (
    ContinueAction
    | DispatchAction
    | RecordAmendmentAction
    | RebindAttemptAction
    | PauseAction
    | BlockAttemptAction
    | CompleteAction
    | RecordReplacementAction
    | RetainTemporarilyAction
    | ReviseWorkItemAction
)
type ReviewAttemptLegalAction = (
    ReturnForCorrectionAction
    | ReviewCandidateAction
    | RefreshBaseAction
    | RebindAttemptAction
    | AcceptCheckpointAction
    | AcceptReviewAndContinueAction
    | RecordAmendmentAction
    | PauseAction
    | CompleteAction
    | RecordReplacementAction
    | RetainTemporarilyAction
    | ReviseWorkItemAction
)
type PausedAttemptLegalAction = (
    CompleteAction
    | RebindAttemptAction
    | RecordReplacementAction
    | CloseAction
    | RetainTemporarilyAction
    | ReviseWorkItemAction
    | ResumeAction
)
type BlockedAttemptLegalAction = (
    RecordReplacementAction | CloseAction | RetainTemporarilyAction | ReviseWorkItemAction | ResumeAction
)


def action_id(action: Action) -> ActionId:
    return ActionId(f"{action.kind.value}:{action.capability.subject}")


@dataclass(frozen=True, slots=True)
class AcceptCheckpointCommand:
    action: AcceptCheckpointAction
    value: work_models.AcceptCheckpointInput


@dataclass(frozen=True, slots=True)
class AcceptReviewAndContinueCommand:
    action: AcceptReviewAndContinueAction
    value: work_models.AcceptReviewAndContinueInput


@dataclass(frozen=True, slots=True)
class ActivateCommand:
    action: ActivateAction
    value: work_models.ActivateInput


@dataclass(frozen=True, slots=True)
class PauseCommand:
    action: PauseAction
    value: work_models.PlainPauseInput | work_models.DecisionBatchInput


@dataclass(frozen=True, slots=True)
class BlockCommand:
    action: BlockAttemptAction
    value: work_models.BlockInput


@dataclass(frozen=True, slots=True)
class CompleteCommand:
    action: CompleteAction
    value: work_models.EvidenceInput


DirectCompleteCommand = CompleteCommand


@dataclass(frozen=True, slots=True)
class CoveredCompleteCommand:
    action: CompleteAction
    value: work_models.CoveredCompleteInput


@dataclass(frozen=True, slots=True)
class CloseCommand:
    action: CloseAction
    value: work_models.CloseInput


@dataclass(frozen=True, slots=True)
class ResumeCommand:
    action: ResumeAction
    value: work_models.ResumeInput | work_models.ResolveDecisionsInput


@dataclass(frozen=True, slots=True)
class RebindAttemptCommand:
    action: RebindAttemptAction
    value: work_models.RebindAttemptInput
    base_commits: work_models.ObservedBaseCommits | None
    early_continuation: work_models.ObservedEarlyContinuation | None
    base_sync: work_models.BaseSyncProof | None
    """The adapter's proof for a rebind that leaves review; None for an active or paused attempt."""


@dataclass(frozen=True, slots=True)
class RefreshBaseCommand:
    action: RefreshBaseAction
    value: work_models.RefreshBaseInput


@dataclass(frozen=True, slots=True)
class SubmitReviewCommand:
    action: SubmitReviewAction
    value: work_models.SubmitReviewInput | work_models.DeclaredSubmitReviewInput


@dataclass(frozen=True, slots=True)
class ReturnForCorrectionCommand:
    action: ReturnForCorrectionAction
    value: work_models.ReturnForCorrectionInput


@dataclass(frozen=True, slots=True)
class RecordAmendmentCommand:
    action: RecordAmendmentAction
    value: work_models.RecordAmendmentInput


@dataclass(frozen=True, slots=True)
class RecordReplacementCommand:
    action: RecordReplacementAction
    value: work_models.RecordPlannedReplacementInput


@dataclass(frozen=True, slots=True)
class BlockWorkItemCommand:
    action: BlockWorkItemAction
    value: work_models.BlockInput


@dataclass(frozen=True, slots=True)
class MergeProposalCommand:
    action: MergeProposalAction
    value: work_models.MergeProposalInput


@dataclass(frozen=True, slots=True)
class RetainTemporarilyCommand:
    action: RetainTemporarilyAction
    value: work_models.RetainTemporarilyInput


@dataclass(frozen=True, slots=True)
class ReviseWorkItemCommand:
    action: ReviseWorkItemAction
    value: work_models.ReviseWorkItemDefinitionInput


@dataclass(frozen=True, slots=True)
class RejectProposalCommand:
    action: RejectProposalAction
    value: work_models.ReasonInput


type ArtifactSensitiveCommand = (
    AcceptCheckpointCommand | CoveredCompleteCommand | RefreshBaseCommand | SubmitReviewCommand
)
type DirectTransitionCommand = (
    AcceptReviewAndContinueCommand
    | ActivateCommand
    | PauseCommand
    | BlockCommand
    | CompleteCommand
    | CloseCommand
    | RebindAttemptCommand
    | ResumeCommand
    | ReturnForCorrectionCommand
    | RecordAmendmentCommand
    | RecordReplacementCommand
    | BlockWorkItemCommand
    | MergeProposalCommand
    | RetainTemporarilyCommand
    | ReviseWorkItemCommand
    | RejectProposalCommand
)
type TransitionCommand = DirectTransitionCommand | ArtifactSensitiveCommand
type NonCheckpointTransitionCommand = (
    AcceptReviewAndContinueCommand
    | ActivateCommand
    | PauseCommand
    | BlockCommand
    | CompleteCommand
    | CloseCommand
    | RebindAttemptCommand
    | RefreshBaseCommand
    | ResumeCommand
    | SubmitReviewCommand
    | ReturnForCorrectionCommand
    | RecordAmendmentCommand
    | RecordReplacementCommand
    | BlockWorkItemCommand
    | MergeProposalCommand
    | RetainTemporarilyCommand
    | ReviseWorkItemCommand
    | RejectProposalCommand
)


@dataclass(frozen=True, slots=True)
class ActorAuthority:
    role: MutationRole
    authorization: AuthorizationKind
    generation: int
    lease_id: LeaseId | None = None
    attempts: tuple[AttemptId, ...] = ()
    preparations: tuple[WorkItemId, ...] = ()


@dataclass(frozen=True, slots=True)
class ObserverActorAuthority:
    role: Literal[Role.OBSERVER] = Role.OBSERVER
    authorization: None = None
    generation: int = 0
    lease_id: None = None
    attempts: tuple[AttemptId, ...] = ()
    preparations: tuple[WorkItemId, ...] = ()


type ActionActorAuthority = ActorAuthority | ObserverActorAuthority


@dataclass(frozen=True, slots=True)
class WorkItemStateChange:
    work_item_id: WorkItemId
    before: work_models.WorkState
    after: work_models.WorkState


@dataclass(frozen=True, slots=True)
class ActivationChange:
    work_item_id: WorkItemId
    item_before: work_models.WorkState
    attempt: AttemptId
    brief_artifact_ref_id: ArtifactRefId
    branch: str
    base_revision: str
    owner: str


@dataclass(frozen=True, slots=True)
class AttemptStateChange:
    work_item_id: WorkItemId
    item_before: work_models.WorkState
    item_after: work_models.WorkState
    attempt: AttemptId
    attempt_before: work_models.AttemptState
    attempt_after: work_models.AttemptState
    pause_input: work_models.PlainPauseInput | work_models.DecisionBatchInput
    unblocker: work_models.Unblocker


@dataclass(frozen=True, slots=True)
class BlockAttemptChange:
    work_item_id: WorkItemId
    item_before: work_models.WorkState
    attempt: AttemptId
    attempt_before: work_models.AttemptState
    unblocker: work_models.Unblocker


@dataclass(frozen=True, slots=True)
class BlockWorkItemChange:
    work_item_id: WorkItemId
    item_before: work_models.WorkState
    unblocker: work_models.Unblocker


@dataclass(frozen=True, slots=True)
class RevisedAttemptBrief:
    artifact_ref_id: ArtifactRefId
    accepted_scope_revision: int
    accepted_scope_digest: str
    supersessions: tuple[work_models.AmendmentSupersession, ...]


@dataclass(frozen=True, slots=True)
class ResumeAttemptChange:
    work_item_id: WorkItemId
    item_before: work_models.WorkState
    item_after: work_models.WorkState
    attempt: AttemptId
    attempt_before: work_models.AttemptState
    attempt_after: work_models.AttemptState
    brief_artifact_ref_id: ArtifactRefId
    revised_brief: RevisedAttemptBrief | None
    resolved_decisions: work_models.ResolvedPauseDecisions | None


@dataclass(frozen=True, slots=True)
class RebindAttemptChange:
    work_item_id: WorkItemId
    attempt: AttemptId
    attempt_before: work_models.AttemptState
    attempt_after: work_models.AttemptState
    cleared_candidate: CandidateId | None
    """The protected candidate a base sync returns to active work; none outside review."""
    branch: str
    prior_base_revision: str
    base_revision: str
    base_commits: work_models.ObservedBaseCommits | None
    early_continuation: work_models.ObservedEarlyContinuation | None
    brief_artifact_ref_id: ArtifactRefId
    accepted_scope_revision: int
    accepted_scope_digest: str
    authority_change: AttemptAuthorityChange | None
    carried_unblocker: work_models.Unblocker | None
    """The paused attempt's current unblocker, copied forward unchanged; none while the attempt is active."""
    supersessions: tuple[work_models.AmendmentSupersession, ...]


@dataclass(frozen=True, slots=True)
class ReviewSubmissionChange:
    work_item_id: WorkItemId
    attempt: AttemptId
    protected_candidate_after: CandidateId
    candidate_observed_at: datetime


@dataclass(frozen=True, slots=True)
class RefreshBaseChange:
    work_item_id: WorkItemId
    attempt: AttemptId
    prior_base_revision: str
    new_base_revision: str
    prior_candidate: CandidateId
    protected_candidate_after: CandidateId
    prior_candidate_review_ref_id: ArtifactRefId
    candidate_observed_at: datetime
    authority_change: AttemptAuthorityChange | None
    carried_brief_review: work_models.BriefReviewBinding | None


@dataclass(frozen=True, slots=True)
class ReviewReturnChange:
    work_item_id: WorkItemId
    attempt: AttemptId
    candidate: CandidateId
    authority_change: AttemptAuthorityChange
    reason: str
    consolidation_decision: work_models.ReturnConsolidationDecision | None
    human_continue: work_models.HumanCorrectionContinue | None


@dataclass(frozen=True, slots=True)
class ReviewAcceptanceChange:
    work_item_id: WorkItemId
    attempt: AttemptId
    candidate: CandidateId
    authority_change: AttemptAuthorityChange


type AmendableAttemptState = Literal[work_models.AttemptState.ACTIVE, work_models.AttemptState.REVIEW]


@dataclass(frozen=True, slots=True)
class AmendmentChange:
    """Record one amendment; an attempt in review returns to active and fences its prior worker authority."""

    work_item_id: WorkItemId
    attempt: AttemptId
    attempt_before: AmendableAttemptState
    amendment: work_models.AttemptAmendment
    authority_change: AttemptAuthorityChange | None


@dataclass(frozen=True, slots=True)
class CompletionChange:
    work_item_id: WorkItemId
    item_before: work_models.WorkState
    attempt: AttemptId
    attempt_before: work_models.AttemptState
    evidence: str
    authority_change: AttemptAuthorityChange | None


@dataclass(frozen=True, slots=True)
class CoveredCompletionChange:
    work_item_id: WorkItemId
    attempt: AttemptId
    item_before: work_models.WorkState
    attempt_before: work_models.AttemptState
    candidate: CandidateId
    evidence: str
    authority_change: AttemptAuthorityChange | None


@dataclass(frozen=True, slots=True)
class SupersededAttemptClosure:
    attempt: AttemptId
    attempt_before: work_models.AttemptState
    authority_change: AttemptAuthorityChange | None


@dataclass(frozen=True, slots=True)
class WorkItemClosureChange:
    work_item_id: WorkItemId
    item_before: work_models.WorkState
    terminal_state: work_models.CloseOutcome
    evidence: str
    human_decision: str
    attempt_closure: SupersededAttemptClosure | None


@dataclass(frozen=True, slots=True)
class MergedProposalChange:
    proposal: ProposalId
    target_item: WorkItemId
    disposed_at: datetime
    item_before: work_models.WorkState


@dataclass(frozen=True, slots=True)
class RejectedProposalChange:
    proposal: ProposalId
    reason: str
    disposed_at: datetime
    item_before: work_models.WorkState


@dataclass(frozen=True, slots=True)
class PlannedReplacementChange:
    relation: work_models.PlannedReplacement


@dataclass(frozen=True, slots=True)
class ReplacementDispositionChange:
    disposition: work_models.ReplacementDisposition


@dataclass(frozen=True, slots=True)
class AttemptAuthorityChange:
    before: work_models.AttemptAuthority
    after: work_models.AttemptAuthority


@dataclass(frozen=True, slots=True)
class CheckpointAcceptanceChange:
    work_item_id: WorkItemId
    checkpoint: CheckpointId
    attempt: AttemptId
    candidate: CandidateId
    authority_change: AttemptAuthorityChange
    evidence: str


@dataclass(frozen=True, slots=True)
class TransitionReceipt:
    action_id: ActionId
    work_item_id: WorkItemId | None
    outcome: str
    evidence: str | None
    decided_at: datetime


LOCAL_STATE_CHANGE_TYPES = (
    WorkItemStateChange,
    AttemptStateChange,
    BlockAttemptChange,
    BlockWorkItemChange,
    RebindAttemptChange,
    RefreshBaseChange,
    ResumeAttemptChange,
    ReviewSubmissionChange,
    ReviewReturnChange,
    ReviewAcceptanceChange,
    AmendmentChange,
)

type NonCheckpointDecisionChange = (
    WorkItemStateChange
    | ActivationChange
    | AttemptStateChange
    | BlockAttemptChange
    | BlockWorkItemChange
    | RebindAttemptChange
    | RefreshBaseChange
    | ResumeAttemptChange
    | ReviewSubmissionChange
    | ReviewReturnChange
    | ReviewAcceptanceChange
    | AmendmentChange
    | CompletionChange
    | WorkItemClosureChange
    | MergedProposalChange
    | RejectedProposalChange
    | PlannedReplacementChange
    | ReplacementDispositionChange
    | DefinitionRevisionDecision
)


@dataclass(frozen=True, slots=True)
class ReleasedItemHold:
    work_item_id: WorkItemId
    previous_state: work_models.WorkState
    previous_subject_revision: str | None
    unblocker: work_models.WaitingForItemsToFinish


@dataclass(frozen=True, slots=True)
class TransitionDecision:
    action: NonCheckpointTransitionAction
    change: NonCheckpointDecisionChange
    receipt: TransitionReceipt
    released_holds: tuple[ReleasedItemHold, ...]


@dataclass(frozen=True, slots=True)
class CheckpointAcceptanceDecision:
    action: AcceptCheckpointAction
    change: CheckpointAcceptanceChange
    receipt: TransitionReceipt
    released_holds: tuple[ReleasedItemHold, ...]


@dataclass(frozen=True, slots=True)
class CompletionAcceptanceDecision:
    action: CompleteAction
    change: CoveredCompletionChange
    receipt: TransitionReceipt
    released_holds: tuple[ReleasedItemHold, ...]


type Decision = TransitionDecision | CheckpointAcceptanceDecision | CompletionAcceptanceDecision
