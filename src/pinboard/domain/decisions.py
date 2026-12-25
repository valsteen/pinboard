from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Literal, assert_never, overload

from pinboard.domain import decision_models, routing, work_models
from pinboard.domain.definition_decisions import (
    DefinitionRevisionCode,
    DefinitionRevisionDecision,
    decide_definition_revision,
)
from pinboard.domain.errors import (
    DecisionFailure,
    DecisionFailureCode,
    DecisionResult,
    EffectDisposition,
    FailureDetails,
    FailureFact,
    FailureMismatch,
    RetryDisposition,
)
from pinboard.domain.identifiers import (
    ArtifactRefId,
    AttemptId,
    HistoryId,
    LedgerId,
    ProposalId,
    SubjectId,
    WorkItemId,
)
from pinboard.domain.ledger import LedgerSnapshot

type TransitionDecisionCode = Literal[
    DecisionFailureCode.ACTION_NOT_AVAILABLE,
    DecisionFailureCode.ATTEMPT_AUTHORITY_REQUIRED,
    DecisionFailureCode.ATTEMPT_NOT_FOUND,
    DecisionFailureCode.DEPENDENCY_NOT_SATISFIED,
    DecisionFailureCode.HISTORY_RECORD_EXISTS,
    DecisionFailureCode.ITEM_DEFINITION_INVALID,
    DecisionFailureCode.ITEM_DEFINITION_STALE,
    DecisionFailureCode.ITEM_DEFINITION_LIFECYCLE_INVALID,
    DecisionFailureCode.ITEM_DEPENDENCY_CYCLE,
    DecisionFailureCode.ITEM_NOT_FOUND,
    DecisionFailureCode.LIVE_DEPENDENTS,
    DecisionFailureCode.PROPOSAL_NOT_FOUND,
    DecisionFailureCode.REPLACEMENT_INVALID,
    DecisionFailureCode.REPLACEMENT_STALE,
    DecisionFailureCode.TRANSITION_INPUT_INVALID,
]
type AttemptDecisionCode = Literal[
    DecisionFailureCode.ACTION_NOT_AVAILABLE,
    DecisionFailureCode.ATTEMPT_AUTHORITY_REQUIRED,
    DecisionFailureCode.ATTEMPT_NOT_FOUND,
    DecisionFailureCode.ITEM_DEFINITION_STALE,
    DecisionFailureCode.TRANSITION_INPUT_INVALID,
]
# Activation and resumption refuse a missing, unready or dependency-blocked item.
type _ItemStartCode = Literal[
    DecisionFailureCode.ACTION_NOT_AVAILABLE,
    DecisionFailureCode.DEPENDENCY_NOT_SATISFIED,
    DecisionFailureCode.ITEM_NOT_FOUND,
    DecisionFailureCode.TRANSITION_INPUT_INVALID,
]
# Planned-replacement decisions refuse an unknown item, an invalid replacement or a changed relation.
type _ReplacementDecisionCode = Literal[
    DecisionFailureCode.ITEM_NOT_FOUND, DecisionFailureCode.REPLACEMENT_INVALID, DecisionFailureCode.REPLACEMENT_STALE
]
type SuppliedActionCode = Literal[
    DecisionFailureCode.ACTION_NOT_AVAILABLE,
    DecisionFailureCode.ATTEMPT_LEASE_REQUIRED,
    DecisionFailureCode.ROUTE_CLASSIFICATION_REQUIRED,
]


@dataclass(frozen=True, slots=True)
class ActionCapabilityFactory:
    actor: decision_models.ActorAuthority

    def make[SubjectT: SubjectId](
        self,
        subject: SubjectT,
        label: str,
        subject_revision: str,
        command_authority: work_models.CommandAttemptAuthority | None = None,
        preparation_authority: work_models.PreparationCommandAuthority | None = None,
    ) -> decision_models.MutationActionCapability[SubjectT]:
        return decision_models.MutationActionCapability(
            subject=subject,
            label=label,
            subject_revision=subject_revision,
            authorization=self.actor.authorization,
            lease_id=self.actor.lease_id,
            command_authority=command_authority,
            preparation_authority=preparation_authority,
        )


def _subject_revision(snapshot: LedgerSnapshot, subject: WorkItemId | AttemptId | ProposalId) -> str:
    revision = snapshot.subject_revision(subject)
    if revision is None:
        raise ValueError(f"Snapshot has no revision for subject '{subject}'.")
    return revision


def _find_attempt_authority(
    snapshot: LedgerSnapshot, actor: decision_models.ActorAuthority, attempt: AttemptId
) -> work_models.AttemptAuthority | None:
    if attempt not in actor.attempts:
        return None
    return snapshot.authority_for(attempt, actor.lease_id, actor.generation)


def _definition_stale(snapshot: LedgerSnapshot, item: work_models.WorkItem) -> bool:
    if item.attempt is None:
        return False
    attempt = snapshot.attempts_by_id().get(item.attempt)
    definition = snapshot.definition(item.work_item_id)
    if attempt is None or attempt.accepted_scope_revision is None or definition is None:
        return False
    current_identity = definition.revision, definition.digest
    return (attempt.accepted_scope_revision, attempt.accepted_scope_digest) != current_identity


def _replacement_resolved(snapshot: LedgerSnapshot, item: WorkItemId) -> bool:
    return snapshot.unresolved_replacement(item) is None


def _context_definition_stale(context: work_models.ProjectAttemptActionContext) -> bool:
    attempt = context.attempt_record
    if (
        attempt is None
        or attempt.accepted_scope_revision is None
        or context.current_definition_revision is None
        or context.current_definition_digest is None
    ):
        return False
    return (attempt.accepted_scope_revision, attempt.accepted_scope_digest) != (
        context.current_definition_revision,
        context.current_definition_digest,
    )


def _require_work_item(
    snapshot: LedgerSnapshot, work_item_id: WorkItemId
) -> DecisionResult[work_models.WorkItem, Literal[DecisionFailureCode.ITEM_NOT_FOUND]]:
    item = snapshot.work_item(work_item_id)
    if item is None:
        return DecisionFailure(DecisionFailureCode.ITEM_NOT_FOUND, f"Item '{work_item_id}' does not exist.", None)
    return item


def _require_attempt_item(
    snapshot: LedgerSnapshot, attempt_id: AttemptId
) -> DecisionResult[work_models.WorkItem, Literal[DecisionFailureCode.ATTEMPT_NOT_FOUND]]:
    item = snapshot.work_item_for_attempt(attempt_id)
    if item is None:
        return DecisionFailure(DecisionFailureCode.ATTEMPT_NOT_FOUND, f"Attempt '{attempt_id}' does not exist.", None)
    return item


def _require_review_item(
    snapshot: LedgerSnapshot,
    attempt_id: AttemptId,
    unavailable_message: str,
) -> DecisionResult[
    work_models.WorkItem, Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE, DecisionFailureCode.ATTEMPT_NOT_FOUND]
]:
    item = _require_attempt_item(snapshot, attempt_id)
    if isinstance(item, DecisionFailure):
        return item
    if item.state != work_models.WorkState.REVIEW:
        return DecisionFailure(DecisionFailureCode.ACTION_NOT_AVAILABLE, unavailable_message, None)
    return item


def _worker_actions(snapshot: LedgerSnapshot, factory: ActionCapabilityFactory) -> tuple[decision_models.Action, ...]:
    result: list[decision_models.Action] = []
    for attempt in factory.actor.attempts:
        item = snapshot.work_item_for_attempt(attempt)
        authority = _find_attempt_authority(snapshot, factory.actor, attempt)
        if item is None or authority is None or item.state != work_models.WorkState.ACTIVE:
            continue
        command_authority = next(
            (value for value in snapshot.command_attempt_authorities if value.attempt == attempt),
            None,
        )
        revision = _subject_revision(snapshot, attempt)
        result.append(
            decision_models.ReportBlockerAction(
                factory.make(attempt, f"Prepare blocker report for {item.work_item_id}", revision, command_authority)
            )
        )
        result.append(
            decision_models.PauseAction(
                factory.make(attempt, f"Pause {item.work_item_id} for human decisions", revision, command_authority)
            )
        )
        record = snapshot.attempt(attempt)
        if (
            record is not None
            and not record.checkpoint_requires_rebind
            and not _definition_stale(snapshot, item)
            and _replacement_resolved(snapshot, item.work_item_id)
        ):
            result.extend(
                (
                    decision_models.ContinueAction(
                        factory.make(attempt, f"Continue {item.work_item_id}", revision, command_authority)
                    ),
                    decision_models.SubmitReviewAction(
                        factory.make(attempt, f"Submit {item.work_item_id} for review", revision, command_authority)
                    ),
                )
            )
    return tuple(result)


def _preparer_actions(snapshot: LedgerSnapshot, factory: ActionCapabilityFactory) -> tuple[decision_models.Action, ...]:
    result: list[decision_models.Action] = []
    for item_id in factory.actor.preparations:
        item = snapshot.work_item(item_id)
        authority = snapshot.preparation_for(item_id, factory.actor.lease_id, factory.actor.generation)
        command = next(
            (value for value in snapshot.command_preparation_authorities if value.work_item_id == item_id),
            None,
        )
        if (
            item is None
            or authority is None
            or command is None
            or item.state != work_models.WorkState.READY
            or not _replacement_resolved(snapshot, item.work_item_id)
            or bool(snapshot.unsatisfied_dependencies(item.depends_on))
        ):
            continue
        subject_revision = _subject_revision(snapshot, item.work_item_id)
        result.append(
            decision_models.ActivateAction(
                factory.make(
                    item.work_item_id,
                    f"Activate {item.work_item_id}",
                    subject_revision,
                    preparation_authority=command,
                )
            )
        )
    return tuple(result)


@dataclass(frozen=True, slots=True)
class ActiveAttemptActionGroups:
    attempt_actions: tuple[decision_models.ActiveAttemptLegalAction, ...]
    item_actions: tuple[decision_models.ActiveAttemptLegalAction, ...]


@dataclass(frozen=True, slots=True)
class ReviewAttemptActionGroups:
    attempt_actions: tuple[decision_models.ReviewAttemptLegalAction, ...]
    item_actions: tuple[decision_models.ReviewAttemptLegalAction, ...]


@dataclass(frozen=True, slots=True)
class PausedAttemptActionGroups:
    attempt_actions: tuple[decision_models.PausedAttemptLegalAction, ...]
    item_actions: tuple[decision_models.PausedAttemptLegalAction, ...]


@dataclass(frozen=True, slots=True)
class BlockedAttemptActionGroups:
    attempt_actions: tuple[decision_models.BlockedAttemptLegalAction, ...]
    item_actions: tuple[decision_models.BlockedAttemptLegalAction, ...]


# Each live item state partitions the actions a live attempt's projection can offer.
type ProjectAttemptActionGroups = (
    ActiveAttemptActionGroups | ReviewAttemptActionGroups | PausedAttemptActionGroups | BlockedAttemptActionGroups
)


def _attempt_action[ActionT](
    constructor: Callable[[decision_models.MutationActionCapability[AttemptId]], ActionT],
    context: work_models.ProjectAttemptActionContext,
    factory: ActionCapabilityFactory,
    label: str,
) -> ActionT:
    return constructor(factory.make(context.attempt, label, context.attempt_subject_revision))


def _item_action[ActionT](
    constructor: Callable[[decision_models.MutationActionCapability[WorkItemId]], ActionT],
    context: work_models.ProjectAttemptActionContext,
    factory: ActionCapabilityFactory,
    label: str,
) -> ActionT:
    return constructor(factory.make(context.work_item_id, label, context.item_subject_revision))


def _completion_actions(
    context: work_models.ProjectAttemptActionContext, factory: ActionCapabilityFactory, *, current: bool
) -> tuple[decision_models.CompleteAction, ...]:
    if not current:
        return ()
    label = f"Complete {context.work_item_id} with the human's decision and exact review evidence"
    return (_attempt_action(decision_models.CompleteAction, context, factory, label),)


def _replacement_pending(context: work_models.ProjectAttemptActionContext) -> bool:
    return context.current_replacement_revision is not None and not context.replacement_resolved


def _record_replacement_action(
    context: work_models.ProjectAttemptActionContext, factory: ActionCapabilityFactory
) -> decision_models.RecordReplacementAction:
    return _item_action(
        decision_models.RecordReplacementAction,
        context,
        factory,
        f"Record or withdraw a planned replacement for {context.work_item_id}",
    )


def _supersede_actions(
    context: work_models.ProjectAttemptActionContext, factory: ActionCapabilityFactory
) -> tuple[decision_models.CloseAction, ...]:
    if not _replacement_pending(context):
        return ()
    label = f"Close {context.work_item_id} as superseded"
    return (_item_action(decision_models.CloseAction, context, factory, label),)


def _retain_and_revise_actions(
    context: work_models.ProjectAttemptActionContext, factory: ActionCapabilityFactory
) -> tuple[decision_models.RetainTemporarilyAction | decision_models.ReviseWorkItemAction, ...]:
    actions: list[decision_models.RetainTemporarilyAction | decision_models.ReviseWorkItemAction] = []
    if _replacement_pending(context):
        label = f"Accept the temporary replacement cost for {context.work_item_id}"
        actions.append(_item_action(decision_models.RetainTemporarilyAction, context, factory, label))
    if context.revision_available:
        label = f"Revise the accepted definition for {context.work_item_id}"
        actions.append(_item_action(decision_models.ReviseWorkItemAction, context, factory, label))
    return tuple(actions)


def _resume_actions(
    context: work_models.ProjectAttemptActionContext, factory: ActionCapabilityFactory
) -> tuple[decision_models.ResumeAction, ...]:
    if not work_models.resume_available(context.unsatisfied_dependencies, context.replacement_resolved):
        return ()
    label = f"Return {context.work_item_id} to active"
    return (_item_action(decision_models.ResumeAction, context, factory, label),)


def _active_attempt_actions(
    context: work_models.ProjectAttemptActionContext, factory: ActionCapabilityFactory, *, current: bool
) -> tuple[decision_models.ActiveAttemptLegalAction, ...]:
    item = context.work_item_id
    pending_rebind = context.attempt_record is not None and context.attempt_record.checkpoint_requires_rebind
    current_actions: tuple[decision_models.ActiveAttemptLegalAction, ...] = (
        (
            _attempt_action(decision_models.ContinueAction, context, factory, f"Continue {item}"),
            _attempt_action(decision_models.DispatchAction, context, factory, f"Prepare a worker launch for {item}"),
            _attempt_action(
                decision_models.RecordAmendmentAction,
                context,
                factory,
                f"Record a human-approved amendment for {item}",
            ),
        )
        if current and not pending_rebind
        else ()
    )
    return (
        *current_actions,
        _attempt_action(
            decision_models.RebindAttemptAction,
            context,
            factory,
            f"Rebind the accepted scope and Git baseline for {item}",
        ),
        _attempt_action(decision_models.PauseAction, context, factory, f"Pause and preserve {item}"),
        _attempt_action(decision_models.BlockAttemptAction, context, factory, f"Block active attempt for {item}"),
        *_completion_actions(context, factory, current=current),
    )


def _review_attempt_actions(
    context: work_models.ProjectAttemptActionContext, factory: ActionCapabilityFactory, *, current: bool
) -> tuple[decision_models.ReviewAttemptLegalAction, ...]:
    item = context.work_item_id
    actions: list[decision_models.ReviewAttemptLegalAction] = [
        _attempt_action(decision_models.ReturnForCorrectionAction, context, factory, f"Return {item} for correction")
    ]
    if current:
        record = context.attempt_record
        review_ready = record is None or not record.requires_brief_review or context.brief_review_bound
        if record is not None and record.protected_candidate_revision is not None:
            actions.append(
                _attempt_action(
                    decision_models.ReviewCandidateAction,
                    context,
                    factory,
                    f"Read candidate-review instructions for {item}",
                )
            )
            if review_ready:
                actions.append(
                    _attempt_action(
                        decision_models.RefreshBaseAction,
                        context,
                        factory,
                        f"Refresh base revision and candidate for {item}",
                    )
                )
        if review_ready:
            actions.append(
                _attempt_action(
                    decision_models.AcceptCheckpointAction, context, factory, f"Accept a checkpoint for {item}"
                )
            )
        if record is not None and record.state == work_models.AttemptState.REVIEW:
            actions.append(
                _attempt_action(
                    decision_models.AcceptReviewAndContinueAction,
                    context,
                    factory,
                    f"Accept the review and continue {item}",
                )
            )
        actions.append(
            _attempt_action(
                decision_models.RecordAmendmentAction,
                context,
                factory,
                f"Record a human-approved amendment for {item} and return it to active",
            )
        )
    return (*actions, *_completion_actions(context, factory, current=current))


def project_attempt_action_groups(
    context: work_models.ProjectAttemptActionContext,
    factory: ActionCapabilityFactory,
) -> ProjectAttemptActionGroups:
    """Decide the ordered project actions associated with one live attempt, partitioned by its item's state."""

    current = not _context_definition_stale(context) and context.replacement_resolved
    record_replacement = _record_replacement_action(context, factory)
    match context.item_state:
        case work_models.WorkState.ACTIVE:
            return ActiveAttemptActionGroups(
                _active_attempt_actions(context, factory, current=current),
                (record_replacement, *_retain_and_revise_actions(context, factory)),
            )
        case work_models.WorkState.REVIEW:
            return ReviewAttemptActionGroups(
                _review_attempt_actions(context, factory, current=current),
                (record_replacement, *_retain_and_revise_actions(context, factory)),
            )
        case work_models.WorkState.PAUSED:
            rebind = _attempt_action(
                decision_models.RebindAttemptAction,
                context,
                factory,
                f"Rebind the accepted scope and Git baseline for {context.work_item_id}",
            )
            return PausedAttemptActionGroups(
                _completion_actions(context, factory, current=current),
                (
                    record_replacement,
                    *_supersede_actions(context, factory),
                    *_retain_and_revise_actions(context, factory),
                    rebind,
                    *_resume_actions(context, factory),
                ),
            )
        case work_models.WorkState.BLOCKED:
            return BlockedAttemptActionGroups(
                (),
                (
                    record_replacement,
                    *_supersede_actions(context, factory),
                    *_retain_and_revise_actions(context, factory),
                    *_resume_actions(context, factory),
                ),
            )
        case _ as unreachable:
            assert_never(unreachable)


def _project_attempt_context(
    snapshot: LedgerSnapshot,
    item: work_models.WorkItem,
    *,
    revision_available: bool,
) -> work_models.ProjectAttemptActionContext | None:
    if item.attempt is None:
        return None
    match item.state:
        case work_models.WorkState.READY:
            # Ledger decoding rejects a current attempt on a ready item, so a ready item projects no attempt.
            return None
        case (
            work_models.WorkState.ACTIVE
            | work_models.WorkState.PAUSED
            | work_models.WorkState.BLOCKED
            | work_models.WorkState.REVIEW
        ) as item_state:
            pass
        case _ as unreachable:
            assert_never(unreachable)
    definition = snapshot.definition(item.work_item_id)
    replacement = snapshot.current_replacement(item.work_item_id)
    attempt_record = snapshot.attempt(item.attempt)
    return work_models.ProjectAttemptActionContext(
        item.work_item_id,
        _subject_revision(snapshot, item.work_item_id),
        item_state,
        item.attempt,
        _subject_revision(snapshot, item.attempt),
        attempt_record,
        None if definition is None else definition.revision,
        None if definition is None else definition.digest,
        snapshot.unsatisfied_dependencies(item.depends_on),
        revision_available,
        None if replacement is None else replacement.relation_revision,
        _replacement_resolved(snapshot, item.work_item_id),
        brief_review_bound=True if attempt_record is None else snapshot.attempt_brief_review_ready(attempt_record),
    )


def _item_actions(
    snapshot: LedgerSnapshot, item: work_models.WorkItem, factory: ActionCapabilityFactory
) -> tuple[decision_models.Action, ...]:
    subject_revision = _subject_revision(snapshot, item.work_item_id)
    close = decision_models.CloseAction(
        factory.make(item.work_item_id, f"Record a terminal decision for {item.work_item_id}", subject_revision)
    )
    match item.state:
        case work_models.WorkState.READY:
            actions: tuple[decision_models.Action, ...] = (
                decision_models.BlockWorkItemAction(
                    factory.make(
                        item.work_item_id,
                        f"Hold unstarted work item {item.work_item_id} with what it waits for",
                        subject_revision,
                    )
                ),
                close,
            )
            if not snapshot.unsatisfied_dependencies(item.depends_on) and _replacement_resolved(
                snapshot, item.work_item_id
            ):
                return (
                    decision_models.PrepareAction(
                        factory.make(item.work_item_id, f"Prepare {item.work_item_id}", subject_revision)
                    ),
                    *actions,
                )
            return actions
        case work_models.WorkState.PAUSED | work_models.WorkState.BLOCKED:
            if snapshot.resume_available(item):
                return (
                    decision_models.ResumeAction(
                        factory.make(item.work_item_id, f"Return {item.work_item_id} to ready", subject_revision)
                    ),
                    close,
                )
            return (close,)
        case work_models.WorkState.ACTIVE | work_models.WorkState.REVIEW:
            return ()
        case _ as unreachable:
            assert_never(unreachable)


def _project_role_actions(
    snapshot: LedgerSnapshot,
    factory: ActionCapabilityFactory,
) -> tuple[decision_models.Action, ...]:
    attempt_groups: dict[WorkItemId, ProjectAttemptActionGroups] = {}
    for item in snapshot.items:
        revision_available = not any(
            authority.work_item_id == item.work_item_id for authority in snapshot.command_preparation_authorities
        )
        context = _project_attempt_context(snapshot, item, revision_available=revision_available)
        if context is not None:
            attempt_groups[item.work_item_id] = project_attempt_action_groups(context, factory)
    result: list[decision_models.Action] = [
        action
        for item in snapshot.items
        if (group := attempt_groups.get(item.work_item_id)) is not None
        for action in group.attempt_actions
    ]
    result.append(
        decision_models.CreateProposalAction(
            decision_models.ActionCapability(
                LedgerId("ledger"), "Read the intake procedure", authorization=decision_models.AuthorizationKind.PROJECT
            )
        )
    )
    result.extend(
        (
            decision_models.PreviewParallelAction(
                decision_models.ActionCapability(
                    LedgerId("ledger"),
                    "Read parallel-work instructions",
                    authorization=decision_models.AuthorizationKind.PROJECT,
                )
            ),
            decision_models.OrderAction(
                decision_models.ActionCapability(
                    LedgerId("ledger"),
                    "Read priority-change instructions",
                    authorization=decision_models.AuthorizationKind.PROJECT,
                )
            ),
            decision_models.InspectInitiativeAction(
                decision_models.ActionCapability(
                    LedgerId("ledger"),
                    "Read initiative instructions",
                    authorization=decision_models.AuthorizationKind.PROJECT,
                )
            ),
        )
    )
    if snapshot.revision:
        result.append(
            decision_models.ConsolidateAction(
                factory.make(LedgerId("ledger"), "Read consolidation instructions", snapshot.revision)
            )
        )
    for item in snapshot.items:
        result.append(
            decision_models.CancelAction(
                factory.make(
                    item.work_item_id,
                    f"Cancel {item.work_item_id} only at the human's request after preview and separate confirmation",
                    _subject_revision(snapshot, item.work_item_id),
                )
            )
        )
        if item.state == work_models.WorkState.REVIEW and item.attempt is None:
            # Human-owned PR review has no implementation attempt or worker route.
            result.append(
                decision_models.ReviseWorkItemAction(
                    factory.make(
                        item.work_item_id,
                        f"Revise the accepted definition for {item.work_item_id}",
                        _subject_revision(snapshot, item.work_item_id),
                    )
                )
            )
            continue
        group = attempt_groups.get(item.work_item_id)
        if group is not None:
            result.extend(group.item_actions)
            continue
        result.append(
            decision_models.RecordReplacementAction(
                factory.make(
                    item.work_item_id,
                    f"Record or withdraw a planned replacement for {item.work_item_id}",
                    _subject_revision(snapshot, item.work_item_id),
                )
            )
        )
        if snapshot.unresolved_replacement(item.work_item_id) is not None:
            result.append(
                decision_models.RetainTemporarilyAction(
                    factory.make(
                        item.work_item_id,
                        f"Accept the temporary replacement cost for {item.work_item_id}",
                        _subject_revision(snapshot, item.work_item_id),
                    )
                )
            )
        if any(authority.work_item_id == item.work_item_id for authority in snapshot.command_preparation_authorities):
            continue
        result.append(
            decision_models.ReviseWorkItemAction(
                factory.make(
                    item.work_item_id,
                    f"Revise the accepted definition for {item.work_item_id}",
                    _subject_revision(snapshot, item.work_item_id),
                )
            )
        )
        result.extend(_item_actions(snapshot, item, factory))
    for proposal in snapshot.proposals:
        if _unstarted_proposal_item(snapshot, proposal.proposal) is None:
            continue
        result.extend(
            (
                decision_models.MergeProposalAction(
                    factory.make(proposal.proposal, f"Merge proposal {proposal.proposal}", proposal.revision)
                ),
                decision_models.RejectProposalAction(
                    factory.make(proposal.proposal, f"Reject proposal {proposal.proposal}", proposal.revision)
                ),
            )
        )
    return tuple(result)


def available_actions(
    snapshot: LedgerSnapshot, actor: decision_models.ActionActorAuthority
) -> DecisionResult[
    tuple[decision_models.Action, ...],
    Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE, DecisionFailureCode.ATTEMPT_LEASE_REQUIRED],
]:
    match actor:
        case decision_models.ObserverActorAuthority():
            return (
                decision_models.InspectAction(
                    decision_models.ActionCapability(
                        LedgerId("ledger"),
                        "Inspect current work",
                        authorization=actor.authorization,
                    )
                ),
            )
        case decision_models.ActorAuthority():
            factory = ActionCapabilityFactory(actor)
            match actor.role:
                case decision_models.Role.WORKER:
                    result = _worker_actions(snapshot, factory)
                    if not result:
                        return DecisionFailure(
                            DecisionFailureCode.ATTEMPT_LEASE_REQUIRED,
                            "The supplied attempt lease is not current for an active item.",
                            None,
                        )
                    return result
                case decision_models.Role.PREPARER:
                    result = _preparer_actions(snapshot, factory)
                    if not result:
                        return DecisionFailure(
                            DecisionFailureCode.ACTION_NOT_AVAILABLE,
                            "The supplied preparation lease is not current for a ready item.",
                            None,
                        )
                    return result
                case decision_models.Role.PROJECT:
                    return _project_role_actions(snapshot, factory)
                case _ as unreachable:
                    assert_never(unreachable)
        case _ as unreachable:
            assert_never(unreachable)


def validate_supplied_action(
    snapshot: LedgerSnapshot,
    actor: decision_models.ActionActorAuthority,
    supplied: decision_models.TransitionAction,
) -> DecisionFailure[SuppliedActionCode] | None:
    """Reject an action that no longer matches its current subject-scoped mutation authority."""

    match routing.validate_action_route(snapshot, supplied):
        case DecisionFailure() as failure:
            return failure
        case routing.RouteClassificationRequired() as required:
            return required.failure()
        case None:
            pass
        case _ as unreachable:
            assert_never(unreachable)
    available = available_actions(snapshot, actor)
    if isinstance(available, DecisionFailure):
        return available
    current = next(
        (
            candidate
            for candidate in available
            if decision_models.action_id(candidate) == decision_models.action_id(supplied)
        ),
        None,
    )
    if current is None:
        return DecisionFailure(
            DecisionFailureCode.ACTION_NOT_AVAILABLE,
            f"Action '{decision_models.action_id(supplied)}' is no longer legal.",
            None,
        )
    supplied_capability = supplied.capability
    current_capability = current.capability
    if not isinstance(current_capability, decision_models.MutationActionCapability):
        return DecisionFailure(
            DecisionFailureCode.ACTION_NOT_AVAILABLE,
            f"Action '{decision_models.action_id(supplied)}' is no longer a mutation action.",
            None,
        )
    if supplied_capability.authorization in {
        decision_models.AuthorizationKind.ATTEMPT,
        decision_models.AuthorizationKind.PREPARATION,
    }:
        capability_matches = (
            supplied_capability.label == current_capability.label
            and supplied_capability.subject_revision == current_capability.subject_revision
            and supplied_capability.authorization == current_capability.authorization
            and supplied_capability.lease_id == current_capability.lease_id
            and supplied_capability.command_authority == current_capability.command_authority
            and supplied_capability.preparation_authority == current_capability.preparation_authority
        )
    else:
        capability_matches = supplied_capability == current_capability
    if not capability_matches:
        return DecisionFailure(
            DecisionFailureCode.ACTION_NOT_AVAILABLE,
            f"Action '{decision_models.action_id(supplied)}' no longer carries the exact current authority.",
            None,
        )
    return None


def _build_transition_receipt(
    action: decision_models.TransitionAction,
    work_item_id: WorkItemId | None,
    outcome: str,
    evidence: str | None,
    now: datetime,
) -> decision_models.TransitionReceipt:
    return decision_models.TransitionReceipt(decision_models.action_id(action), work_item_id, outcome, evidence, now)


def release_unstarted_holds(
    post_snapshot: LedgerSnapshot,
    candidate_ids: Iterable[WorkItemId],
) -> tuple[decision_models.ReleasedItemHold, ...]:
    """Return deterministic release records for candidate items whose unstarted items holds are now releasable."""

    candidates = frozenset(candidate_ids)
    released: list[decision_models.ReleasedItemHold] = []
    for item in sorted(post_snapshot.items, key=lambda value: value.work_item_id):
        if item.work_item_id not in candidates:
            continue
        unblocker = post_snapshot.releasable_unstarted_hold(item)
        if unblocker is not None:
            released.append(
                decision_models.ReleasedItemHold(
                    item.work_item_id,
                    item.state,
                    post_snapshot.subject_revision(item.work_item_id),
                    unblocker,
                )
            )
    return tuple(released)


def _release_holds_after_item_finishes(
    snapshot: LedgerSnapshot,
    finished_id: WorkItemId,
) -> tuple[decision_models.ReleasedItemHold, ...]:
    post_snapshot = replace(
        snapshot,
        items=tuple(item for item in snapshot.items if item.work_item_id != finished_id),
        history_items=tuple(dict.fromkeys((*snapshot.history_items, finished_id))),
    )
    candidates = (
        item.work_item_id
        for item in post_snapshot.items
        if any(work_models.dependency_item(target) == finished_id for target in item.depends_on)
    )
    return release_unstarted_holds(post_snapshot, candidates)


def _released_holds_for_closure(
    snapshot: LedgerSnapshot,
    finished_id: WorkItemId,
    terminal_state: work_models.CloseOutcome,
) -> tuple[decision_models.ReleasedItemHold, ...]:
    match terminal_state:
        case work_models.CloseOutcome.DONE:
            return _release_holds_after_item_finishes(snapshot, finished_id)
        case work_models.CloseOutcome.SUPERSEDED | work_models.CloseOutcome.DROPPED:
            return ()
        case _ as unreachable:
            assert_never(unreachable)


def released_holds_for_change(
    snapshot: LedgerSnapshot,
    change: (
        decision_models.NonCheckpointDecisionChange
        | decision_models.CheckpointAcceptanceChange
        | decision_models.CoveredCompletionChange
    ),
) -> tuple[decision_models.ReleasedItemHold, ...]:
    """Evaluate commit-time release of unstarted items holds on the post-mutation snapshot."""

    if isinstance(change, decision_models.LOCAL_STATE_CHANGE_TYPES):
        return ()
    match change:
        case (
            decision_models.CompletionChange(work_item_id=finished_id)
            | decision_models.CoveredCompletionChange(work_item_id=finished_id)
        ):
            return _release_holds_after_item_finishes(snapshot, finished_id)
        case decision_models.WorkItemClosureChange(work_item_id=finished_id, terminal_state=terminal_state):
            return _released_holds_for_closure(snapshot, finished_id, terminal_state)
        case decision_models.MergedProposalChange(proposal=proposal_id):
            return _release_holds_after_item_finishes(snapshot, WorkItemId(proposal_id))
        case decision_models.CheckpointAcceptanceChange(work_item_id=item_id, checkpoint=checkpoint):
            accepted = work_models.CheckpointDependency(item_id, checkpoint)
            post_snapshot = replace(
                snapshot,
                accepted_checkpoints=snapshot.accepted_checkpoints | frozenset((accepted,)),
            )
            candidates = (
                item.work_item_id
                for item in post_snapshot.items
                if item.work_item_id != item_id and accepted in item.depends_on
            )
            return release_unstarted_holds(post_snapshot, candidates)
        case DefinitionRevisionDecision(work_item_id=item_id, definition=definition):
            post_snapshot = replace(
                snapshot,
                items=tuple(
                    replace(item, depends_on=definition.dependencies) if item.work_item_id == item_id else item
                    for item in snapshot.items
                ),
            )
            return release_unstarted_holds(post_snapshot, (item_id,))
        case decision_models.PlannedReplacementChange(relation=relation):
            post_snapshot = replace(
                snapshot,
                planned_replacements=(*snapshot.planned_replacements, relation),
            )
            return release_unstarted_holds(post_snapshot, (relation.affected_item,))
        case decision_models.ReplacementDispositionChange(disposition=disposition):
            post_snapshot = replace(
                snapshot,
                replacement_dispositions=(*snapshot.replacement_dispositions, disposition),
            )
            return release_unstarted_holds(post_snapshot, (disposition.affected_item,))
        case decision_models.ActivationChange() | decision_models.RejectedProposalChange():
            return ()
        case _ as unreachable:
            assert_never(unreachable)


def _accepted_transition_decision(
    snapshot: LedgerSnapshot,
    action: decision_models.NonCheckpointTransitionAction,
    now: datetime,
    change: decision_models.NonCheckpointDecisionChange,
    *,
    work_item_id: WorkItemId | None,
    outcome: str | None,
    evidence: str | None,
) -> decision_models.TransitionDecision:
    return decision_models.TransitionDecision(
        action,
        change,
        _build_transition_receipt(action, work_item_id, outcome or action.kind.value, evidence, now),
        released_holds_for_change(snapshot, change),
    )


def _accepted_checkpoint_decision(
    snapshot: LedgerSnapshot,
    action: decision_models.AcceptCheckpointAction,
    now: datetime,
    change: decision_models.CheckpointAcceptanceChange,
    *,
    work_item_id: WorkItemId,
) -> decision_models.CheckpointAcceptanceDecision:
    return decision_models.CheckpointAcceptanceDecision(
        action,
        change,
        _build_transition_receipt(action, work_item_id, action.kind.value, change.evidence, now),
        released_holds_for_change(snapshot, change),
    )


def _accepted_completion_decision(
    snapshot: LedgerSnapshot,
    action: decision_models.CompleteAction,
    now: datetime,
    change: decision_models.CoveredCompletionChange,
    *,
    work_item_id: WorkItemId,
    evidence: str,
) -> decision_models.CompletionAcceptanceDecision:
    return decision_models.CompletionAcceptanceDecision(
        action,
        change,
        _build_transition_receipt(action, work_item_id, action.kind.value, evidence, now),
        released_holds_for_change(snapshot, change),
    )


def _activate(
    snapshot: LedgerSnapshot, command: decision_models.ActivateCommand, now: datetime
) -> DecisionResult[
    decision_models.TransitionDecision,
    _ItemStartCode,
]:
    action = command.action
    value = command.value
    item_id = action.capability.subject
    item = _require_work_item(snapshot, item_id)
    if isinstance(item, DecisionFailure):
        return item
    if item.state != work_models.WorkState.READY:
        return DecisionFailure(
            DecisionFailureCode.ACTION_NOT_AVAILABLE, f"Item '{item.work_item_id}' is not ready for activation.", None
        )
    if bool(snapshot.unsatisfied_dependencies(item.depends_on)):
        return DecisionFailure(
            DecisionFailureCode.DEPENDENCY_NOT_SATISFIED, "Activation has unsatisfied prerequisites.", None
        )
    preparation = action.capability.preparation_authority
    definition = snapshot.definition(item.work_item_id)
    if (
        preparation is None
        or definition is None
        or (
            preparation.work_item_id,
            preparation.definition_revision,
            preparation.definition_digest,
        )
        != (item.work_item_id, definition.revision, definition.digest)
    ):
        return DecisionFailure(
            DecisionFailureCode.ACTION_NOT_AVAILABLE,
            "Activation requires the exact live preparation authority and definition pin.",
            None,
        )
    artifact = next(
        (candidate for candidate in snapshot.artifacts if candidate.artifact_ref_id == value.brief_artifact_ref_id),
        None,
    )
    if artifact is None or artifact.kind != work_models.ArtifactKind.BRIEF:
        return DecisionFailure(
            DecisionFailureCode.TRANSITION_INPUT_INVALID,
            "Activation requires one existing brief artifact reference.",
            FailureDetails(
                observed=(),
                mismatches=(),
                retry=RetryDisposition.CORRECT_INPUT,
                effect=EffectDisposition.UNCHANGED,
                changed_surfaces=(),
                alternatives=(),
            ),
        )
    return _accepted_transition_decision(
        snapshot,
        action,
        now,
        decision_models.ActivationChange(
            item.work_item_id,
            item.state,
            value.attempt,
            value.brief_artifact_ref_id,
            value.branch,
            value.base_revision,
            value.owner,
        ),
        work_item_id=item.work_item_id,
        outcome=None,
        evidence=None,
    )


def _invalid_unblocker(message: str) -> DecisionFailure[Literal[DecisionFailureCode.TRANSITION_INPUT_INVALID]]:
    return DecisionFailure(
        DecisionFailureCode.TRANSITION_INPUT_INVALID,
        f"{message} The ledger is unchanged.",
        FailureDetails(
            observed=(),
            mismatches=(),
            retry=RetryDisposition.CORRECT_INPUT,
            effect=EffectDisposition.UNCHANGED,
            changed_surfaces=(),
            alternatives=(),
        ),
    )


def _hold_unblocker(
    snapshot: LedgerSnapshot,
    item: work_models.WorkItem,
    unblocker: work_models.Unblocker,
) -> DecisionResult[
    work_models.Unblocker,
    Literal[DecisionFailureCode.ITEM_DEFINITION_INVALID, DecisionFailureCode.TRANSITION_INPUT_INVALID],
]:
    """Accept exactly one named unblocker for holding ``item``, or reject it with the ledger unchanged."""

    match unblocker:
        case work_models.WaitingForItemsToFinish(items=items):
            if not items or len(set(items)) != len(items):
                return _invalid_unblocker("Waiting for items to finish names one or more distinct items.")
            definition = snapshot.definition(item.work_item_id)
            if definition is None:
                return DecisionFailure(
                    DecisionFailureCode.ITEM_DEFINITION_INVALID,
                    "The held item has no current definition.",
                    None,
                )
            accepted = frozenset(work_models.dependency_item(target) for target in definition.definition.dependencies)
            outside = tuple(str(value) for value in items if value not in accepted)
            if outside:
                next_step = (
                    "Continue independent work and ask the human how to account for any uncovered obligation."
                    if item.has_started
                    else "Record the exact whole-item prerequisites through a human-authorized definition revision before starting."
                )
                return _invalid_unblocker(
                    f"Item '{item.work_item_id}' cannot wait for {', '.join(outside)} without those accepted "
                    f"prerequisites. {next_step}"
                )
            return unblocker
        case (
            work_models.WaitingForHumanDecision(question=text) | work_models.WaitingForOutsideCondition(condition=text)
        ):
            if not text.strip():
                return _invalid_unblocker("A human-decision question or outside condition must state its text.")
            return unblocker
        case _ as unreachable:
            assert_never(unreachable)


def decision_batch_unblocker(decisions: tuple[work_models.PauseDecision, ...]) -> work_models.WaitingForHumanDecision:
    """Name the human decision a structured pause waits for: the answers to its pending batch.

    The batch's own questions stay in its receipt and every surface shows them beside this single-line question.
    """

    identities = ", ".join(str(decision.decision_id) for decision in decisions)
    noun = "decision" if len(decisions) == 1 else "decisions"
    return work_models.WaitingForHumanDecision(
        f"What does a human answer for the pending {noun} {identities} recorded with this pause?"
    )


def _pause_or_block(
    snapshot: LedgerSnapshot,
    command: decision_models.PauseCommand | decision_models.BlockCommand,
    now: datetime,
) -> DecisionResult[
    decision_models.TransitionDecision,
    Literal[
        DecisionFailureCode.ACTION_NOT_AVAILABLE,
        DecisionFailureCode.ATTEMPT_NOT_FOUND,
        DecisionFailureCode.ITEM_DEFINITION_INVALID,
        DecisionFailureCode.TRANSITION_INPUT_INVALID,
    ],
]:
    action = command.action
    attempt_id = action.capability.subject
    item = _require_attempt_item(snapshot, attempt_id)
    if isinstance(item, DecisionFailure):
        return item
    if item.state != work_models.WorkState.ACTIVE:
        return DecisionFailure(DecisionFailureCode.ACTION_NOT_AVAILABLE, "The named attempt is not active.", None)
    match command:
        case decision_models.PauseCommand(value=value):
            match value:
                case work_models.PlainPauseInput(unblocker=requested):
                    unblocker = _hold_unblocker(snapshot, item, requested)
                    if isinstance(unblocker, DecisionFailure):
                        return unblocker
                case work_models.DecisionBatchInput(decisions=decisions):
                    unblocker = decision_batch_unblocker(decisions)
                case _ as unreachable:
                    assert_never(unreachable)
            change: decision_models.NonCheckpointDecisionChange = decision_models.AttemptStateChange(
                item.work_item_id,
                item.state,
                work_models.WorkState.PAUSED,
                attempt_id,
                work_models.AttemptState.ACTIVE,
                work_models.AttemptState.PAUSED,
                value,
                unblocker,
            )
            evidence: str | None = value.reason
        case decision_models.BlockCommand(value=value):
            unblocker = _hold_unblocker(snapshot, item, value.unblocker)
            if isinstance(unblocker, DecisionFailure):
                return unblocker
            change = decision_models.BlockAttemptChange(
                item.work_item_id,
                item.state,
                attempt_id,
                work_models.AttemptState.ACTIVE,
                unblocker,
            )
            evidence = None
        case _ as unreachable:
            assert_never(unreachable)
    return _accepted_transition_decision(
        snapshot,
        action,
        now,
        change,
        work_item_id=item.work_item_id,
        outcome=None,
        evidence=evidence,
    )


def _fence_retained_attempt_authority(
    snapshot: LedgerSnapshot,
    attempt: AttemptId,
) -> decision_models.AttemptAuthorityChange | None:
    authority = next((value for value in snapshot.attempt_authorities if value.attempt == attempt), None)
    if authority is None:
        return None
    return decision_models.AttemptAuthorityChange(
        authority,
        replace(authority, lease_id=None, generation=authority.generation + 1),
    )


def _complete(
    snapshot: LedgerSnapshot,
    command: decision_models.CompleteCommand | decision_models.CoveredCompleteCommand,
    now: datetime,
) -> DecisionResult[
    decision_models.TransitionDecision | decision_models.CompletionAcceptanceDecision,
    Literal[
        DecisionFailureCode.ACTION_NOT_AVAILABLE,
        DecisionFailureCode.ATTEMPT_NOT_FOUND,
        DecisionFailureCode.HISTORY_RECORD_EXISTS,
        DecisionFailureCode.ITEM_DEFINITION_STALE,
        DecisionFailureCode.REPLACEMENT_STALE,
        DecisionFailureCode.TRANSITION_INPUT_INVALID,
    ],
]:
    action = command.action
    attempt_id = action.capability.subject
    item = _require_attempt_item(snapshot, attempt_id)
    if isinstance(item, DecisionFailure):
        return item
    if item.state not in {work_models.WorkState.ACTIVE, work_models.WorkState.PAUSED, work_models.WorkState.REVIEW}:
        return DecisionFailure(
            DecisionFailureCode.ACTION_NOT_AVAILABLE, "The named attempt is neither active, paused nor in review.", None
        )
    if item.state == work_models.WorkState.PAUSED and isinstance(command, decision_models.CompleteCommand):
        return DecisionFailure(
            DecisionFailureCode.ACTION_NOT_AVAILABLE,
            "A paused attempt requires reviewed continuing work evidence.",
            None,
        )
    if _definition_stale(snapshot, item):
        return DecisionFailure(
            DecisionFailureCode.ITEM_DEFINITION_STALE,
            "The attempt has not accepted the item's current definition.",
            None,
        )
    replacement = snapshot.current_replacement(item.work_item_id)
    if (
        replacement is not None
        and snapshot.replacement_disposition(item.work_item_id, replacement.relation_revision) is None
    ):
        return DecisionFailure(
            DecisionFailureCode.REPLACEMENT_STALE,
            "Terminal completion requires the current planned replacement to be resolved.",
            None,
        )
    if item.work_item_id in snapshot.history_items:
        return DecisionFailure(
            DecisionFailureCode.HISTORY_RECORD_EXISTS, f"History already contains '{item.work_item_id}'.", None
        )
    authority_change = _fence_retained_attempt_authority(snapshot, attempt_id)
    match command:
        case decision_models.CompleteCommand():
            return DecisionFailure(
                DecisionFailureCode.TRANSITION_INPUT_INVALID,
                "Terminal completion requires a protected candidate and independent review evidence.",
                None,
            )
        case decision_models.CoveredCompleteCommand():
            value = command.value
            attempt = snapshot.attempt(attempt_id)
            candidate_available = (
                attempt is not None
                and attempt.state == work_models.AttemptState.REVIEW
                and attempt.protected_candidate_revision == value.candidate
            ) or (
                attempt is not None
                and attempt.state in {work_models.AttemptState.ACTIVE, work_models.AttemptState.PAUSED}
            )
            if (
                tuple(row.history_id for row in value.packages) != snapshot.checkpoint_history_ids
                or attempt is None
                or not candidate_available
            ):
                return DecisionFailure(
                    DecisionFailureCode.TRANSITION_INPUT_INVALID,
                    "Covered completion requires the protected candidate and complete authoritative checkpoint history.",
                    None,
                )
            if (
                value.accounting is not None
                and (failure := _completion_obligations(snapshot, item.work_item_id, value.accounting)) is not None
            ):
                return failure
            covered_change = decision_models.CoveredCompletionChange(
                item.work_item_id,
                attempt_id,
                item.state,
                attempt.state,
                value.candidate,
                value.evidence,
                authority_change,
            )
            return _accepted_completion_decision(
                snapshot,
                action,
                now,
                covered_change,
                work_item_id=item.work_item_id,
                evidence=value.evidence,
            )
        case _ as unreachable:
            assert_never(unreachable)


def _completion_obligations(
    snapshot: LedgerSnapshot, item_id: WorkItemId, accounting: work_models.CompletionAccounting
) -> DecisionFailure[Literal[DecisionFailureCode.TRANSITION_INPUT_INVALID]] | None:
    definition = snapshot.definition(item_id)
    if definition is None:
        return _completion_accounting_failure(item_id, "The current obligation definition is unavailable.")
    expected = {row.obligation_id for row in definition.definition.obligations}
    counts = Counter(row.obligation_id for row in accounting.obligations)
    claimed = set(counts)
    repeated = {identity for identity, count in counts.items() if count > 1}
    if expected != claimed or repeated:
        return _completion_accounting_failure(
            item_id,
            "Account for each current obligation exactly once. "
            f"Missing: {', '.join(sorted(expected - claimed)) or 'none'}. "
            f"Unknown: {', '.join(sorted(claimed - expected)) or 'none'}. "
            f"Repeated: {', '.join(sorted(repeated)) or 'none'}.",
        )
    for receiver in work_models.completion_receivers(accounting):
        current = snapshot.definition(receiver.item_id)
        if (
            receiver.item_id == item_id
            or snapshot.work_item(receiver.item_id) is None
            or current is None
            or (current.revision, current.digest) != (receiver.definition_revision, receiver.definition_digest)
            or not any(row.obligation_id == receiver.obligation_id for row in current.definition.obligations)
        ):
            return _completion_accounting_failure(
                item_id,
                f"Receiving obligation '{receiver.obligation_id}' on item '{receiver.item_id}' does not match a live "
                f"definition at revision {receiver.definition_revision} with digest {receiver.definition_digest}. "
                f"Read pinboard_item_status operation item and pinboard_item_definition operation current for "
                f"'{receiver.item_id}' using the same roots, then record the human-authorized disposition.",
            )
    return None


def _completion_accounting_failure(
    item_id: WorkItemId, message: str
) -> DecisionFailure[Literal[DecisionFailureCode.TRANSITION_INPUT_INVALID]]:
    return DecisionFailure(
        DecisionFailureCode.TRANSITION_INPUT_INVALID,
        message,
        FailureDetails(
            observed=(FailureFact("item_id", str(item_id)),),
            mismatches=(),
            retry=RetryDisposition.CORRECT_INPUT,
            effect=EffectDisposition.UNCHANGED,
            changed_surfaces=(),
            alternatives=(),
        ),
    )


SUPERSEDED_DEPENDENCY_RECOVERY = (
    "With human authority, revise each unstarted dependent to wait for the whole replacement item. "
    "For a started dependent, ask the human how to resolve its existing wait and unfinished work."
)


def superseded_attempt_closure(
    snapshot: LedgerSnapshot,
    item: work_models.WorkItem,
    replacement: work_models.PlannedReplacement | None,
) -> DecisionResult[
    decision_models.SupersededAttemptClosure | None,
    Literal[
        DecisionFailureCode.ACTION_NOT_AVAILABLE,
        DecisionFailureCode.LIVE_DEPENDENTS,
        DecisionFailureCode.REPLACEMENT_INVALID,
    ],
]:
    if (
        replacement is None
        or replacement.replacement_item in snapshot.dropped_item_ids
        or (
            snapshot.work_item(replacement.replacement_item) is None
            and replacement.replacement_item not in snapshot.history_items
        )
    ):
        return DecisionFailure(
            DecisionFailureCode.REPLACEMENT_INVALID,
            f"Closing '{item.work_item_id}' as superseded requires an unresolved current planned replacement "
            "to an existing non-dropped item. Record or correct that replacement before closing; "
            "the ledger is unchanged.",
            None,
        )
    live_dependents = tuple(
        str(dependent.work_item_id)
        for dependent in snapshot.items
        if any(work_models.dependency_item(target) == item.work_item_id for target in dependent.depends_on)
    )
    if live_dependents:
        return DecisionFailure(
            DecisionFailureCode.LIVE_DEPENDENTS,
            f"Live items still depend on '{item.work_item_id}': {', '.join(live_dependents)}. "
            f"The planned replacement is '{replacement.replacement_item}'. {SUPERSEDED_DEPENDENCY_RECOVERY} "
            "The ledger is unchanged.",
            FailureDetails(
                observed=(
                    FailureFact("affected_item", str(item.work_item_id)),
                    FailureFact("replacement_item", str(replacement.replacement_item)),
                    FailureFact("live_dependents", ", ".join(live_dependents)),
                ),
                mismatches=(),
                retry=RetryDisposition.CORRECT_INPUT,
                effect=EffectDisposition.UNCHANGED,
                changed_surfaces=(),
                alternatives=(),
            ),
        )
    if item.attempt is not None:
        attempt = snapshot.attempts_by_id().get(item.attempt)
        if attempt is None or attempt.state not in {
            work_models.AttemptState.PAUSED,
            work_models.AttemptState.BLOCKED,
        }:
            return DecisionFailure(
                DecisionFailureCode.ACTION_NOT_AVAILABLE,
                "Only a preserved paused or blocked attempt can close as superseded.",
                None,
            )
        return decision_models.SupersededAttemptClosure(
            item.attempt, attempt.state, _fence_retained_attempt_authority(snapshot, item.attempt)
        )
    return None


def _close(
    snapshot: LedgerSnapshot, command: decision_models.CloseCommand, now: datetime
) -> DecisionResult[
    decision_models.TransitionDecision,
    Literal[
        DecisionFailureCode.ACTION_NOT_AVAILABLE,
        DecisionFailureCode.HISTORY_RECORD_EXISTS,
        DecisionFailureCode.ITEM_NOT_FOUND,
        DecisionFailureCode.LIVE_DEPENDENTS,
        DecisionFailureCode.REPLACEMENT_INVALID,
        DecisionFailureCode.REPLACEMENT_STALE,
    ],
]:
    action = command.action
    value = command.value
    item_id = action.capability.subject
    item = _require_work_item(snapshot, item_id)
    if isinstance(item, DecisionFailure):
        return item
    match item.state:
        case work_models.WorkState.READY | work_models.WorkState.PAUSED | work_models.WorkState.BLOCKED:
            pass
        case work_models.WorkState.ACTIVE | work_models.WorkState.REVIEW:
            return DecisionFailure(
                DecisionFailureCode.ACTION_NOT_AVAILABLE, "Active or review work requires the acceptance path.", None
            )
        case _ as unreachable:
            assert_never(unreachable)
    replacement = snapshot.unresolved_replacement(item.work_item_id)
    if value.outcome == work_models.DirectCloseOutcome.DONE and replacement is not None:
        return DecisionFailure(
            DecisionFailureCode.REPLACEMENT_STALE,
            f"Item '{item_id}' has an unresolved planned replacement '{replacement.replacement_item}'. "
            "Use the superseded outcome once any live dependents have been resolved. "
            f"{SUPERSEDED_DEPENDENCY_RECOVERY} The ledger is unchanged.",
            None,
        )
    if item.attempt is not None and value.outcome != work_models.DirectCloseOutcome.SUPERSEDED:
        return DecisionFailure(
            DecisionFailureCode.ACTION_NOT_AVAILABLE,
            "An accepted attempt must resume and follow its review path; changing accepted semantics requires item "
            "revision and rebind.",
            None,
        )
    attempt_closure = None
    if value.outcome == work_models.DirectCloseOutcome.SUPERSEDED:
        attempt_closure = superseded_attempt_closure(snapshot, item, replacement)
        if isinstance(attempt_closure, DecisionFailure):
            return attempt_closure
    if item.work_item_id in snapshot.history_items:
        return DecisionFailure(
            DecisionFailureCode.HISTORY_RECORD_EXISTS, f"History already contains '{item.work_item_id}'.", None
        )
    match value.outcome:
        case work_models.DirectCloseOutcome.DONE:
            terminal_state = work_models.CloseOutcome.DONE
        case work_models.DirectCloseOutcome.SUPERSEDED:
            terminal_state = work_models.CloseOutcome.SUPERSEDED
        case _ as unreachable:
            assert_never(unreachable)
    return _accepted_transition_decision(
        snapshot,
        action,
        now,
        decision_models.WorkItemClosureChange(
            item.work_item_id, item.state, terminal_state, value.reason, value.human_decision, attempt_closure
        ),
        work_item_id=item.work_item_id,
        outcome=terminal_state.value,
        evidence=value.reason,
    )


def _resolve_pause_decisions(
    pending: work_models.PendingDecisionBatch | None,
    value: work_models.ResumeInput | work_models.ResolveDecisionsInput,
) -> DecisionResult[work_models.ResolvedPauseDecisions | None, Literal[DecisionFailureCode.TRANSITION_INPUT_INVALID]]:
    if pending is None:
        if isinstance(value, work_models.ResolveDecisionsInput):
            return DecisionFailure(
                DecisionFailureCode.TRANSITION_INPUT_INVALID,
                "This item has no pending decision batch; use a plain resume payload. The ledger is unchanged.",
                None,
            )
        return None
    resolutions = value.resolutions if isinstance(value, work_models.ResolveDecisionsInput) else ()
    answered = {resolution.decision_id for resolution in resolutions}
    for decision in pending.decisions:
        if decision.decision_id not in answered:
            return DecisionFailure(
                DecisionFailureCode.TRANSITION_INPUT_INVALID,
                f"Decision '{decision.decision_id}' is unresolved. Provide the human's answer or an explicit "
                "deferral with a reopening condition in the resume payload; the ledger is unchanged.",
                None,
            )
    expected = {decision.decision_id for decision in pending.decisions}
    if answered != expected:
        unknown = next(identity for identity in answered if identity not in expected)
        return DecisionFailure(
            DecisionFailureCode.TRANSITION_INPUT_INVALID,
            f"Decision '{unknown}' does not belong to the pending batch; the ledger is unchanged.",
            None,
        )
    return work_models.ResolvedPauseDecisions(pending.pause_history_id, resolutions)


def _check_amendment_supersessions(
    attempt: work_models.AttemptRecord | None,
    replacement: ArtifactRefId | None,
    supersessions: tuple[work_models.AmendmentSupersession, ...],
) -> DecisionFailure[Literal[DecisionFailureCode.TRANSITION_INPUT_INVALID]] | None:
    if not supersessions:
        return None
    if attempt is None or replacement is None or replacement == attempt.brief_artifact_ref_id:
        return DecisionFailure(
            DecisionFailureCode.TRANSITION_INPUT_INVALID,
            "Superseding amendments requires replacing this attempt's accepted brief.",
            None,
        )
    seen: set[HistoryId] = set()
    current = frozenset(attempt.current_amendment_ids)
    for value in supersessions:
        if value.history_id in seen:
            message = f"Amendment history {value.history_id} was selected more than once."
        elif value.history_id not in current:
            message = f"Amendment history {value.history_id} is not a current approval on attempt '{attempt.attempt}'."
        elif "\x00" in value.human_decision or not value.human_decision.strip():
            message = (
                "Provide the human's exact superseding words without NUL characters in "
                f"supersessions.human_decision for amendment history {value.history_id}."
            )
        else:
            seen.add(value.history_id)
            continue
        return DecisionFailure(
            DecisionFailureCode.TRANSITION_INPUT_INVALID,
            f"{message} Read current approvals with pinboard_attempt_inspect before selecting supersessions.",
            None,
        )
    return None


def _resume_attempt_change(
    snapshot: LedgerSnapshot,
    item: work_models.WorkItem,
    attempt: work_models.AttemptRecord,
    value: work_models.ResumeInput | work_models.ResolveDecisionsInput,
    resolved_decisions: work_models.ResolvedPauseDecisions | None,
) -> DecisionResult[decision_models.ResumeAttemptChange, Literal[DecisionFailureCode.TRANSITION_INPUT_INVALID]]:
    current = attempt.brief_artifact_ref_id
    if current is None:
        return DecisionFailure(
            DecisionFailureCode.TRANSITION_INPUT_INVALID,
            "Resuming this attempt requires its accepted brief reference.",
            None,
        )
    replacement = value.brief_artifact_ref_id
    if (failure := _check_amendment_supersessions(attempt, replacement, value.supersessions)) is not None:
        return failure
    revised_brief: decision_models.RevisedAttemptBrief | None = None
    if replacement is not None and replacement != current:
        if not any(
            candidate.artifact_ref_id == replacement and candidate.kind == work_models.ArtifactKind.BRIEF
            for candidate in snapshot.artifacts
        ):
            return DecisionFailure(
                DecisionFailureCode.TRANSITION_INPUT_INVALID,
                "Resuming with a revised brief requires one existing brief artifact reference.",
                None,
            )
        definition = snapshot.definition(item.work_item_id)
        if definition is None:
            return DecisionFailure(
                DecisionFailureCode.TRANSITION_INPUT_INVALID,
                "Resuming with a revised brief requires the item's accepted definition.",
                None,
            )
        revised_brief = decision_models.RevisedAttemptBrief(
            replacement, definition.revision, definition.digest, value.supersessions
        )
    return decision_models.ResumeAttemptChange(
        item.work_item_id,
        item.state,
        attempt.attempt,
        work_models.AttemptState.PAUSED
        if item.state == work_models.WorkState.PAUSED
        else work_models.AttemptState.BLOCKED,
        current if revised_brief is None else revised_brief.artifact_ref_id,
        revised_brief,
        resolved_decisions,
    )


def _resume(
    snapshot: LedgerSnapshot, command: decision_models.ResumeCommand, now: datetime
) -> DecisionResult[
    decision_models.TransitionDecision,
    _ItemStartCode,
]:
    action = command.action
    value = command.value
    item_id = action.capability.subject
    item = _require_work_item(snapshot, item_id)
    if isinstance(item, DecisionFailure):
        return item
    if item.state not in {work_models.WorkState.PAUSED, work_models.WorkState.BLOCKED}:
        return DecisionFailure(
            DecisionFailureCode.ACTION_NOT_AVAILABLE, f"Item '{item.work_item_id}' is not paused or blocked.", None
        )
    if not snapshot.resume_available(item):
        if snapshot.unsatisfied_dependencies(item.depends_on):
            return DecisionFailure(
                DecisionFailureCode.DEPENDENCY_NOT_SATISFIED,
                f"Item '{item.work_item_id}' still has an unsatisfied prerequisite.",
                None,
            )
        return DecisionFailure(
            DecisionFailureCode.ACTION_NOT_AVAILABLE,
            f"Item '{item.work_item_id}' has an unresolved planned replacement.",
            None,
        )
    attempt = None if item.attempt is None else snapshot.attempt(item.attempt)
    pending = None if attempt is None else attempt.pending_decision_batch
    resolved_decisions = _resolve_pause_decisions(pending, value)
    if isinstance(resolved_decisions, DecisionFailure):
        return resolved_decisions
    if attempt is None:
        if item.attempt is not None or value.brief_artifact_ref_id is not None or value.supersessions:
            return DecisionFailure(
                DecisionFailureCode.TRANSITION_INPUT_INVALID,
                "Resuming with a revised brief or superseding approvals requires an existing attempt.",
                None,
            )
        change: decision_models.NonCheckpointDecisionChange = decision_models.WorkItemStateChange(
            item.work_item_id, item.state, work_models.WorkState.READY
        )
    else:
        resumed = _resume_attempt_change(snapshot, item, attempt, value, resolved_decisions)
        if isinstance(resumed, DecisionFailure):
            return resumed
        change = resumed
    return _accepted_transition_decision(
        snapshot,
        action,
        now,
        change,
        work_item_id=item.work_item_id,
        outcome=None,
        evidence=None,
    )


def _rebind_attempt(
    snapshot: LedgerSnapshot,
    command: decision_models.RebindAttemptCommand,
    now: datetime,
) -> DecisionResult[decision_models.TransitionDecision, AttemptDecisionCode]:
    action = command.action
    value = command.value
    attempt_id = action.capability.subject
    item = snapshot.work_item_for_attempt(attempt_id)
    attempt = snapshot.attempt(attempt_id)
    if item is None or attempt is None:
        return DecisionFailure(DecisionFailureCode.ATTEMPT_NOT_FOUND, f"Attempt '{attempt_id}' does not exist.", None)
    match item.state:
        case work_models.WorkState.ACTIVE:
            expected_attempt_state = work_models.AttemptState.ACTIVE
        case work_models.WorkState.PAUSED:
            expected_attempt_state = work_models.AttemptState.PAUSED
        case work_models.WorkState.READY | work_models.WorkState.BLOCKED | work_models.WorkState.REVIEW:
            return DecisionFailure(
                DecisionFailureCode.ACTION_NOT_AVAILABLE,
                "Only an active or paused attempt can be rebound.",
                None,
            )
        case _ as unreachable:
            assert_never(unreachable)
    if attempt.state != expected_attempt_state:
        return DecisionFailure(
            DecisionFailureCode.ACTION_NOT_AVAILABLE,
            "Only an active or paused attempt can be rebound.",
            None,
        )
    definition = snapshot.definition(item.work_item_id)
    if definition is None or attempt.accepted_scope_revision is None or attempt.accepted_scope_digest is None:
        return DecisionFailure(
            DecisionFailureCode.ITEM_DEFINITION_STALE,
            "The attempt has no accepted definition identity to replace.",
            None,
        )
    artifact = next(
        (candidate for candidate in snapshot.artifacts if candidate.artifact_ref_id == value.brief_artifact_ref_id),
        None,
    )
    if artifact is None or artifact.kind != work_models.ArtifactKind.BRIEF:
        return DecisionFailure(
            DecisionFailureCode.TRANSITION_INPUT_INVALID,
            "Rebinding requires one existing brief artifact reference.",
            None,
        )
    if (
        failure := _check_amendment_supersessions(attempt, value.brief_artifact_ref_id, value.supersessions)
    ) is not None:
        return failure
    authorities = tuple(candidate for candidate in snapshot.attempt_authorities if candidate.attempt == attempt_id)
    if len(authorities) > 1:
        return DecisionFailure(
            DecisionFailureCode.ATTEMPT_AUTHORITY_REQUIRED,
            "Rebinding cannot proceed when more than one attempt-authority record exists.",
            None,
        )
    authority_change = (
        None
        if not authorities
        else decision_models.AttemptAuthorityChange(
            authorities[0],
            replace(authorities[0], lease_id=None, generation=authorities[0].generation + 1),
        )
    )
    # A paused attempt's latest receipt is its only readable pause reason, so the rebind receipt carries it forward;
    # its current unblocker is copied forward unchanged the same way.
    paused = expected_attempt_state == work_models.AttemptState.PAUSED
    carried_pause_reason = attempt.pause_reason if paused else None
    carried_unblocker = item.unblocker if paused else None
    if paused and carried_unblocker is None:
        return DecisionFailure(
            DecisionFailureCode.ACTION_NOT_AVAILABLE,
            "The paused attempt records no current unblocker to carry forward.",
            None,
        )
    return _accepted_transition_decision(
        snapshot,
        action,
        now,
        decision_models.RebindAttemptChange(
            item.work_item_id,
            attempt_id,
            expected_attempt_state,
            value.branch,
            value.base_revision,
            value.brief_artifact_ref_id,
            definition.revision,
            definition.digest,
            authority_change,
            carried_unblocker,
            value.supersessions,
        ),
        work_item_id=item.work_item_id,
        outcome=None,
        evidence=carried_pause_reason,
    )


def _submit_review(
    snapshot: LedgerSnapshot, command: decision_models.SubmitReviewCommand, now: datetime
) -> DecisionResult[
    decision_models.TransitionDecision,
    Literal[
        DecisionFailureCode.ACTION_NOT_AVAILABLE,
        DecisionFailureCode.ATTEMPT_NOT_FOUND,
        DecisionFailureCode.ITEM_DEFINITION_STALE,
    ],
]:
    action = command.action
    value = command.value
    attempt_id = action.capability.subject
    item = _require_attempt_item(snapshot, attempt_id)
    if isinstance(item, DecisionFailure):
        return item
    if item.state != work_models.WorkState.ACTIVE:
        return DecisionFailure(
            DecisionFailureCode.ACTION_NOT_AVAILABLE, "Only an active attempt can be submitted for review.", None
        )
    if _definition_stale(snapshot, item):
        return DecisionFailure(
            DecisionFailureCode.ITEM_DEFINITION_STALE,
            "The attempt has not accepted the item's current definition.",
            None,
        )
    attempt = snapshot.attempt(attempt_id)
    if attempt is None:
        return DecisionFailure(DecisionFailureCode.ATTEMPT_NOT_FOUND, f"Attempt '{attempt_id}' does not exist.", None)
    return _accepted_transition_decision(
        snapshot,
        action,
        now,
        decision_models.ReviewSubmissionChange(
            item.work_item_id,
            attempt_id,
            value.candidate,
            now,
        ),
        work_item_id=item.work_item_id,
        outcome=None,
        evidence=None,
    )


def _refresh_base(
    snapshot: LedgerSnapshot,
    command: decision_models.RefreshBaseCommand,
    now: datetime,
) -> DecisionResult[
    decision_models.TransitionDecision,
    Literal[
        DecisionFailureCode.ACTION_NOT_AVAILABLE,
        DecisionFailureCode.ATTEMPT_AUTHORITY_REQUIRED,
        DecisionFailureCode.ATTEMPT_NOT_FOUND,
        DecisionFailureCode.ITEM_DEFINITION_STALE,
        DecisionFailureCode.TRANSITION_INPUT_INVALID,
    ],
]:
    action = command.action
    value = command.value
    attempt_id = action.capability.subject
    item = _require_review_item(snapshot, attempt_id, "Only an attempt in review can refresh its base revision.")
    if isinstance(item, DecisionFailure):
        return item
    if _definition_stale(snapshot, item):
        return DecisionFailure(
            DecisionFailureCode.ITEM_DEFINITION_STALE,
            "The attempt has not accepted the item's current definition.",
            None,
        )
    if not _replacement_resolved(snapshot, item.work_item_id):
        return DecisionFailure(
            DecisionFailureCode.ACTION_NOT_AVAILABLE,
            "Base refresh is unavailable while a planned replacement for this item remains unresolved.",
            None,
        )
    attempt = snapshot.attempt(attempt_id)
    if attempt is None or attempt.protected_candidate_revision is None:
        return DecisionFailure(
            DecisionFailureCode.TRANSITION_INPUT_INVALID,
            "Base refresh requires an exact current protected candidate.",
            None,
        )
    carried_brief_review = (
        None if attempt.brief_artifact_ref_id is None else snapshot.brief_review_binding(attempt.brief_artifact_ref_id)
    )
    if attempt.requires_brief_review and carried_brief_review is None:
        return DecisionFailure(
            DecisionFailureCode.TRANSITION_INPUT_INVALID,
            "Base refresh requires an accepted ready brief review binding for this cross-boundary brief.",
            None,
        )
    authorities = tuple(candidate for candidate in snapshot.attempt_authorities if candidate.attempt == attempt_id)
    if len(authorities) > 1:
        return DecisionFailure(
            DecisionFailureCode.ATTEMPT_AUTHORITY_REQUIRED,
            "Base refresh cannot proceed when more than one attempt-authority record exists.",
            None,
        )
    authority_change = (
        None
        if not authorities
        else decision_models.AttemptAuthorityChange(
            authorities[0],
            replace(authorities[0], lease_id=None, generation=authorities[0].generation + 1),
        )
    )
    return _accepted_transition_decision(
        snapshot,
        action,
        now,
        decision_models.RefreshBaseChange(
            item.work_item_id,
            attempt_id,
            value.new_base_revision,
            attempt.protected_candidate_revision,
            value.candidate,
            value.prior_candidate_review_ref_id,
            now,
            authority_change,
            carried_brief_review,
        ),
        work_item_id=item.work_item_id,
        outcome=None,
        evidence=None,
    )


def _return_for_correction(
    snapshot: LedgerSnapshot,
    command: decision_models.ReturnForCorrectionCommand,
    now: datetime,
) -> DecisionResult[
    decision_models.TransitionDecision,
    Literal[
        DecisionFailureCode.ACTION_NOT_AVAILABLE,
        DecisionFailureCode.ATTEMPT_AUTHORITY_REQUIRED,
        DecisionFailureCode.ATTEMPT_NOT_FOUND,
        DecisionFailureCode.TRANSITION_INPUT_INVALID,
    ],
]:
    action = command.action
    value = command.value
    attempt_id = action.capability.subject
    item = _require_review_item(snapshot, attempt_id, "Only an attempt in review can be returned for correction.")
    if isinstance(item, DecisionFailure):
        return item
    authorities = tuple(candidate for candidate in snapshot.attempt_authorities if candidate.attempt == attempt_id)
    if len(authorities) != 1:
        return DecisionFailure(
            DecisionFailureCode.ATTEMPT_AUTHORITY_REQUIRED,
            "Returning a review requires exactly one current attempt-authority record to fence.",
            None,
        )
    authority = authorities[0]
    attempt = snapshot.attempt(attempt_id)
    if attempt is None or attempt.protected_candidate_revision is None:
        return DecisionFailure(
            DecisionFailureCode.TRANSITION_INPUT_INVALID,
            "Returning a review requires the exact protected candidate.",
            None,
        )
    if value.consolidation_required and value.consolidation_decision is None:
        message = (
            "Repeated correction returns require an explicit consolidation_decision "
            "(kind='consolidate' with seam and target_owner, or kind='patch-forward' with reason)."
        )
        if value.diagnostic_summary:
            message = f"{message} {value.diagnostic_summary}"
        return DecisionFailure(
            DecisionFailureCode.TRANSITION_INPUT_INVALID,
            message,
            FailureDetails(
                observed=(),
                mismatches=(),
                retry=RetryDisposition.CORRECT_INPUT,
                effect=EffectDisposition.UNCHANGED,
                changed_surfaces=(),
                alternatives=(),
            ),
        )
    authority_change = decision_models.AttemptAuthorityChange(
        authority,
        replace(authority, lease_id=None, generation=authority.generation + 1),
    )
    return _accepted_transition_decision(
        snapshot,
        action,
        now,
        decision_models.ReviewReturnChange(
            item.work_item_id,
            attempt_id,
            attempt.protected_candidate_revision,
            authority_change,
            value.reason,
            value.consolidation_decision,
        ),
        work_item_id=item.work_item_id,
        outcome=None,
        evidence=value.reason,
    )


def _amendable_attempt_state(state: work_models.AttemptState) -> decision_models.AmendableAttemptState | None:
    """Return the state an amendment can be recorded in, or None for a held or finished attempt."""
    match state:
        case work_models.AttemptState.ACTIVE | work_models.AttemptState.REVIEW:
            return state
        case work_models.AttemptState.PAUSED | work_models.AttemptState.BLOCKED | work_models.AttemptState.DONE:
            return None
        case _ as unreachable:
            assert_never(unreachable)


def _record_amendment(
    snapshot: LedgerSnapshot,
    command: decision_models.RecordAmendmentCommand,
    now: datetime,
) -> DecisionResult[decision_models.TransitionDecision, AttemptDecisionCode]:
    action = command.action
    value = command.value
    attempt_id = action.capability.subject
    item = _require_attempt_item(snapshot, attempt_id)
    if isinstance(item, DecisionFailure):
        return item
    attempt = snapshot.attempt(attempt_id)
    amended_state = None if attempt is None else _amendable_attempt_state(attempt.state)
    if (
        item.state not in {work_models.WorkState.ACTIVE, work_models.WorkState.REVIEW}
        or attempt is None
        or amended_state is None
    ):
        return DecisionFailure(
            DecisionFailureCode.ACTION_NOT_AVAILABLE,
            "Only an active attempt or an attempt in review can record an amendment.",
            None,
        )
    if _definition_stale(snapshot, item):
        return DecisionFailure(
            DecisionFailureCode.ITEM_DEFINITION_STALE,
            "The attempt has not accepted the item's current definition.",
            None,
        )
    if not _replacement_resolved(snapshot, item.work_item_id):
        return DecisionFailure(
            DecisionFailureCode.ACTION_NOT_AVAILABLE,
            "An unresolved planned replacement withholds amendments until it is withdrawn or temporarily retained.",
            None,
        )
    if not (value.change.strip() and value.reason.strip() and value.human_decision.strip()):
        return DecisionFailure(
            DecisionFailureCode.TRANSITION_INPUT_INVALID,
            "An amendment requires a nonempty change, reason and the human's exact authorizing words.",
            None,
        )
    if attempt.brief_artifact_ref_id is None:
        return DecisionFailure(
            DecisionFailureCode.ITEM_DEFINITION_STALE,
            "The attempt has no accepted brief reference to bind the amendment to.",
            None,
        )
    authority_change: decision_models.AttemptAuthorityChange | None = None
    cleared = value.cleared_submission
    if amended_state == work_models.AttemptState.REVIEW:
        if cleared is None or cleared.candidate != attempt.protected_candidate_revision:
            return DecisionFailure(
                DecisionFailureCode.ACTION_NOT_AVAILABLE,
                "The protected candidate changed after its submission was observed for this amendment.",
                None,
            )
        authorities = tuple(candidate for candidate in snapshot.attempt_authorities if candidate.attempt == attempt_id)
        if len(authorities) != 1:
            return DecisionFailure(
                DecisionFailureCode.ATTEMPT_AUTHORITY_REQUIRED,
                "Amending an attempt in review requires exactly one current attempt-authority record to fence.",
                None,
            )
        authority = authorities[0]
        authority_change = decision_models.AttemptAuthorityChange(
            authority,
            replace(authority, lease_id=None, generation=authority.generation + 1),
        )
    elif cleared is not None:
        return DecisionFailure(
            DecisionFailureCode.ACTION_NOT_AVAILABLE,
            "An active attempt has no protected submission for an amendment to clear.",
            None,
        )
    review_base = (
        work_models.ReviewBase(
            cleared.candidate, cleared.snapshot_artifact_ref_id, cleared.ready_review_artifact_ref_id
        )
        if cleared is not None and cleared.ready_review_artifact_ref_id is not None
        else value.carried_base
    )
    amendment = work_models.AttemptAmendment(
        value.amendment_class,
        value.change,
        value.reason,
        value.human_decision,
        attempt.brief_artifact_ref_id,
        None if cleared is None else cleared.candidate,
        None if cleared is None else cleared.snapshot_artifact_ref_id,
        review_base,
    )
    return _accepted_transition_decision(
        snapshot,
        action,
        now,
        decision_models.AmendmentChange(item.work_item_id, attempt_id, amended_state, amendment, authority_change),
        work_item_id=item.work_item_id,
        outcome=None,
        evidence=None,
    )


def validate_checkpoint_candidate(
    snapshot: LedgerSnapshot,
    command: decision_models.AcceptCheckpointCommand,
) -> DecisionFailure[Literal[DecisionFailureCode.TRANSITION_INPUT_INVALID]] | None:
    """Return the canonical failure when checkpoint candidate protection does not match."""

    attempt = snapshot.attempt(command.action.capability.subject)
    if attempt is not None and attempt.protected_candidate_revision == command.value.candidate:
        return None
    return DecisionFailure(
        DecisionFailureCode.TRANSITION_INPUT_INVALID,
        "Checkpoint acceptance requires the exact protected candidate.",
        None,
    )


def _accept_checkpoint(
    snapshot: LedgerSnapshot,
    command: decision_models.AcceptCheckpointCommand,
    now: datetime,
) -> DecisionResult[decision_models.CheckpointAcceptanceDecision, AttemptDecisionCode]:
    action = command.action
    value = command.value
    attempt_id = action.capability.subject
    item = _require_review_item(snapshot, attempt_id, "Only an attempt in review can have a checkpoint accepted.")
    if isinstance(item, DecisionFailure):
        return item
    if _definition_stale(snapshot, item):
        return DecisionFailure(
            DecisionFailureCode.ITEM_DEFINITION_STALE,
            "The attempt has not accepted the item's current definition.",
            None,
        )
    if (failure := validate_checkpoint_candidate(snapshot, command)) is not None:
        return failure
    attempt = snapshot.attempt(attempt_id)
    if attempt is not None and not snapshot.attempt_brief_review_ready(attempt):
        return DecisionFailure(
            DecisionFailureCode.TRANSITION_INPUT_INVALID,
            "Checkpoint acceptance requires the exact ready brief review.",
            None,
        )
    authorities = tuple(candidate for candidate in snapshot.attempt_authorities if candidate.attempt == attempt_id)
    if len(authorities) != 1:
        return DecisionFailure(
            DecisionFailureCode.ATTEMPT_AUTHORITY_REQUIRED,
            "Checkpoint acceptance requires exactly one current attempt-authority record to fence.",
            None,
        )
    authority = authorities[0]
    authority_change = decision_models.AttemptAuthorityChange(
        authority,
        replace(authority, lease_id=None, generation=authority.generation + 1),
    )
    return _accepted_checkpoint_decision(
        snapshot,
        action,
        now,
        decision_models.CheckpointAcceptanceChange(
            item.work_item_id,
            value.checkpoint,
            attempt_id,
            value.candidate,
            authority_change,
            value.evidence,
        ),
        work_item_id=item.work_item_id,
    )


def _accept_review_and_continue(
    snapshot: LedgerSnapshot,
    command: decision_models.AcceptReviewAndContinueCommand,
    now: datetime,
) -> DecisionResult[decision_models.TransitionDecision, AttemptDecisionCode]:
    action = command.action
    value = command.value
    attempt_id = action.capability.subject
    item = _require_review_item(
        snapshot, attempt_id, "Only an item in review can have its review accepted for continuation."
    )
    if isinstance(item, DecisionFailure):
        return item
    if _definition_stale(snapshot, item):
        return DecisionFailure(
            DecisionFailureCode.ITEM_DEFINITION_STALE,
            "The attempt has not accepted the item's current definition.",
            None,
        )
    attempt = snapshot.attempt(attempt_id)
    if attempt is None or attempt.state != work_models.AttemptState.REVIEW:
        return DecisionFailure(
            DecisionFailureCode.ACTION_NOT_AVAILABLE,
            "Only an attempt in review can have its review accepted for continuation.",
            None,
        )
    if attempt.protected_candidate_revision != value.candidate:
        return DecisionFailure(
            DecisionFailureCode.TRANSITION_INPUT_INVALID,
            "Review continuation requires the exact protected candidate.",
            None,
        )
    authorities = tuple(candidate for candidate in snapshot.attempt_authorities if candidate.attempt == attempt_id)
    if len(authorities) != 1:
        return DecisionFailure(
            DecisionFailureCode.ATTEMPT_AUTHORITY_REQUIRED,
            "Review continuation requires exactly one current attempt-authority record to fence.",
            None,
        )
    authority = authorities[0]
    authority_change = decision_models.AttemptAuthorityChange(
        authority,
        replace(authority, lease_id=None, generation=authority.generation + 1),
    )
    return _accepted_transition_decision(
        snapshot,
        action,
        now,
        decision_models.ReviewAcceptanceChange(item.work_item_id, attempt_id, value.candidate, authority_change),
        work_item_id=item.work_item_id,
        outcome=None,
        evidence=value.evidence,
    )


def _block_item(
    snapshot: LedgerSnapshot, command: decision_models.BlockWorkItemCommand, now: datetime
) -> DecisionResult[
    decision_models.TransitionDecision,
    Literal[
        DecisionFailureCode.ACTION_NOT_AVAILABLE,
        DecisionFailureCode.ITEM_DEFINITION_INVALID,
        DecisionFailureCode.ITEM_NOT_FOUND,
        DecisionFailureCode.TRANSITION_INPUT_INVALID,
    ],
]:
    action = command.action
    item_id = action.capability.subject
    item = _require_work_item(snapshot, item_id)
    if isinstance(item, DecisionFailure):
        return item
    if item.state != work_models.WorkState.READY:
        return DecisionFailure(
            DecisionFailureCode.ACTION_NOT_AVAILABLE,
            f"Item '{item.work_item_id}' cannot perform '{action.kind.value}' now.",
            None,
        )
    unblocker = _hold_unblocker(snapshot, item, command.value.unblocker)
    if isinstance(unblocker, DecisionFailure):
        return unblocker
    if isinstance(unblocker, work_models.WaitingForItemsToFinish) and snapshot.resume_available(item):
        waited = ", ".join(str(value) for value in unblocker.items)
        return DecisionFailure(
            DecisionFailureCode.TRANSITION_INPUT_INVALID,
            f"Item '{item.work_item_id}' has no unsatisfied dependency or unresolved planned replacement to wait for "
            f"(named: {waited}); it is already ready to start. Prepare '{item.work_item_id}' directly or name a human "
            "decision or outside condition instead. The ledger is unchanged.",
            FailureDetails(
                observed=(
                    FailureFact("work_item_id", str(item.work_item_id)),
                    FailureFact("waited_items", waited),
                    FailureFact("resume_available", True),
                ),
                mismatches=(),
                retry=RetryDisposition.CORRECT_INPUT,
                effect=EffectDisposition.UNCHANGED,
                changed_surfaces=(),
                alternatives=(),
            ),
        )
    return _accepted_transition_decision(
        snapshot,
        action,
        now,
        decision_models.BlockWorkItemChange(item.work_item_id, item.state, unblocker),
        work_item_id=item.work_item_id,
        outcome=None,
        evidence=None,
    )


def _unstarted_proposal_item(snapshot: LedgerSnapshot, proposal_id: ProposalId) -> work_models.WorkItem | None:
    item = snapshot.work_item(WorkItemId(proposal_id))
    if (
        item is None
        or item.state
        not in {
            work_models.WorkState.READY,
            work_models.WorkState.BLOCKED,
        }
        or item.attempt is not None
        or any(authority.work_item_id == item.work_item_id for authority in snapshot.command_preparation_authorities)
    ):
        return None
    return item


def _require_unstarted_proposal(
    snapshot: LedgerSnapshot,
    proposal_id: ProposalId,
    unavailable_message: str,
) -> DecisionResult[
    tuple[work_models.ProposalRecord, work_models.WorkItem],
    Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE, DecisionFailureCode.PROPOSAL_NOT_FOUND],
]:
    proposal = snapshot.proposal(proposal_id)
    if proposal is None:
        return DecisionFailure(
            DecisionFailureCode.PROPOSAL_NOT_FOUND, f"Proposal '{proposal_id}' does not exist.", None
        )
    item = _unstarted_proposal_item(snapshot, proposal_id)
    if item is None:
        return DecisionFailure(DecisionFailureCode.ACTION_NOT_AVAILABLE, unavailable_message, None)
    return proposal, item


def _merge_proposal(
    snapshot: LedgerSnapshot,
    command: decision_models.MergeProposalCommand,
    now: datetime,
) -> DecisionResult[
    decision_models.TransitionDecision,
    Literal[
        DecisionFailureCode.ACTION_NOT_AVAILABLE,
        DecisionFailureCode.ITEM_NOT_FOUND,
        DecisionFailureCode.PROPOSAL_NOT_FOUND,
    ],
]:
    action = command.action
    value = command.value
    proposal_id = action.capability.subject
    current_proposal = _require_unstarted_proposal(
        snapshot, proposal_id, "Only a current unstarted proposal can be merged."
    )
    if isinstance(current_proposal, DecisionFailure):
        return current_proposal
    proposal, item = current_proposal
    if snapshot.work_item(value.target) is None and value.target not in snapshot.history_items:
        return DecisionFailure(DecisionFailureCode.ITEM_NOT_FOUND, f"Item '{value.target}' does not exist.", None)
    return _accepted_transition_decision(
        snapshot,
        action,
        now,
        decision_models.MergedProposalChange(proposal.proposal, value.target, now, item.state),
        work_item_id=None,
        outcome=None,
        evidence=None,
    )


def _dispose_proposal(
    snapshot: LedgerSnapshot,
    command: decision_models.RejectProposalCommand,
    now: datetime,
) -> DecisionResult[
    decision_models.TransitionDecision,
    Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE, DecisionFailureCode.PROPOSAL_NOT_FOUND],
]:
    action = command.action
    proposal_id = action.capability.subject
    current_proposal = _require_unstarted_proposal(
        snapshot,
        proposal_id,
        "Only a current unstarted proposal can be rejected.",
    )
    if isinstance(current_proposal, DecisionFailure):
        return current_proposal
    proposal, item = current_proposal
    return _accepted_transition_decision(
        snapshot,
        action,
        now,
        decision_models.RejectedProposalChange(proposal.proposal, command.value.reason, now, item.state),
        work_item_id=None,
        outcome=None,
        evidence=command.value.reason,
    )


def _revise_item(
    snapshot: LedgerSnapshot,
    command: decision_models.ReviseWorkItemCommand,
    now: datetime,
) -> DecisionResult[decision_models.TransitionDecision, DefinitionRevisionCode]:
    revision = decide_definition_revision(snapshot, command.action.capability.subject, command.value, now)
    if isinstance(revision, DecisionFailure):
        return revision
    return _accepted_transition_decision(
        snapshot,
        command.action,
        now,
        revision,
        work_item_id=revision.work_item_id,
        outcome=None,
        evidence=revision.reason,
    )


def _record_replacement(
    snapshot: LedgerSnapshot,
    command: decision_models.RecordReplacementCommand,
    now: datetime,
) -> DecisionResult[
    decision_models.TransitionDecision,
    _ReplacementDecisionCode,
]:
    action = command.action
    value = command.value
    item = _require_work_item(snapshot, action.capability.subject)
    if isinstance(item, DecisionFailure):
        return item
    known_items = {*snapshot.work_items_by_id(), *snapshot.history_items}
    if value.replacement_item not in known_items:
        return DecisionFailure(
            DecisionFailureCode.ITEM_NOT_FOUND,
            f"Replacement item '{value.replacement_item}' does not exist.",
            None,
        )
    if value.replacement_item == item.work_item_id or not value.replacement_cost.strip():
        return DecisionFailure(
            DecisionFailureCode.REPLACEMENT_INVALID,
            "A replacement must name another item and a concrete nonempty replacement cost.",
            None,
        )
    matching_relations: tuple[work_models.PlannedReplacement, ...] = tuple(
        relation for relation in snapshot.planned_replacements if relation.affected_item == item.work_item_id
    )
    latest = max(matching_relations, key=work_models.planned_replacement_revision, default=None)
    observed_revision = 0 if latest is None else latest.relation_revision
    if value.expected_relation_revision != observed_revision:
        return DecisionFailure(
            DecisionFailureCode.REPLACEMENT_STALE,
            "The expected planned-replacement revision is stale. Compare the reported current relation revision with the intended replacement before correcting the input.",
            FailureDetails(
                observed=(
                    FailureFact("affected_item", str(item.work_item_id)),
                    FailureFact("current_relation_revision", observed_revision),
                ),
                mismatches=(
                    FailureMismatch("expected_relation_revision", observed_revision, value.expected_relation_revision),
                ),
                retry=RetryDisposition.CORRECT_INPUT,
                effect=EffectDisposition.UNCHANGED,
                changed_surfaces=(),
                alternatives=(),
            ),
        )
    if (
        latest is not None
        and latest.status == work_models.PlannedReplacementStatus.CURRENT
        and value.status == work_models.PlannedReplacementStatus.CURRENT
        and (latest.replacement_item, latest.replacement_cost) == (value.replacement_item, value.replacement_cost)
    ):
        return DecisionFailure(
            DecisionFailureCode.REPLACEMENT_INVALID,
            "The same planned replacement is already current.",
            None,
        )
    relation = work_models.PlannedReplacement(
        item.work_item_id,
        observed_revision + 1,
        value.replacement_item,
        value.replacement_cost,
        value.status,
        value.recorded_by,
        now,
    )
    return _accepted_transition_decision(
        snapshot,
        action,
        now,
        decision_models.PlannedReplacementChange(relation),
        work_item_id=item.work_item_id,
        outcome=None,
        evidence=value.replacement_cost,
    )


def _retain_temporarily(
    snapshot: LedgerSnapshot,
    command: decision_models.RetainTemporarilyCommand,
    now: datetime,
) -> DecisionResult[
    decision_models.TransitionDecision,
    _ReplacementDecisionCode,
]:
    action = command.action
    value = command.value
    item = _require_work_item(snapshot, action.capability.subject)
    if isinstance(item, DecisionFailure):
        return item
    relation = snapshot.current_replacement(item.work_item_id)
    if relation is None or value.relation_revision != relation.relation_revision:
        return DecisionFailure(
            DecisionFailureCode.REPLACEMENT_STALE,
            "Temporary retention requires the exact current planned-replacement revision.",
            None,
        )
    if not value.rationale.strip() or value.accepted_cost != relation.replacement_cost:
        return DecisionFailure(
            DecisionFailureCode.REPLACEMENT_INVALID,
            "Temporary retention requires a nonempty rationale and the exact current replacement cost.",
            None,
        )
    disposition = work_models.ReplacementDisposition(
        item.work_item_id,
        relation.relation_revision,
        value.rationale,
        value.accepted_cost,
        value.recorded_by,
        now,
    )
    return _accepted_transition_decision(
        snapshot,
        action,
        now,
        decision_models.ReplacementDispositionChange(disposition),
        work_item_id=item.work_item_id,
        outcome=None,
        evidence=value.rationale,
    )


@overload
def decide(
    snapshot: LedgerSnapshot,
    command: decision_models.AcceptCheckpointCommand,
    now: datetime,
) -> DecisionResult[decision_models.CheckpointAcceptanceDecision, AttemptDecisionCode]: ...


@overload
def decide(
    snapshot: LedgerSnapshot,
    command: decision_models.NonCheckpointTransitionCommand,
    now: datetime,
) -> DecisionResult[decision_models.TransitionDecision, TransitionDecisionCode]: ...


@overload
def decide(
    snapshot: LedgerSnapshot,
    command: decision_models.TransitionCommand,
    now: datetime,
) -> DecisionResult[decision_models.Decision, TransitionDecisionCode]: ...


def decide(  # noqa: C901, PLR0912
    snapshot: LedgerSnapshot,
    command: decision_models.TransitionCommand,
    now: datetime,
) -> DecisionResult[decision_models.Decision, TransitionDecisionCode]:
    match command:
        case decision_models.AcceptCheckpointCommand():
            return _accept_checkpoint(snapshot, command, now)
        case decision_models.AcceptReviewAndContinueCommand():
            return _accept_review_and_continue(snapshot, command, now)
        case decision_models.ActivateCommand():
            return _activate(snapshot, command, now)
        case decision_models.PauseCommand() | decision_models.BlockCommand():
            return _pause_or_block(snapshot, command, now)
        case decision_models.CompleteCommand() | decision_models.CoveredCompleteCommand():
            return _complete(snapshot, command, now)
        case decision_models.CloseCommand():
            return _close(snapshot, command, now)
        case decision_models.RebindAttemptCommand():
            return _rebind_attempt(snapshot, command, now)
        case decision_models.RefreshBaseCommand():
            return _refresh_base(snapshot, command, now)
        case decision_models.ResumeCommand():
            return _resume(snapshot, command, now)
        case decision_models.SubmitReviewCommand():
            return _submit_review(snapshot, command, now)
        case decision_models.ReturnForCorrectionCommand():
            return _return_for_correction(snapshot, command, now)
        case decision_models.RecordAmendmentCommand():
            return _record_amendment(snapshot, command, now)
        case decision_models.BlockWorkItemCommand():
            return _block_item(snapshot, command, now)
        case decision_models.MergeProposalCommand():
            return _merge_proposal(snapshot, command, now)
        case decision_models.RejectProposalCommand():
            return _dispose_proposal(snapshot, command, now)
        case decision_models.ReviseWorkItemCommand():
            return _revise_item(snapshot, command, now)
        case decision_models.RecordReplacementCommand():
            return _record_replacement(snapshot, command, now)
        case decision_models.RetainTemporarilyCommand():
            return _retain_temporarily(snapshot, command, now)
        case _ as unreachable:
            assert_never(unreachable)
