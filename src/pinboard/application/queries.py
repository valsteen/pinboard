"""Project read-only application views from exact capabilities or stored snapshots.

Callers own SQLite access and time sampling. Exact status use cases request only
their operation facts; remaining projections select from an already-loaded complete
snapshot. These functions never read files, mutate state, or present output.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType
from typing import Literal, assert_never

import msgspec

from pinboard.application import (
    amendments,
    candidate_snapshots,
    checkpoint_packages,
    decision_batches,
    definition_compatibility,
    ports,
    query_models,
    released_receipt_compatibility,
    stored_state,
    unblockers,
    work_brief_models,
    work_briefs,
)
from pinboard.domain import authority_models, decision_models, history, work_models
from pinboard.domain.decisions import (
    SUPERSEDED_DEPENDENCY_RECOVERY,
    ActionCapabilityFactory,
    ActiveAttemptActionGroups,
    BlockedAttemptActionGroups,
    PausedAttemptActionGroups,
    ReviewAttemptActionGroups,
    project_attempt_action_groups,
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
from pinboard.domain.identifiers import AttemptId, CandidateId, HistoryId, TaskId, WorkItemId
from pinboard.domain.ledger import LedgerSnapshot


def select_attempt_context(
    reader: ports.AttemptContextReader,
    attempt_id: AttemptId,
) -> DecisionResult[query_models.AttemptContextFacts, Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE]]:
    selected = reader.read_attempt_context(attempt_id)
    if selected is None:
        return DecisionFailure(
            DecisionFailureCode.ACTION_NOT_AVAILABLE,
            f"Attempt '{attempt_id}' does not exist.",
            None,
        )
    return selected


def select_review_job_context(
    reader: ports.ReviewJobContextReader,
    attempt_id: AttemptId,
    checkpoint_history_id: HistoryId | None,
    correction_history_id: HistoryId | None,
    result_sha256: str | None,
    review_sha256: str | None,
) -> DecisionResult[query_models.ReviewJobContextFacts, Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE]]:
    selected = reader.read_review_job_context(
        attempt_id, checkpoint_history_id, correction_history_id, result_sha256, review_sha256
    )
    if selected is None:
        return DecisionFailure(
            DecisionFailureCode.ACTION_NOT_AVAILABLE,
            f"Attempt '{attempt_id}' does not exist.",
            None,
        )
    return selected


def decode_recorded_pause_reason(
    attempt_id: AttemptId,
    attempt_state: work_models.AttemptState,
    history_id: HistoryId,
    committed_at: datetime,
    action_kind: decision_models.ActionKind | released_receipt_compatibility.HistoricalActionKind,
    outcome_schema: str,
    outcome_payload: bytes,
) -> query_models.RecordedPauseReason:
    """Return the human pause reason carried by a paused attempt's latest receipt.

    The caller supplies only the receipt whose project revision is the attempt's
    subject revision. A pause keeps its reason as receipt evidence and a paused
    rebind carries it forward; checkpoint acceptance and every other receipt
    present no pause reason. Return nonempty evidence verbatim and allow null.
    An undecodable outcome or explicitly empty evidence is damaged.
    """

    if attempt_state != work_models.AttemptState.PAUSED:
        return None
    match action_kind:
        case decision_models.ActionKind.PAUSE | decision_models.ActionKind.REBIND_ATTEMPT as pause_action:
            if outcome_schema != "transition-receipt/v1":
                defect = f"The pause outcome uses {outcome_schema!r} instead of transition-receipt/v1."
            else:
                try:
                    reason = (
                        msgspec.json.Decoder(history.TransitionReceiptOutcome, strict=True)
                        .decode(outcome_payload)
                        .evidence
                    )
                except msgspec.DecodeError as error:
                    defect = f"The pause outcome does not decode as transition-receipt/v1: {error}"
                else:
                    if reason != "":
                        return reason
                    defect = "The pause outcome records an empty reason."
            return query_models.DamagedTransitionReceipt(attempt_id, history_id, committed_at, pause_action, defect)
        case _:
            return None


def damaged_receipt_message(damaged: query_models.DamagedTransitionReceipt) -> str:
    return (
        f"Transition receipt {damaged.history_id} ({damaged.action_kind.value}, committed "
        f"{damaged.committed_at.isoformat()}) for attempt '{damaged.attempt_id}' is damaged: {damaged.defect}"
    )


def damaged_receipt_diagnosis(
    action_kind: query_models.DamagedReceiptActionKind,
) -> query_models.DamagedReceiptDiagnosis:
    """Name the read that can diagnose a damaged consumed receipt without repairing it.

    Validation derives every item view, which decodes a paused attempt's pause or
    rebind receipt, so it names that damage. Item-view derivation does not decode
    a review-verdict receipt, so validation does not name its damage and the read
    reports the receipt and defect for the human to diagnose.
    """

    match action_kind:
        case decision_models.ActionKind.PAUSE | decision_models.ActionKind.REBIND_ATTEMPT:
            return query_models.DamagedReceiptDiagnosis.VALIDATION
        case (
            decision_models.ActionKind.RETURN_FOR_CORRECTION
            | decision_models.ActionKind.ACCEPT_REVIEW_AND_CONTINUE
            | decision_models.ActionKind.ACCEPT_CHECKPOINT
        ):
            return query_models.DamagedReceiptDiagnosis.HUMAN
        case _ as unreachable:
            assert_never(unreachable)


def damaged_receipt_recovery(damaged: query_models.DamagedTransitionReceipt) -> str:
    match damaged_receipt_diagnosis(damaged.action_kind):
        case query_models.DamagedReceiptDiagnosis.VALIDATION:
            return (
                f"Report damaged transition receipt {damaged.history_id} to the human and diagnose it with "
                "'pinboard validate --json'; Pinboard does not repair receipts, so do not edit the ledger or retry "
                "this read."
            )
        case query_models.DamagedReceiptDiagnosis.HUMAN:
            return (
                f"Report to the human that transition receipt {damaged.history_id} "
                f"({damaged.action_kind.value}, committed {damaged.committed_at.isoformat()}) for attempt "
                f"'{damaged.attempt_id}' is damaged: {damaged.defect.rstrip('.')}. Pinboard does not repair receipts; do not "
                "retry this read or edit the ledger."
            )
        case _ as unreachable:
            assert_never(unreachable)


def damaged_receipt_validation_recovery(damaged: query_models.DamagedTransitionReceipt) -> str:
    return (
        f"Report damaged transition receipt {damaged.history_id} to the human for diagnosis. "
        "Pinboard does not repair receipts; do not edit the ledger or rerun validation."
    )


def validate_attempt_brief_identity(
    context: query_models.NonterminalAttemptContextFacts,
    brief: work_brief_models.AcceptedBrief,
) -> DecisionFailure[Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE]] | None:
    """Require one decoded brief to be the exact accepted identity for an attempt."""

    if (
        brief.attempt_id,
        brief.item_id,
        brief.branch,
        brief.base_revision,
        brief.accepted_scope.revision,
        brief.accepted_scope.digest,
    ) == (
        context.attempt_id,
        context.work_item_id,
        context.branch,
        context.base_revision,
        context.accepted_scope_revision,
        context.accepted_scope_digest,
    ):
        return None
    return DecisionFailure(
        DecisionFailureCode.ACTION_NOT_AVAILABLE,
        "Accepted brief identity differs from the attempt.",
        None,
    )


def project_terminal_attempt_continuation(
    context: query_models.TerminalAttemptContextFacts,
) -> query_models.TerminalAttemptContinuation:
    constructor: type[query_models.TerminalAttemptContinuation]
    match context.item_state:
        case stored_state.StoredWorkItemState.DROPPED:
            constructor = query_models.CancelledAttemptContinuation
        case stored_state.StoredWorkItemState.SUPERSEDED:
            constructor = query_models.SupersededAttemptContinuation
        case (
            stored_state.StoredWorkItemState.INTAKE
            | stored_state.StoredWorkItemState.READY
            | stored_state.StoredWorkItemState.ACTIVE
            | stored_state.StoredWorkItemState.PAUSED
            | stored_state.StoredWorkItemState.BLOCKED
            | stored_state.StoredWorkItemState.REVIEW
            | stored_state.StoredWorkItemState.DONE
        ):
            constructor = query_models.TerminalAttemptContinuation
        case _ as unreachable:
            assert_never(unreachable)
    return constructor(
        "pinboard-attempt-continuation/v2",
        context.attempt_id,
        context.work_item_id,
        context.project_revision,
        None,
        True,
        False,
        None,
        (),
        query_models.FORBIDDEN_ROUTES,
    )


def project_nonterminal_attempt_continuation(  # noqa: C901, PLR0912 - one exhaustive attempt-state partition
    context: query_models.NonterminalAttemptContextFacts,
    brief: work_brief_models.AcceptedBrief,
    reconciliation: query_models.AttemptReconciliation | None,
    candidate_lineage: query_models.CandidateLineage | None,
    ready_review: bool,
) -> DecisionResult[
    query_models.NonterminalAttemptContinuation,
    Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE, DecisionFailureCode.ITEM_STATUS_INCONSISTENT],
]:
    """Select a live continuation using the attempt's verified accepted brief.

    The attempt's state partitions the selection: each state selects only among its own operations and legal
    actions. A lifecycle state does not prove that a human decision is missing. Recorded pause conditions and
    accepted scope still determine whether the task must ask.
    """
    item = context.work_item
    requires_brief_review = (
        isinstance(brief, (work_brief_models.WorkBrief, work_brief_models.CompatibilityWorkBriefV4))
        and isinstance(brief.checkpoint, work_brief_models.CrossBoundaryCheckpoint)
        and (item.route_facts is None or item.route_facts.size_class.requires_cross_boundary_brief_review)
    )
    attempt_record = work_models.AttemptRecord(
        context.attempt_id,
        context.work_item_id,
        context.state,
        context.accepted_scope_revision,
        context.accepted_scope_digest,
        None if context.candidate_revision is None else CandidateId(context.candidate_revision),
        context.brief_artifact_ref_id,
        checkpoint_requires_rebind=context.checkpoint_requires_rebind,
        pause_reason=context.pause_reason,
        pending_decision_batch=None
        if context.decision_batch is None
        else decision_batches.pending_batch(context.attempt_id, context.decision_batch),
        current_amendment_ids=tuple(value.history_id for value in context.amendments.current),
        requires_brief_review=requires_brief_review,
    )
    groups = project_attempt_action_groups(
        work_models.ProjectAttemptActionContext(
            item.work_item_id,
            item.subject_revision,
            _live_attempt_item_state(item.state),
            context.attempt_id,
            context.subject_revision,
            attempt_record,
            item.current_definition_revision,
            item.current_definition_digest,
            item.unsatisfied_dependencies,
            True,
            item.current_replacement_revision,
            item.replacement_resolved,
            brief_review_bound=not requires_brief_review or context.brief_review_binding is not None,
        ),
        ActionCapabilityFactory(
            decision_models.ActorAuthority(
                decision_models.Role.PROJECT,
                decision_models.AuthorizationKind.PROJECT,
                0,
            ),
        ),
    )
    identity = (
        "pinboard-attempt-continuation/v2",
        context.attempt_id,
        context.work_item_id,
        context.project_revision,
        TaskId(brief.owner_task_id),
        False,
        False,
    )
    match context.state:
        case work_models.AttemptState.ACTIVE:
            if not isinstance(groups, ActiveAttemptActionGroups):
                return _attempt_item_state_disagreement(context)
            active_actions = (*groups.attempt_actions, *groups.item_actions)
            active = _select_active_operation(context, active_actions, brief)
            if isinstance(active, DecisionFailure):
                return active
            return query_models.ActiveAttemptContinuation(
                *identity, active, active_actions, query_models.FORBIDDEN_ROUTES, context.decision_batch
            )
        case work_models.AttemptState.REVIEW:
            if not isinstance(groups, ReviewAttemptActionGroups):
                return _attempt_item_state_disagreement(context)
            review_actions = (*groups.attempt_actions, *groups.item_actions)
            review = _select_review_operation(
                context, review_actions, brief, reconciliation, candidate_lineage, ready_review
            )
            if isinstance(review, DecisionFailure):
                return review
            return query_models.ReviewAttemptContinuation(
                *identity, review, review_actions, query_models.FORBIDDEN_ROUTES, context.decision_batch
            )
        case work_models.AttemptState.PAUSED:
            if not isinstance(groups, PausedAttemptActionGroups):
                return _attempt_item_state_disagreement(context)
            paused_actions = (*groups.attempt_actions, *groups.item_actions)
            paused = _select_held_operation(context, paused_actions)
            if isinstance(paused, DecisionFailure):
                return paused
            if item.unblocker is None:
                return _held_attempt_without_unblocker(context)
            return query_models.PausedAttemptContinuation(
                *identity,
                paused,
                paused_actions,
                query_models.FORBIDDEN_ROUTES,
                context.decision_batch,
                context.pause_reason,
                unblockers.unblocker_payload(item.unblocker),
            )
        case work_models.AttemptState.BLOCKED:
            if not isinstance(groups, BlockedAttemptActionGroups):
                return _attempt_item_state_disagreement(context)
            blocked_actions = (*groups.attempt_actions, *groups.item_actions)
            blocked = _select_held_operation(context, blocked_actions)
            if isinstance(blocked, DecisionFailure):
                return blocked
            if item.unblocker is None:
                return _held_attempt_without_unblocker(context)
            return query_models.BlockedAttemptContinuation(
                *identity,
                blocked,
                blocked_actions,
                query_models.FORBIDDEN_ROUTES,
                context.decision_batch,
                unblockers.unblocker_payload(item.unblocker),
            )
        case _ as unreachable:
            assert_never(unreachable)


def _attempt_item_state_disagreement(
    context: query_models.NonterminalAttemptContextFacts,
) -> DecisionFailure[Literal[DecisionFailureCode.ITEM_STATUS_INCONSISTENT]]:
    return DecisionFailure(
        DecisionFailureCode.ITEM_STATUS_INCONSISTENT,
        f"Attempt '{context.attempt_id}' is {context.state.value} but its item '{context.work_item_id}' is "
        f"{context.work_item.state.value}; run validation to diagnose it.",
        None,
    )


def _held_attempt_without_unblocker(
    context: query_models.NonterminalAttemptContextFacts,
) -> DecisionFailure[Literal[DecisionFailureCode.ITEM_STATUS_INCONSISTENT]]:
    return DecisionFailure(
        DecisionFailureCode.ITEM_STATUS_INCONSISTENT,
        f"Held attempt '{context.attempt_id}' records no unblocker; run validation to diagnose it.",
        None,
    )


def _live_attempt_item_state(state: query_models.NonterminalItemState) -> work_models.LiveAttemptItemState:
    match state:
        case stored_state.StoredWorkItemState.ACTIVE:
            return work_models.WorkState.ACTIVE
        case stored_state.StoredWorkItemState.PAUSED:
            return work_models.WorkState.PAUSED
        case stored_state.StoredWorkItemState.BLOCKED:
            return work_models.WorkState.BLOCKED
        case stored_state.StoredWorkItemState.REVIEW:
            return work_models.WorkState.REVIEW
        case _ as unreachable:
            assert_never(unreachable)


def _select_repository_disposition(
    target_revision: str,
    relation: query_models.PendingCandidateRelation,
    candidate_lineage: query_models.CandidateLineage | None,
    actions: tuple[decision_models.ReviewAttemptLegalAction, ...],
    brief: work_brief_models.AcceptedBrief,
) -> DecisionResult[
    query_models.ReviewActionContinuation
    | query_models.RepositoryDispositionContinuation
    | query_models.CommitThenReinspectContinuation,
    Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE],
]:
    if candidate_lineage == query_models.CandidateLineage.COMMIT_CURRENT:
        return query_models.RepositoryDispositionContinuation(target_revision, relation)
    if candidate_lineage == query_models.CandidateLineage.WORKING_TREE_CURRENT:
        return query_models.CommitThenReinspectContinuation(target_revision, relation)
    for action in actions:
        if isinstance(action, decision_models.ReturnForCorrectionAction):
            return query_models.ReviewActionContinuation(action, _lineage_correction_condition(brief))
    return DecisionFailure(
        DecisionFailureCode.ACTION_NOT_AVAILABLE,
        "Candidate lineage correction is not currently available.",
        None,
    )


def _lineage_correction_condition(brief: work_brief_models.AcceptedBrief) -> str:
    returned = (
        "The protected candidate no longer matches the checkout. Apply return-for-correction to the same attempt "
        "with this lineage mismatch as the reason, preserve its history_id, "
    )
    match brief:
        case work_brief_models.CompatibilityWorkBriefV4():
            return work_briefs.V4_RECOVERY
        case work_brief_models.WorkBrief():
            return (
                f"{returned}obtain correction-source review, then dispatch correction work that submits a current "
                "clean commit candidate; no user input is required."
            )
        case work_brief_models.SmallWorkBrief():
            return (
                f"{returned}then correct inline as the owning coordinator: reacquire attempt authority with your own "
                "identity, submit a current clean commit candidate, release and commission a correction review. "
                "A small attempt takes no correction-source review or correction dispatch; no user input is required."
            )
        case _ as unreachable:
            assert_never(unreachable)


def _select_unreviewed_review_operation(
    attempt_id: str,
    candidate_revision: str,
    actions: tuple[decision_models.ReviewAttemptLegalAction, ...],
) -> DecisionResult[
    query_models.ReviewContinuation | query_models.ReviewActionContinuation,
    Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE],
]:
    """Review a candidate only while accepting its review is legal; otherwise return it for correction.

    Checkpoint acceptance and completion are legal only while the accepted definition is current and no planned
    replacement withholds the work, so a stale definition or unresolved replacement returns the candidate instead.
    """

    if any(
        isinstance(action, decision_models.AcceptCheckpointAction | decision_models.CompleteAction)
        for action in actions
    ):
        return query_models.ReviewContinuation(attempt_id, candidate_revision, "runtime-subagent")
    for action in actions:
        if isinstance(action, decision_models.ReturnForCorrectionAction):
            return query_models.ReviewActionContinuation(
                action, "Clear the stale protected candidate, then bind the revised accepted brief."
            )
    return DecisionFailure(
        DecisionFailureCode.ACTION_NOT_AVAILABLE,
        f"Attempt '{attempt_id}' has no supported continuation among its current legal actions.",
        None,
    )


def _missing_repository_permission(
    target_revision: str,
    permissions: query_models.RuntimePermissions,
    required: tuple[query_models.RuntimeEffect, ...],
) -> query_models.PermissionRecoveryContinuation | None:
    for effect in required:
        match permissions.get(effect):
            case query_models.RuntimeEffectStatus.DENIED | query_models.RuntimeEffectStatus.UNKNOWN | None as status:
                return query_models.PermissionRecoveryContinuation(target_revision, effect, status)
            case query_models.RuntimeEffectStatus.ALLOWED:
                pass
            case _ as unreachable:
                assert_never(unreachable)
    return None


def pending_disposition_permission(
    reconciliation: query_models.PendingCandidate,
) -> query_models.PermissionRecoveryContinuation | None:
    return _missing_repository_permission(
        reconciliation.target_revision,
        reconciliation.permissions,
        (
            query_models.RuntimeEffect.SOURCE_CHECKOUT,
            query_models.RuntimeEffect.SHARED_WORK_ROOT,
            query_models.RuntimeEffect.GIT_METADATA,
        ),
    )


def _review_action_for_repository(
    actions: tuple[decision_models.ReviewAttemptLegalAction, ...],
    action_type: type[decision_models.ReturnForCorrectionAction] | type[decision_models.CompleteAction],
    condition: str,
    unavailable: str,
) -> DecisionResult[query_models.ReviewActionContinuation, Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE]]:
    for action in actions:
        if isinstance(action, action_type):
            return query_models.ReviewActionContinuation(action, condition)
    return DecisionFailure(DecisionFailureCode.ACTION_NOT_AVAILABLE, unavailable, None)


def select_resumed_review_operation(
    reconciliation: query_models.AttemptReconciliation,
    *,
    attempt_id: str,
    candidate_revision: str,
    candidate_lineage: query_models.CandidateLineage | None,
    ready_review: bool,
    actions: tuple[decision_models.ReviewAttemptLegalAction, ...],
    brief: work_brief_models.AcceptedBrief,
) -> DecisionResult[query_models.ReviewContinuationOperation, Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE]]:
    """Select the sole remaining reviewed-candidate operation from caller-observed repository facts."""

    if not ready_review:
        return _select_unreviewed_review_operation(attempt_id, candidate_revision, actions)
    target = reconciliation.target_revision
    match reconciliation:
        case query_models.StaleTarget():
            return query_models.RefreshTargetContinuation(target)
        case query_models.ResidualCandidate() | query_models.DivergedTarget():
            return _review_action_for_repository(
                actions,
                decision_models.ReturnForCorrectionAction,
                "Return the reviewed candidate for correction against the current integration target.",
                "Reviewed candidate correction is not currently available.",
            )
        case query_models.PendingOnAcceptedBase() | query_models.PendingOnSquashEquivalentBase():
            recovery = pending_disposition_permission(reconciliation)
            if recovery is not None:
                return recovery
            relation = (
                query_models.IntegrationRelation.CANDIDATE_PENDING_ON_ACCEPTED_BASE
                if isinstance(reconciliation, query_models.PendingOnAcceptedBase)
                else query_models.IntegrationRelation.CANDIDATE_PENDING_ON_SQUASH_EQUIVALENT_BASE
            )
            return _select_repository_disposition(target, relation, candidate_lineage, actions, brief)
        case query_models.IntegratedCandidate(cleanup_pending=cleanup_pending, permissions=permissions):
            if cleanup_pending:
                recovery = _missing_repository_permission(
                    target,
                    permissions,
                    (query_models.RuntimeEffect.SOURCE_CHECKOUT, query_models.RuntimeEffect.GIT_METADATA),
                )
                return query_models.RepositoryCleanupContinuation(target) if recovery is None else recovery
            recovery = _missing_repository_permission(
                target, permissions, (query_models.RuntimeEffect.SHARED_WORK_ROOT,)
            )
            if recovery is not None:
                return recovery
            return _review_action_for_repository(
                actions,
                decision_models.CompleteAction,
                "Complete after the integrated candidate and required repository effects are verified.",
                "Reviewed candidate completion is not currently available.",
            )
        case _ as unreachable:
            assert_never(unreachable)


def _select_review_operation(
    context: query_models.NonterminalAttemptContextFacts,
    actions: tuple[decision_models.ReviewAttemptLegalAction, ...],
    brief: work_brief_models.AcceptedBrief,
    reconciliation: query_models.AttemptReconciliation | None,
    candidate_lineage: query_models.CandidateLineage | None,
    ready_review: bool,
) -> DecisionResult[query_models.ReviewContinuationOperation, Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE]]:
    if context.candidate_revision is None:
        return DecisionFailure(DecisionFailureCode.ACTION_NOT_AVAILABLE, "Review has no protected candidate.", None)
    if isinstance(brief, work_brief_models.CompatibilityWorkBriefV4):
        for action in actions:
            if isinstance(action, decision_models.ReturnForCorrectionAction):
                return query_models.ReviewActionContinuation(action, work_briefs.V4_RECOVERY)
    if reconciliation is not None:
        return select_resumed_review_operation(
            reconciliation,
            attempt_id=str(context.attempt_id),
            candidate_revision=context.candidate_revision,
            candidate_lineage=candidate_lineage,
            ready_review=ready_review,
            actions=actions,
            brief=brief,
        )
    if ready_review and isinstance(
        work_briefs.accepted_brief_disposition(brief), work_brief_models.ContinueCheckpointDisposition
    ):
        for action in actions:
            if isinstance(action, decision_models.AcceptCheckpointAction):
                return query_models.ReviewActionContinuation(
                    action,
                    "Accept the independently reviewed checkpoint under existing item authority. Whole-item completion and repository effects require separate authorization.",
                )
    if ready_review:
        return query_models.ReconcileRepositoryContinuation(
            context.candidate_revision,
            "The candidate is favorably reviewed and not yet reconciled with the repository. Observe the "
            "target revision and candidate relation. For pending or integrated candidates report observed permissions, "
            "and for integrated candidates also report whether repository cleanup remains. Inspect again with those facts.",
        )
    return _select_unreviewed_review_operation(context.attempt_id, context.candidate_revision, actions)


def _rebind_guidance(context: query_models.NonterminalAttemptContextFacts) -> str:
    if context.checkpoint_requires_rebind:
        return (
            "Checkpoint accepted. Item authority covers binding the next declared brief, its required review "
            "and dispatch. Proceed in this turn unless an explicit hold, unresolved product or contract decision, "
            "or missing resource permission blocks that step."
        )
    if work_briefs.takes_small_brief(context.work_item.route_facts):
        return (
            "Bind a current accepted pinboard-small-work-brief/v1 brief that matches the current definition; "
            "its owning coordinator delivers it inline."
        )
    return "Bind a current accepted pinboard-work-brief/v5 brief that matches the current definition."


def _select_active_operation(
    context: query_models.NonterminalAttemptContextFacts,
    actions: tuple[decision_models.ActiveAttemptLegalAction, ...],
    brief: work_brief_models.AcceptedBrief,
) -> DecisionResult[query_models.ActiveActionContinuation, Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE]]:
    if isinstance(brief, work_brief_models.CompatibilityWorkBriefV4):
        for action in actions:
            if isinstance(action, (decision_models.RebindAttemptAction, decision_models.PauseAction)):
                return query_models.ActiveActionContinuation(action, work_briefs.V4_RECOVERY)
        return _no_supported_continuation(context)
    if not isinstance(work_briefs.accepted_brief_disposition(brief), work_brief_models.ContinueCheckpointDisposition):
        for action in actions:
            if isinstance(action, decision_models.CompleteAction):
                return query_models.ActiveActionContinuation(
                    action,
                    "Completion lacks a protected current candidate. Inspect the accepted work and evidence before deciding what remains.",
                )
    for action in actions:
        if isinstance(action, decision_models.ContinueAction):
            current = context.amendments.current
            condition = (
                "Follow the accepted brief."
                if not current
                else f"Follow the accepted brief and its {len(current)} current amendment"
                f"{'' if len(current) == 1 else 's'}, read from attempt inspection before submitting."
            )
            return query_models.ActiveActionContinuation(action, condition)
    for action in actions:
        if isinstance(action, decision_models.RebindAttemptAction):
            return query_models.ActiveActionContinuation(action, _rebind_guidance(context))
        if isinstance(action, decision_models.PauseAction):
            return query_models.ActiveActionContinuation(
                action, "Preserve the attempt before binding a revised accepted brief."
            )
    return _no_supported_continuation(context)


def _select_held_operation(
    context: query_models.NonterminalAttemptContextFacts,
    actions: tuple[decision_models.PausedAttemptLegalAction, ...]
    | tuple[decision_models.BlockedAttemptLegalAction, ...],
) -> DecisionResult[query_models.HeldContinuationOperation, Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE]]:
    """Recover a superseded dependency, resume, or wait for dependencies; a held attempt never completes."""

    for action in actions:
        if isinstance(action, decision_models.CloseAction):
            return query_models.HeldActionContinuation(
                action,
                f"{SUPERSEDED_DEPENDENCY_RECOVERY} Once no live dependents name the absorbed item, "
                "use the human's explicit decision to close it as superseded.",
            )
        if isinstance(action, decision_models.ResumeAction):
            return query_models.HeldActionContinuation(
                action,
                "Resolve the recorded pause or dependency condition and provide the matching current accepted brief.",
            )
    if context.work_item.unsatisfied_dependencies:
        return query_models.DependencyContinuation(
            tuple(history.dependency_payload(value) for value in context.work_item.unsatisfied_dependencies)
        )
    return _no_supported_continuation(context)


def _no_supported_continuation(
    context: query_models.NonterminalAttemptContextFacts,
) -> DecisionFailure[Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE]]:
    return DecisionFailure(
        DecisionFailureCode.ACTION_NOT_AVAILABLE,
        f"Attempt '{context.attempt_id}' has no supported continuation among its current legal actions.",
        None,
    )


def _dependency_key(value: stored_state.ItemDependency) -> tuple[int, str]:
    return value.position, str(value.dependency_id)


def _item_key(value: stored_state.StoredWorkItem) -> tuple[int, str]:
    return value.queue_position if value.queue_position is not None else 0, str(value.item_id)


def _decision_item_key(value: work_models.WorkItem) -> tuple[int, str]:
    return value.queue_position if value.queue_position is not None else 0, str(value.work_item_id)


def _select_live_items(
    state: stored_state.StoredWorkState,
) -> tuple[tuple[stored_state.StoredWorkItem, work_models.WorkState], ...]:
    return tuple(
        (item, live_state)
        for item in sorted(state.lifecycle.work_items, key=_item_key)
        if (live_state := stored_state.live_work_state(item.state)) is not None
    )


def _parallel_item_key(value: query_models.ParallelItem) -> str:
    return value.item_id


def _project_preparation_status(
    retained: tuple[stored_state.StoredPreparationLease, stored_state.PreparationLeaseGeneration] | None,
    now: datetime,
) -> query_models.PreparationStatusView | None:
    if retained is None:
        return None
    lease, anchor = retained
    status = (
        authority_models.PreparationLeaseStatus.EXPIRED
        if lease.state == authority_models.PreparationLeaseStatus.ACTIVE and lease.expires_at <= now
        else lease.state
    )
    return query_models.PreparationStatusView(
        lease.definition_revision,
        lease.definition_digest,
        str(anchor.task_id),
        str(anchor.host_id),
        str(anchor.lease_id),
        lease.generation,
        lease.expires_at.isoformat(),
        status,
    )


def _project_selected_preparation_status(
    selected: query_models.PreparationAuthorityStatus | None,
    now: datetime,
) -> query_models.PreparationStatusView | None:
    if selected is None:
        return None
    status = (
        authority_models.PreparationLeaseStatus.EXPIRED
        if selected.status == authority_models.PreparationLeaseStatus.ACTIVE and selected.expires_at <= now
        else selected.status
    )
    return query_models.PreparationStatusView(
        selected.definition_revision,
        selected.definition_digest,
        str(selected.task_id),
        str(selected.host_id),
        str(selected.lease_id),
        selected.generation,
        selected.expires_at.isoformat(),
        status,
    )


def _proposal_maps(
    proposals: tuple[stored_state.StoredProposal, ...],
) -> tuple[
    Mapping[WorkItemId, stored_state.StoredProposal],
    Mapping[tuple[WorkItemId, WorkItemId], stored_state.StoredProposal],
]:
    by_item = {WorkItemId(proposal.proposal_id): proposal for proposal in proposals}
    prerequisites = {
        (proposal.relation.work_item_id, WorkItemId(proposal.proposal_id)): proposal
        for proposal in proposals
        if isinstance(proposal.relation, work_models.PrerequisiteProposalRelation)
    }
    return MappingProxyType(by_item), MappingProxyType(prerequisites)


def _dependency_reason(
    proposals: Mapping[WorkItemId, stored_state.StoredProposal],
    prerequisite_proposals: Mapping[tuple[WorkItemId, WorkItemId], stored_state.StoredProposal],
    work_item_id: WorkItemId,
    dependency: work_models.Dependency,
    accepted_checkpoints: frozenset[work_models.CheckpointDependency],
) -> query_models.DependencyReason:
    dependency_id = work_models.dependency_item(dependency)
    proposal = proposals.get(work_item_id)
    if (
        proposal is not None
        and isinstance(proposal.relation, work_models.FollowUpProposalRelation)
        and proposal.relation.work_item_id == dependency_id
    ):
        reason = f"Follow-up to {dependency_id}: {proposal.why_it_matters}"
    else:
        prerequisite = prerequisite_proposals.get((work_item_id, dependency_id))
        reason = (
            f"Inferred prerequisite {dependency_id}: {prerequisite.why_it_matters}"
            if prerequisite is not None
            else "Recorded dependency."
        )
    checkpoint = None if isinstance(dependency, str) else str(dependency.checkpoint_id)
    accepted = dependency in accepted_checkpoints
    if checkpoint is not None:
        reason = f"Checkpoint {checkpoint} {'accepted' if accepted else 'not yet accepted'}. {reason}"
    return query_models.DependencyReason(str(dependency_id), reason, checkpoint, accepted)


def _proposal_origin(
    proposals: Mapping[WorkItemId, stored_state.StoredProposal], work_item_id: WorkItemId
) -> query_models.ProposalOrigin | None:
    proposal = proposals.get(work_item_id)
    if proposal is None:
        return None
    disposition = proposal.disposition
    return query_models.ProposalOrigin(
        str(proposal.source_task_id),
        proposal.trigger,
        proposal.relation.kind,
        str(proposal.relation.work_item_id) if proposal.relation.work_item_id is not None else None,
        proposal.why_it_matters,
        None if disposition is None else disposition.kind,
        disposition.reason
        if isinstance(
            disposition,
            released_receipt_compatibility.HistoricalReturnedProposalDisposition
            | work_models.RejectedProposalDisposition,
        )
        else None,
    )


def project_portfolio(state: stored_state.StoredWorkState, now: datetime) -> tuple[query_models.OverviewItem, ...]:
    """Project every live item in saved order from complete state, as generated views render it."""

    definitions = {value.item_id: value.definition for value in state.lifecycle.definition_revisions}
    attempts = {
        attempt.item_id: attempt.attempt_id
        for attempt in state.lifecycle.attempts
        if attempt.state != work_models.AttemptState.DONE
    }
    dependency_groups: dict[WorkItemId, list[stored_state.ItemDependency]] = {
        item.item_id: [] for item in state.lifecycle.work_items
    }
    for link in sorted(state.lifecycle.dependencies, key=_dependency_key):
        dependency_groups[link.item_id].append(link)
    dependency_links = {item_id: tuple(links) for item_id, links in dependency_groups.items()}
    proposals, prerequisite_proposals = _proposal_maps(state.proposals.proposals)
    preparation_anchors = {
        (anchor.item_id, anchor.generation): anchor for anchor in state.authority.preparation_generations
    }
    preparations = {
        lease.item_id: (lease, preparation_anchors[(lease.item_id, lease.generation)])
        for lease in state.authority.preparation_leases
    }
    live_items = _select_live_items(state)
    outcomes = {item.item_id: stored_state.prerequisite_outcome(item.state) for item in state.lifecycle.work_items}
    accepted = frozenset(
        work_models.CheckpointDependency(value.item_id, value.checkpoint_id)
        for value in state.lifecycle.checkpoint_acceptances
    )
    fates = {
        item.item_id: tuple(
            unblockers.DependencyCondition(
                link.target, work_models.dependency_fate(link.target, outcomes[link.dependency_id], accepted)
            )
            for link in links
        )
        for item, _ in live_items
        for links in (dependency_links[item.item_id],)
    }
    current_replacements: dict[WorkItemId, stored_state.StoredPlannedReplacement] = {}
    for relation in state.replacements.planned_replacements:
        current = current_replacements.get(relation.affected_item_id)
        if current is None or current.relation_revision < relation.relation_revision:
            current_replacements[relation.affected_item_id] = relation
    dispositions = {
        (value.affected_item_id, value.relation_revision): value for value in state.replacements.dispositions
    }
    held = {value.item_id: value.unblocker for value in state.lifecycle.unblockers}
    unresolved_replacements = unblockers.stored_unresolved_replacements(state.replacements)

    return tuple(
        query_models.OverviewItem(
            str(item.item_id),
            definitions[item.item_id].title,
            definitions[item.item_id].effect,
            definitions[item.item_id].unlock,
            live_state,
            item.queue_position,
            all(condition.fate.satisfied for condition in fates[item.item_id]),
            item.timing.value if item.timing is not None else None,
            tuple(history.dependency_payload(link.target) for link in dependency_links[item.item_id]),
            tuple(
                history.dependency_payload(condition.target)
                for condition in fates[item.item_id]
                if not condition.fate.satisfied
            ),
            tuple(
                _dependency_reason(proposals, prerequisite_proposals, item.item_id, link.target, accepted)
                for link in dependency_links[item.item_id]
            ),
            _proposal_origin(proposals, item.item_id),
            str(attempts[item.item_id]) if item.item_id in attempts else None,
            item.next_action,
            item.source,
            item.notes,
            None
            if (relation := current_replacements.get(item.item_id)) is None
            or relation.status != work_models.PlannedReplacementStatus.CURRENT
            else query_models.PlannedReplacementWarning(
                relation.relation_revision,
                str(relation.replacement_item_id),
                relation.replacement_cost,
                (relation.affected_item_id, relation.relation_revision) in dispositions,
            ),
            _project_preparation_status(preparations.get(item.item_id), now),
            project_hold(
                item.item_id in attempts,
                held.get(item.item_id),
                fates[item.item_id],
                unresolved_replacements.get(item.item_id),
            ),
        )
        for item, live_state in live_items
    )


def _replacement_warning(
    replacement: work_models.PlannedReplacement | None,
    disposition: work_models.ReplacementDisposition | None,
) -> query_models.PlannedReplacementWarning | None:
    if replacement is None or replacement.status != work_models.PlannedReplacementStatus.CURRENT:
        return None
    return query_models.PlannedReplacementWarning(
        replacement.relation_revision,
        str(replacement.replacement_item),
        replacement.replacement_cost,
        disposition is not None,
    )


def project_hold(
    started: bool,
    unblocker: work_models.Unblocker | None,
    dependencies: tuple[unblockers.DependencyCondition, ...],
    unresolved_replacement: WorkItemId | None,
) -> unblockers.HoldDescription | None:
    """Describe held work from snapshot facts; work without a current unblocker is not held."""

    if unblocker is None:
        return None
    return unblockers.describe_hold(unblockers.HoldFacts(started, unblocker, dependencies, unresolved_replacement))


def _project_overview_item(
    item: work_models.WorkItem,
    definition: work_models.WorkItemDefinition,
    dependency_conditions: tuple[unblockers.DependencyCondition, ...],
    accepted_checkpoints: frozenset[work_models.CheckpointDependency],
    proposals: Mapping[WorkItemId, stored_state.StoredProposal],
    prerequisite_proposals: Mapping[tuple[WorkItemId, WorkItemId], stored_state.StoredProposal],
    preparation: query_models.PreparationAuthorityStatus | None,
    replacement: work_models.PlannedReplacement | None,
    replacement_disposition: work_models.ReplacementDisposition | None,
    now: datetime,
) -> query_models.OverviewItem:
    """Project one live item; ``dependency_conditions`` are the fates of its accepted dependencies in order."""

    return query_models.OverviewItem(
        str(item.work_item_id),
        definition.title,
        definition.effect,
        definition.unlock,
        item.state,
        item.queue_position,
        all(condition.fate.satisfied for condition in dependency_conditions),
        item.timing,
        tuple(history.dependency_payload(value) for value in item.depends_on),
        tuple(
            history.dependency_payload(condition.target)
            for condition in dependency_conditions
            if not condition.fate.satisfied
        ),
        tuple(
            _dependency_reason(proposals, prerequisite_proposals, item.work_item_id, value, accepted_checkpoints)
            for value in item.depends_on
        ),
        _proposal_origin(proposals, item.work_item_id),
        None if item.attempt is None else str(item.attempt),
        item.next_action,
        item.source,
        item.notes,
        _replacement_warning(replacement, replacement_disposition),
        _project_selected_preparation_status(preparation, now),
        project_hold(
            item.attempt is not None,
            item.unblocker,
            dependency_conditions,
            unblockers.unresolved_replacement_item(replacement, replacement_disposition),
        ),
    )


def _project_current_items(
    facts: query_models.LivePortfolioFacts, now: datetime
) -> tuple[query_models.OverviewItem, ...]:
    snapshot = facts.snapshot
    definitions = {value.work_item_id: value.definition for value in snapshot.definitions}
    proposals, prerequisite_proposals = _proposal_maps(facts.proposals)
    preparations = {value.work_item_id: value for value in facts.preparations}

    return tuple(
        _project_overview_item(
            item,
            definitions[item.work_item_id],
            tuple(
                unblockers.DependencyCondition(target, snapshot.dependency_fate(target)) for target in item.depends_on
            ),
            snapshot.accepted_checkpoints,
            proposals,
            prerequisite_proposals,
            preparations.get(item.work_item_id),
            snapshot.current_replacement(item.work_item_id),
            None
            if (replacement := snapshot.current_replacement(item.work_item_id)) is None
            else snapshot.replacement_disposition(item.work_item_id, replacement.relation_revision),
            now,
        )
        for item in sorted(snapshot.items, key=_decision_item_key)
    )


def open_attempt_state(state: work_models.AttemptState) -> query_models.NonterminalAttemptState | None:
    match state:
        case (
            work_models.AttemptState.ACTIVE
            | work_models.AttemptState.PAUSED
            | work_models.AttemptState.BLOCKED
            | work_models.AttemptState.REVIEW
        ) as open_state:
            return open_state
        case work_models.AttemptState.DONE:
            return None
        case _ as unreachable:
            assert_never(unreachable)


def _consumed_receipt(receipt: stored_state.StoredTransitionReceipt) -> query_models.ConsumedTransitionReceipt:
    """Present a loaded receipt in the shape the live read selects, with its stored JSON columns as text."""

    return query_models.ConsumedTransitionReceipt(
        receipt.history_id,
        receipt.project_revision,
        receipt.action_id,
        receipt.action_kind,
        receipt.subject_id,
        receipt.artifact_ref_id,
        receipt.authorization,
        receipt.actor_task_id,
        receipt.actor_host_id,
        receipt.input_schema,
        bytes(receipt.input_payload).decode("utf-8"),
        receipt.outcome_schema,
        bytes(receipt.outcome_payload).decode("utf-8"),
        receipt.committed_at,
    )


def _receipt_history_key(value: stored_state.StoredTransitionReceipt) -> int:
    return int(value.history_id)


def _definition_revision_key(value: stored_state.ItemDefinitionRevision) -> int:
    return value.revision


def select_board_records(state: stored_state.StoredWorkState) -> query_models.BoardRecords:
    """Select from complete state exactly the board records the live board read selects from SQLite."""

    references = {value.artifact_ref_id: value for value in state.artifact_references}
    latest_snapshots: dict[str, stored_state.ArtifactReference] = {}
    for reference in state.artifact_references:
        if reference.kind == work_models.ArtifactKind.EVIDENCE and (
            (current := latest_snapshots.get(reference.key)) is None or current.revision < reference.revision
        ):
            latest_snapshots[reference.key] = reference
    receipts_by_revision = {receipt.project_revision: receipt for receipt in state.transition_receipts}
    batches = decision_batches.batches_from_state(state)
    acceptances: dict[str, list[stored_state.StoredTransitionReceipt]] = {}
    for receipt in sorted(state.transition_receipts, key=_receipt_history_key, reverse=True):
        if receipt.outcome_schema == "checkpoint-acceptance/v2":
            acceptances.setdefault(str(receipt.subject_id), []).append(receipt)
    recorded_amendments = {value.history_id: value for value in state.lifecycle.amendments}
    attempts: list[query_models.BoardAttemptRecords] = []
    for attempt in state.lifecycle.attempts:
        open_state = open_attempt_state(attempt.state)
        if open_state is None:
            continue
        attempt_amendments = tuple(
            value for value in state.lifecycle.amendments if value.attempt_id == attempt.attempt_id
        )
        latest = amendments.condition_receipt(
            attempt.subject_revision,
            {
                revision: _consumed_receipt(receipt)
                for revision in (
                    attempt.subject_revision,
                    *(value.prior_attempt_revision for value in attempt_amendments),
                )
                if (receipt := receipts_by_revision.get(revision)) is not None
            },
            recorded_amendments,
        )
        snapshot = (
            latest_snapshots.get(
                candidate_snapshots.candidate_snapshot_artifact_key(
                    str(attempt.attempt_id), attempt.candidate_revision, attempt.candidate_recorded_at.isoformat()
                )
            )
            if open_state == work_models.AttemptState.REVIEW
            and attempt.candidate_revision is not None
            and attempt.candidate_recorded_at is not None
            else None
        )
        attempts.append(
            query_models.BoardAttemptRecords(
                attempt.attempt_id,
                attempt.item_id,
                open_state,
                attempt.branch,
                attempt.base_revision,
                attempt.accepted_scope_revision,
                attempt.accepted_scope_digest,
                attempt.candidate_revision,
                references[attempt.brief_artifact_ref_id],
                latest,
                tuple(acceptances.get(str(attempt.attempt_id), ())),
                snapshot,
                batches.get(attempt.attempt_id),
                attempt_amendments,
            )
        )
    live_ids = frozenset(item.item_id for item, _live_state in _select_live_items(state))
    revisions: dict[WorkItemId, list[stored_state.ItemDefinitionRevision]] = {}
    for definition in sorted(state.lifecycle.definition_revisions, key=_definition_revision_key):
        if definition.item_id in live_ids:
            revisions.setdefault(definition.item_id, []).append(definition)
    return query_models.BoardRecords(
        tuple(attempts),
        tuple(query_models.BoardDefinitionHistory(item_id, tuple(values)) for item_id, values in revisions.items()),
    )


def _unreadable_condition(damaged: query_models.DamagedTransitionReceipt) -> query_models.UnreadableCondition:
    return query_models.UnreadableCondition(damaged.history_id, damaged.committed_at, damaged.defect)


def _board_condition(facts: query_models.BoardAttemptFacts) -> query_models.BoardCondition:  # noqa: C901, PLR0912 - closed receipt family
    """Name an open attempt's recorded condition from its latest receipt, never from a walk of earlier receipts.

    Only a review-state attempt consults the ready-review decision its composition supplied. Every decoder here is
    the one item status uses for the same stored shape.
    """

    records = facts.records
    receipt = records.latest_receipt
    if receipt is None:
        return query_models.NoReceiptCondition()
    attempt_id = records.attempt_id
    at = receipt.committed_at
    match receipt.action_kind:
        case decision_models.ActionKind.ACTIVATE:
            return query_models.ActivatedCondition(at)
        case decision_models.ActionKind.RESUME:
            return query_models.ResumedCondition(at)
        case decision_models.ActionKind.BLOCK:
            return query_models.BlockedCondition(at, receipt.input_schema == unblockers.HOLD_RECEIPT_SCHEMA)
        case decision_models.ActionKind.PAUSE:
            reason = decode_recorded_pause_reason(
                attempt_id,
                records.state,
                receipt.history_id,
                at,
                receipt.action_kind,
                receipt.outcome_schema,
                receipt.outcome_json.encode("utf-8"),
            )
            if isinstance(reason, query_models.DamagedTransitionReceipt):
                return _unreadable_condition(reason)
            return query_models.PausedCondition(at, reason)
        case decision_models.ActionKind.REBIND_ATTEMPT:
            carried = decode_recorded_pause_reason(
                attempt_id,
                records.state,
                receipt.history_id,
                at,
                receipt.action_kind,
                receipt.outcome_schema,
                receipt.outcome_json.encode("utf-8"),
            )
            if isinstance(carried, query_models.DamagedTransitionReceipt):
                return _unreadable_condition(carried)
            return query_models.ReboundCondition(at, records.state, carried)
        case decision_models.ActionKind.SUBMIT_REVIEW | decision_models.ActionKind.REFRESH_BASE:
            ready = facts.ready_record
            if records.state == work_models.AttemptState.REVIEW and ready is not None:
                return query_models.ReviewedReadyCondition(at, ready.accepted_at)
            return query_models.SubmittedForReviewCondition(at)
        case decision_models.ActionKind.RETURN_FOR_CORRECTION:
            returned = _decode_return(attempt_id, receipt)
            return (
                _unreadable_condition(returned)
                if isinstance(returned, query_models.DamagedTransitionReceipt)
                else returned
            )
        case decision_models.ActionKind.ACCEPT_REVIEW_AND_CONTINUE:
            continued = _decode_continuation(attempt_id, receipt)
            return (
                _unreadable_condition(continued)
                if isinstance(continued, query_models.DamagedTransitionReceipt)
                else continued
            )
        case decision_models.ActionKind.RECORD_AMENDMENT:
            amendment = next((value for value in records.amendments if value.history_id == receipt.history_id), None)
            if amendment is None:
                return query_models.UnreadableCondition(
                    receipt.history_id, at, "The amendment receipt has no recorded amendment."
                )
            return query_models.AmendedFromReviewCondition(
                at, amendment.amendment.amendment_class, amendment.amendment.change
            )
        case decision_models.ActionKind.ACCEPT_CHECKPOINT:
            accepted = _decode_checkpoint_acceptance(attempt_id, receipt)
            return (
                _unreadable_condition(accepted)
                if isinstance(accepted, query_models.DamagedTransitionReceipt)
                else accepted
            )
        case (
            decision_models.ActionKind.START_PR_REVIEW
            | decision_models.ActionKind.REVIEW_PR_BRIEF
            | decision_models.ActionKind.OBSERVE_PR_HEAD
            | decision_models.ActionKind.RECORD_PR_ROUND
            | decision_models.ActionKind.CLOSE_PR_REVIEW
            | decision_models.ActionKind.BLOCK_ITEM
            | decision_models.ActionKind.COMPLETE
            | decision_models.ActionKind.CANCEL
            | decision_models.ActionKind.CONSOLIDATE
            | decision_models.ActionKind.CLOSE
            | decision_models.ActionKind.CONTINUE
            | decision_models.ActionKind.DISPATCH
            | decision_models.ActionKind.INSPECT
            | decision_models.ActionKind.PREPARE
            | decision_models.ActionKind.CREATE_PROPOSAL
            | decision_models.ActionKind.PREVIEW_PARALLEL
            | decision_models.ActionKind.ORDER
            | decision_models.ActionKind.INSPECT_INITIATIVE
            | decision_models.ActionKind.REVIEW_CANDIDATE
            | decision_models.ActionKind.MERGE_PROPOSAL
            | decision_models.ActionKind.REJECT_PROPOSAL
            | decision_models.ActionKind.RECORD_REPLACEMENT
            | decision_models.ActionKind.REPORT_BLOCKER
            | decision_models.ActionKind.RETAIN_TEMPORARILY
            | decision_models.ActionKind.REVISE_ITEM
            | released_receipt_compatibility.HistoricalActionKind.ACCEPT_PROPOSAL
            | released_receipt_compatibility.HistoricalActionKind.MARK_READY
            | released_receipt_compatibility.HistoricalActionKind.RETURN_PROPOSAL
            | released_receipt_compatibility.HistoricalActionKind.DEFER
            | released_receipt_compatibility.HistoricalActionKind.REOPEN
        ) as recorded:
            return query_models.RecordedActionCondition(at, recorded)
        case _ as unreachable:
            assert_never(unreachable)


def project_current_checkpoint(
    attempt_id: AttemptId,
    reference: stored_state.ArtifactReference,
    brief: work_brief_models.AcceptedBrief | work_brief_models.WorkBriefFailure,
) -> query_models.BoardCheckpoint | query_models.UnreadableBrief:
    """Project an open attempt's current checkpoint from its identity-checked current brief, for board and status."""

    if isinstance(brief, work_brief_models.WorkBriefFailure):
        return query_models.UnreadableBrief(attempt_id, brief.message)
    remaining: (
        query_models.RecordedRemainingWork | query_models.FinalCheckpoint | work_brief_models.FinalHumanStepsDisposition
    )
    match work_briefs.accepted_brief_disposition(brief):
        case work_brief_models.ContinueCheckpointDisposition(remaining_work=text):
            remaining = query_models.RecordedRemainingWork(text)
        case work_brief_models.TerminalCheckpointDisposition():
            remaining = query_models.FinalCheckpoint()
        case work_brief_models.FinalHumanStepsDisposition() as final_steps:
            remaining = final_steps
        case _ as unreachable:
            assert_never(unreachable)
    return query_models.BoardCheckpoint(
        work_briefs.accepted_brief_checkpoint_id(brief),
        work_briefs.accepted_brief_checkpoint_title(brief),
        reference.revision,
        reference.created_at,
        remaining,
    )


def _status_checkpoint(
    checkpoint: query_models.BoardCheckpoint | query_models.UnreadableBrief,
) -> query_models.CurrentCheckpoint:
    if isinstance(checkpoint, query_models.UnreadableBrief):
        return query_models.UnreadableCurrentCheckpoint(checkpoint.message)
    match checkpoint.remaining_work:
        case query_models.RecordedRemainingWork(text=text):
            return query_models.ContinuingCurrentCheckpoint(checkpoint.checkpoint_id, checkpoint.title, text)
        case query_models.FinalCheckpoint():
            return query_models.TerminalCurrentCheckpoint(checkpoint.checkpoint_id, checkpoint.title)
        case work_brief_models.FinalHumanStepsDisposition(steps=steps):
            return query_models.FinalHumanStepsCurrentCheckpoint(checkpoint.checkpoint_id, checkpoint.title, steps)
        case _ as unreachable:
            assert_never(unreachable)


def _board_milestones(
    records: query_models.BoardAttemptRecords,
) -> tuple[query_models.BoardMilestone | query_models.UnreadableMilestone, ...]:
    milestones: list[query_models.BoardMilestone | query_models.UnreadableMilestone] = []
    for receipt in records.checkpoint_acceptances:
        outcome = _decode_checkpoint_acceptance_outcome(bytes(receipt.outcome_payload))
        milestones.append(
            query_models.UnreadableMilestone(receipt.history_id, receipt.committed_at, outcome)
            if isinstance(outcome, str)
            else query_models.BoardMilestone(
                receipt.history_id, receipt.committed_at, outcome.checkpoint, outcome.evidence
            )
        )
    return tuple(milestones)


@dataclass(frozen=True, slots=True)
class _DefinitionFields:
    """One stored definition's comparable fields; a field its schema lacks is None or empty."""

    texts: tuple[tuple[query_models.DefinitionTextField, str | None], ...]
    lists: tuple[tuple[query_models.DefinitionListField, tuple[str, ...]], ...]
    obligations: tuple[work_models.DefinitionObligation, ...]


def _definition_fields(definition: stored_state.StoredDefinition) -> _DefinitionFields:
    match definition:
        case work_models.WorkItemDefinition():
            checkout_policy: str | None = definition.checkout_policy.value
            obligations = definition.obligations
            checkpoints = tuple(str(value) for value in definition.checkpoints)
        case definition_compatibility.HistoricalDefinitionV1():
            checkout_policy = None
            obligations = ()
            checkpoints = ()
        case _ as unreachable:
            assert_never(unreachable)
    return _DefinitionFields(
        (
            (query_models.DefinitionTextField.TITLE, definition.title),
            (query_models.DefinitionTextField.OBJECTIVE, definition.objective),
            (query_models.DefinitionTextField.HYPOTHESIS, definition.hypothesis),
            (query_models.DefinitionTextField.EFFECT, definition.effect),
            (query_models.DefinitionTextField.UNLOCK, definition.unlock),
            (query_models.DefinitionTextField.CHECKOUT_POLICY, checkout_policy),
        ),
        (
            (query_models.DefinitionListField.SCOPE, definition.scope),
            (query_models.DefinitionListField.NON_SCOPE, definition.non_scope),
            (query_models.DefinitionListField.ACCEPTANCE_CRITERIA, definition.acceptance_criteria),
            (query_models.DefinitionListField.EVIDENCE, definition.evidence),
            (
                query_models.DefinitionListField.DEPENDENCIES,
                tuple(
                    query_models.dependency_label(
                        history.dependency_payload(WorkItemId(value) if isinstance(value, str) else value)
                    )
                    for value in definition.dependencies
                ),
            ),
            (query_models.DefinitionListField.CHECKPOINTS, checkpoints),
        ),
        tuple(obligations),
    )


def _scope_changes(
    before: stored_state.StoredDefinition, after: stored_state.StoredDefinition
) -> query_models.ScopeRevisionChanges:
    """Compare consecutive stored definitions field by field, never pairing entries by meaning."""

    old = _definition_fields(before)
    new = _definition_fields(after)
    lists: list[query_models.ListFieldChange] = []
    for (field, old_values), (_field, new_values) in zip(old.lists, new.lists, strict=True):
        old_set, new_set = frozenset(old_values), frozenset(new_values)
        added = tuple(value for value in new_values if value not in old_set)
        removed = tuple(value for value in old_values if value not in new_set)
        if added or removed:
            lists.append(query_models.ListFieldChange(field, added, removed))
    old_obligations = {value.obligation_id: value for value in old.obligations}
    new_obligations = {value.obligation_id: value for value in new.obligations}
    return query_models.ScopeRevisionChanges(
        tuple(
            query_models.TextFieldChange(field, old_value, new_value)
            for (field, old_value), (_field, new_value) in zip(old.texts, new.texts, strict=True)
            if old_value != new_value
        ),
        tuple(lists),
        tuple(value for value in new.obligations if value.obligation_id not in old_obligations),
        tuple(value for value in old.obligations if value.obligation_id not in new_obligations),
        tuple(
            query_models.ObligationChange(previous, value)
            for value in new.obligations
            if (previous := old_obligations.get(value.obligation_id)) is not None and previous != value
        ),
    )


def _scope_revisions(
    revisions: tuple[stored_state.ItemDefinitionRevision, ...],
) -> tuple[query_models.BoardScopeRevision, ...]:
    return tuple(
        query_models.BoardScopeRevision(
            value.revision,
            value.accepted_at,
            value.reason,
            query_models.OriginalScope()
            if index == 0
            else _scope_changes(revisions[index - 1].definition, value.definition),
        )
        for index, value in enumerate(revisions)
    )


def _board_items(
    items: tuple[query_models.OverviewItem, ...],
    updated_at: Mapping[str, datetime],
    history: query_models.BoardHistoryFacts,
) -> tuple[query_models.BoardItem, ...]:
    """Attach each live item's selected history through the one projection both board derivations share."""

    attempts = {
        str(facts.records.item_id): query_models.BoardAttemptProgress(
            project_current_checkpoint(facts.records.attempt_id, facts.records.brief_reference, facts.brief),
            _board_condition(facts),
            _board_milestones(facts.records),
            facts.records.decision_batch,
        )
        for facts in history.attempts
    }
    definitions = {str(value.item_id): value.revisions for value in history.definition_histories}
    return tuple(
        query_models.BoardItem(
            item,
            updated_at[item.item_id],
            attempts.get(item.item_id),
            _scope_revisions(definitions[item.item_id]),
            query_models.project_definition(definitions[item.item_id][-1].definition),
        )
        for item in items
    )


def project_board_portfolio(
    state: stored_state.StoredWorkState, history: query_models.BoardHistoryFacts, now: datetime
) -> query_models.BoardPortfolio:
    """Project the board from complete state: every live item with its stored change time and selected history."""

    updated_at = {str(item.item_id): item.updated_at for item in state.lifecycle.work_items}
    return query_models.BoardPortfolio(_board_items(project_portfolio(state, now), updated_at, history))


def project_live_portfolio(
    facts: query_models.LivePortfolioFacts, history: query_models.BoardHistoryFacts, now: datetime
) -> query_models.BoardPortfolio:
    """Project the board from the live read, including live items' preparation authority evaluated at ``now``."""

    updated_at = {str(item_id): value for item_id, value in facts.item_updated_at}
    items = _project_current_items(facts, now)
    return query_models.BoardPortfolio(_board_items(items, updated_at, history))


def project_item_overview(facts: query_models.ItemOverviewFacts, now: datetime) -> query_models.OverviewItem:
    """Project one live item from its exact view relationships."""

    item = facts.work_item
    proposals, prerequisite_proposals = _proposal_maps(facts.proposals)
    return _project_overview_item(
        item,
        facts.definition.definition,
        tuple(
            unblockers.DependencyCondition(
                target, work_models.dependency_fate(target, outcome, facts.accepted_checkpoints)
            )
            for target, outcome in facts.dependency_outcomes
        ),
        facts.accepted_checkpoints,
        proposals,
        prerequisite_proposals,
        facts.preparation,
        facts.replacement,
        facts.replacement_disposition,
        now,
    )


def _stored_receipt(
    attempt_id: AttemptId,
    receipt: query_models.ConsumedTransitionReceipt,
    action_kind: query_models.DamagedReceiptActionKind,
) -> stored_state.StoredTransitionReceipt | query_models.DamagedTransitionReceipt:
    for column, text in (("input_json", receipt.input_json), ("outcome_json", receipt.outcome_json)):
        try:
            msgspec.json.decode(text.encode("utf-8"), type=msgspec.Raw)
        except msgspec.DecodeError as error:
            return _damaged(attempt_id, receipt, action_kind, f"Column {column!r} is not valid JSON: {error}")
    return stored_state.StoredTransitionReceipt(
        receipt.history_id,
        receipt.project_revision,
        receipt.action_id,
        receipt.action_kind,
        receipt.subject_id,
        receipt.artifact_ref_id,
        receipt.authorization,
        receipt.actor_task_id,
        receipt.actor_host_id,
        receipt.input_schema,
        work_models.CanonicalJson(receipt.input_json.encode("utf-8")),
        receipt.outcome_schema,
        work_models.CanonicalJson(receipt.outcome_json.encode("utf-8")),
        receipt.committed_at,
    )


def _damaged(
    attempt_id: AttemptId,
    receipt: query_models.ConsumedTransitionReceipt,
    action_kind: query_models.DamagedReceiptActionKind,
    defect: str,
) -> query_models.DamagedTransitionReceipt:
    return query_models.DamagedTransitionReceipt(
        attempt_id, receipt.history_id, receipt.committed_at, action_kind, defect
    )


def _historical_receipt_outcome(
    receipt: query_models.ConsumedTransitionReceipt,
) -> history.TransitionReceiptOutcome | None:
    """Read a retained historical receipt's outcome when it decodes; its absence is never damage."""

    if receipt.outcome_schema != "transition-receipt/v1":
        return None
    try:
        return msgspec.json.decode(
            receipt.outcome_json.encode("utf-8"), type=history.TransitionReceiptOutcome, strict=True
        )
    except msgspec.DecodeError:
        return None


def _decode_return(
    attempt_id: AttemptId, receipt: query_models.ConsumedTransitionReceipt
) -> query_models.ReturnedCondition | query_models.RetainedReturnedCondition | query_models.DamagedTransitionReceipt:
    """Decode a return-for-correction receipt with the canonical return decoder or the retained decision/v1 reader."""

    returned = decision_models.ActionKind.RETURN_FOR_CORRECTION
    match receipt.input_schema:
        case "return-for-correction/v1" | "pinboard-return-for-correction/v2":
            stored = _stored_receipt(attempt_id, receipt, returned)
            if isinstance(stored, query_models.DamagedTransitionReceipt):
                return stored
            decoded = checkpoint_packages.decode_correction_receipt(stored, str(attempt_id))
            if isinstance(decoded, DecisionFailure):
                return _damaged(attempt_id, receipt, returned, decoded.message)
            if decoded.outcome.evidence is None:
                return _damaged(attempt_id, receipt, returned, "The return outcome records no reason.")
            return query_models.ReturnedCondition(receipt.committed_at, decoded.outcome.evidence)
        case "decision/v1":
            historical = _historical_receipt_outcome(receipt)
            return query_models.RetainedReturnedCondition(
                receipt.committed_at, None if historical is None else historical.evidence
            )
        case _:
            return _damaged(attempt_id, receipt, returned, f"Unsupported return input schema {receipt.input_schema!r}.")


def _decode_continuation(
    attempt_id: AttemptId, receipt: query_models.ConsumedTransitionReceipt
) -> query_models.ContinuedCondition | query_models.DamagedTransitionReceipt:
    continued = decision_models.ActionKind.ACCEPT_REVIEW_AND_CONTINUE
    if receipt.outcome_schema != "transition-receipt/v1":
        return _damaged(attempt_id, receipt, continued, f"Unsupported outcome schema {receipt.outcome_schema!r}.")
    try:
        outcome = msgspec.json.decode(
            receipt.outcome_json.encode("utf-8"), type=history.TransitionReceiptOutcome, strict=True
        )
    except msgspec.DecodeError as error:
        return _damaged(
            attempt_id, receipt, continued, f"The outcome does not decode as transition-receipt/v1: {error}"
        )
    if outcome.outcome != continued.value:
        return _damaged(
            attempt_id, receipt, continued, "The outcome does not record review acceptance and continuation."
        )
    return query_models.ContinuedCondition(receipt.committed_at, outcome.evidence)


def _decode_checkpoint_acceptance_outcome(payload: bytes) -> history.CheckpointAcceptanceOutcome | str:
    """Decode one checkpoint-acceptance/v2 outcome, or name why it does not decode."""

    try:
        return msgspec.json.decode(payload, type=history.CheckpointAcceptanceOutcome, strict=True)
    except msgspec.DecodeError as error:
        return f"The outcome does not decode as checkpoint-acceptance/v2: {error}"


def _decode_checkpoint_acceptance(
    attempt_id: AttemptId, receipt: query_models.ConsumedTransitionReceipt
) -> (
    query_models.CheckpointAcceptedCondition
    | query_models.RetainedCheckpointAcceptedCondition
    | query_models.DamagedTransitionReceipt
):
    accepted = decision_models.ActionKind.ACCEPT_CHECKPOINT
    match receipt.outcome_schema:
        case "checkpoint-acceptance/v2":
            outcome = _decode_checkpoint_acceptance_outcome(receipt.outcome_json.encode("utf-8"))
            if isinstance(outcome, str):
                return _damaged(attempt_id, receipt, accepted, outcome)
            return query_models.CheckpointAcceptedCondition(receipt.committed_at, outcome.checkpoint, outcome.evidence)
        case "transition-receipt/v1":
            historical = _historical_receipt_outcome(receipt)
            return query_models.RetainedCheckpointAcceptedCondition(
                receipt.committed_at,
                None if historical is None else historical.checkpoint,
                None if historical is None else historical.evidence,
            )
        case _:
            return _damaged(attempt_id, receipt, accepted, f"Unsupported outcome schema {receipt.outcome_schema!r}.")


def _review_verdict(
    attempt: query_models.ItemStatusAttemptFacts,
    brief: work_brief_models.AcceptedBrief | work_brief_models.WorkBriefFailure,
    artifacts: ports.ItemStatusArtifactReader,
) -> query_models.ReviewVerdict | query_models.DamagedTransitionReceipt:
    """Derive the current attempt's verdict from its latest review-relevant receipt.

    A ready verdict needs the same identity-checked brief the current checkpoint was projected from, so one call
    never reports a brief readable for review and unreadable for the checkpoint.
    """

    event = attempt.review_event
    if event is None:
        return query_models.NoReviewVerdict()
    match event.action_kind:
        case decision_models.ActionKind.SUBMIT_REVIEW | decision_models.ActionKind.REFRESH_BASE:
            if attempt.state != work_models.AttemptState.REVIEW or isinstance(
                brief, work_brief_models.WorkBriefFailure
            ):
                return query_models.NoReviewVerdict()
            ready = artifacts.read_ready_candidate_review(attempt, brief)
            if ready is None:
                return query_models.NoReviewVerdict()
            reference = ready.reference
            return query_models.ReadyReviewVerdict(
                ready.candidate_revision,
                query_models.CandidateReviewArtifact(
                    int(reference.artifact_ref_id),
                    reference.selector,
                    reference.content_sha256,
                    reference.size_bytes,
                    reference.accepted_revision,
                ),
            )
        case decision_models.ActionKind.RETURN_FOR_CORRECTION:
            returned = _decode_return(attempt.attempt_id, event.receipt)
            if isinstance(returned, query_models.DamagedTransitionReceipt):
                return returned
            return query_models.ReturnedForCorrectionVerdict(
                int(event.receipt.history_id), returned.reason, event.rebound_since
            )
        case decision_models.ActionKind.ACCEPT_REVIEW_AND_CONTINUE:
            continued = _decode_continuation(attempt.attempt_id, event.receipt)
            if isinstance(continued, query_models.DamagedTransitionReceipt):
                return continued
            return query_models.AcceptedAndContinuedVerdict(continued.evidence)
        case decision_models.ActionKind.ACCEPT_CHECKPOINT:
            checkpoint = _decode_checkpoint_acceptance(attempt.attempt_id, event.receipt)
            if isinstance(checkpoint, query_models.DamagedTransitionReceipt):
                return checkpoint
            return query_models.CheckpointAcceptedVerdict(checkpoint.checkpoint)
        case _ as unreachable:
            assert_never(unreachable)


def _closure_action(
    kind: decision_models.ActionKind | released_receipt_compatibility.HistoricalActionKind,
) -> query_models.ItemClosureAction | None:
    match kind:
        case decision_models.ActionKind.COMPLETE:
            return query_models.ItemClosureAction.COMPLETE
        case decision_models.ActionKind.CANCEL:
            return query_models.ItemClosureAction.CANCEL
        case decision_models.ActionKind.CONSOLIDATE:
            return query_models.ItemClosureAction.CONSOLIDATE
        case decision_models.ActionKind.CLOSE:
            return query_models.ItemClosureAction.CLOSE
        case decision_models.ActionKind.MERGE_PROPOSAL:
            return query_models.ItemClosureAction.MERGE_PROPOSAL
        case decision_models.ActionKind.CLOSE_PR_REVIEW:
            return query_models.ItemClosureAction.CLOSE_PR_REVIEW
        case (
            decision_models.ActionKind.START_PR_REVIEW
            | decision_models.ActionKind.REVIEW_PR_BRIEF
            | decision_models.ActionKind.OBSERVE_PR_HEAD
            | decision_models.ActionKind.RECORD_PR_ROUND
            | decision_models.ActionKind.ACCEPT_CHECKPOINT
            | decision_models.ActionKind.ACCEPT_REVIEW_AND_CONTINUE
            | decision_models.ActionKind.ACTIVATE
            | decision_models.ActionKind.BLOCK
            | decision_models.ActionKind.BLOCK_ITEM
            | decision_models.ActionKind.CONTINUE
            | decision_models.ActionKind.DISPATCH
            | decision_models.ActionKind.INSPECT
            | decision_models.ActionKind.PREPARE
            | decision_models.ActionKind.CREATE_PROPOSAL
            | decision_models.ActionKind.PREVIEW_PARALLEL
            | decision_models.ActionKind.ORDER
            | decision_models.ActionKind.INSPECT_INITIATIVE
            | decision_models.ActionKind.REVIEW_CANDIDATE
            | decision_models.ActionKind.PAUSE
            | decision_models.ActionKind.REJECT_PROPOSAL
            | decision_models.ActionKind.RECORD_AMENDMENT
            | decision_models.ActionKind.RECORD_REPLACEMENT
            | decision_models.ActionKind.REBIND_ATTEMPT
            | decision_models.ActionKind.REFRESH_BASE
            | decision_models.ActionKind.REPORT_BLOCKER
            | decision_models.ActionKind.RESUME
            | decision_models.ActionKind.RETURN_FOR_CORRECTION
            | decision_models.ActionKind.RETAIN_TEMPORARILY
            | decision_models.ActionKind.REVISE_ITEM
            | decision_models.ActionKind.SUBMIT_REVIEW
            | released_receipt_compatibility.HistoricalActionKind.ACCEPT_PROPOSAL
            | released_receipt_compatibility.HistoricalActionKind.MARK_READY
            | released_receipt_compatibility.HistoricalActionKind.RETURN_PROPOSAL
            | released_receipt_compatibility.HistoricalActionKind.DEFER
            | released_receipt_compatibility.HistoricalActionKind.REOPEN
        ):
            return None
        case _ as unreachable:
            assert_never(unreachable)


def _project_closure(facts: query_models.ItemClosureFacts | None) -> query_models.ItemClosure | None:
    """Project closure from receipt row columns only; a non-terminal receipt yields no closure."""

    if facts is None or (action := _closure_action(facts.action_kind)) is None:
        return None
    closing = facts.closing_attempt
    return query_models.ItemClosure(
        action,
        facts.committed_at.isoformat(),
        None
        if closing is None
        else query_models.ClosingAttempt(str(closing.attempt_id), closing.branch, closing.candidate_revision),
    )


def presented_item_state(value: stored_state.StoredWorkItemState) -> stored_state.StoredWorkItemState:
    """Present released v6 intake state as the current ready state."""

    return stored_state.StoredWorkItemState.READY if value == stored_state.StoredWorkItemState.INTAKE else value


def _merge_readiness(
    attempt: query_models.ItemStatusAttemptFacts | None,
    verdict: query_models.ReviewVerdict,
    disposition: work_brief_models.CheckpointDisposition | None,
) -> query_models.MergeReadiness | None:
    if attempt is None:
        return None
    match verdict:
        case query_models.ReadyReviewVerdict(candidate_revision=candidate_revision) if disposition is not None:
            return query_models.ready_reviewed_merge_readiness(candidate_revision, attempt.base_revision, disposition)
        case (
            query_models.ReadyReviewVerdict()
            | query_models.NoReviewVerdict()
            | query_models.ReturnedForCorrectionVerdict()
            | query_models.AcceptedAndContinuedVerdict()
            | query_models.CheckpointAcceptedVerdict()
        ):
            return query_models.unreviewed_merge_readiness(attempt.base_revision)
        case _ as unreachable:
            assert_never(unreachable)


def project_item_status(
    reader: ports.ItemStatusReader,
    artifacts: ports.ItemStatusArtifactReader,
    work_item_id: WorkItemId,
    now: datetime,
    board: query_models.BoardPages,
) -> (
    DecisionResult[
        query_models.ItemStatus,
        Literal[
            DecisionFailureCode.ITEM_DEFINITION_INVALID,
            DecisionFailureCode.ITEM_NOT_FOUND,
            DecisionFailureCode.ITEM_STATUS_INCONSISTENT,
        ],
    ]
    | query_models.DamagedTransitionReceipt
):
    facts = reader.read_item_status(work_item_id)
    if facts is None:
        return DecisionFailure(DecisionFailureCode.ITEM_NOT_FOUND, f"Item '{work_item_id}' was not found.", None)
    item = facts.work_item
    if facts.definition_title is None:
        return DecisionFailure(
            DecisionFailureCode.ITEM_DEFINITION_INVALID, f"Item '{work_item_id}' has no definition.", None
        )
    attempt = None if not facts.attempts else facts.attempts[0]
    attempt_state = None if attempt is None else attempt.state
    allowed_attempt_states = stored_state.allowed_current_attempt_states(item.state)
    if attempt_state not in allowed_attempt_states:
        expected = " or ".join("none" if value is None else value.value for value in allowed_attempt_states)
        observed = "none" if attempt_state is None else attempt_state.value
        return DecisionFailure(
            DecisionFailureCode.ITEM_STATUS_INCONSISTENT,
            f"Item '{work_item_id}' state '{item.state.value}' conflicts with current attempt state '{observed}'.",
            FailureDetails(
                observed=(
                    FailureFact("item_id", str(item.work_item_id)),
                    FailureFact("item_state", item.state.value),
                    FailureFact("item_timing", None if item.timing is None else item.timing.value),
                    FailureFact("item_outcome_evidence", item.outcome_evidence),
                    FailureFact("item_next_action", item.next_action),
                    FailureFact("item_source", item.source),
                    FailureFact("item_notes", item.notes),
                    FailureFact("item_queue_position", item.queue_position),
                    FailureFact("attempt_id", None if attempt is None else str(attempt.attempt_id)),
                    FailureFact("attempt_state", observed),
                    FailureFact("attempt_candidate_revision", None if attempt is None else attempt.candidate_revision),
                ),
                mismatches=(FailureMismatch("current_attempt_state", expected, observed),),
                retry=RetryDisposition.DO_NOT_RETRY,
                effect=EffectDisposition.UNCHANGED,
                changed_surfaces=(),
                alternatives=(),
            ),
        )
    attempts: list[query_models.ItemStatusAttempt] = []
    verdict: query_models.ReviewVerdict = query_models.NoReviewVerdict()
    disposition: work_brief_models.CheckpointDisposition | None = None
    for selected in facts.attempts:
        if isinstance(selected.pause_reason, query_models.DamagedTransitionReceipt):
            return selected.pause_reason
        brief = artifacts.read_attempt_brief(selected)
        attempts.append(
            query_models.ItemStatusAttempt(
                str(selected.attempt_id),
                selected.state,
                selected.branch,
                selected.candidate_revision,
                selected.pause_reason,
                facts.batches_by_attempt.get(selected.attempt_id),
                _status_checkpoint(project_current_checkpoint(selected.attempt_id, selected.brief_reference, brief)),
                tuple(query_models.amendment_view(value) for value in selected.amendments),
            )
        )
        selected_verdict = _review_verdict(selected, brief, artifacts)
        if isinstance(selected_verdict, query_models.DamagedTransitionReceipt):
            return selected_verdict
        verdict = selected_verdict
        disposition = (
            None
            if isinstance(brief, work_brief_models.WorkBriefFailure)
            else work_briefs.accepted_brief_disposition(brief)
        )
    proposals, prerequisites = _proposal_maps(facts.proposals)
    accepted = frozenset(
        target
        for value in facts.dependencies
        if value.checkpoint_accepted
        and isinstance((target := history.dependency_from_payload(value.target)), work_models.CheckpointDependency)
    )
    return query_models.ItemStatus(
        "pinboard-item-status/v7",
        "sqlite-v21",
        str(facts.project_revision),
        str(item.work_item_id),
        facts.definition_title,
        presented_item_state(item.state),
        item.timing,
        item.outcome_evidence,
        item.source,
        item.queue_position,
        query_models.IntakeContext("original-context", item.next_action, item.notes),
        tuple(attempts),
        verdict,
        _merge_readiness(None if not facts.attempts else facts.attempts[-1], verdict, disposition),
        _project_closure(facts.closure),
        _project_selected_preparation_status(facts.preparation, now),
        board,
        facts.dependencies,
        tuple(
            _dependency_reason(
                proposals, prerequisites, work_item_id, history.dependency_from_payload(value.target), accepted
            )
            for value in facts.dependencies
        ),
        _proposal_origin(proposals, work_item_id),
        _replacement_warning(facts.replacement, facts.replacement_disposition),
        None
        if (
            hold := project_hold(
                attempt is not None,
                facts.unblocker,
                tuple(
                    unblockers.DependencyCondition(target, work_models.dependency_fate(target, outcome, accepted))
                    for target, outcome in facts.dependency_outcomes
                ),
                unblockers.unresolved_replacement_item(facts.replacement, facts.replacement_disposition),
            )
        )
        is None
        else unblockers.hold_status(hold),
        facts.design_note,
    )


def project_branch_owners(reader: ports.BranchOwnerReader, branch: str) -> query_models.BranchOwners | None:
    """Return every retained item and attempt that recorded this exact branch, or None when none did."""

    facts = reader.read_branch_owners(branch)
    if not facts.owners:
        return None
    return query_models.BranchOwners(
        "pinboard-branch-owners/v1",
        "sqlite-v21",
        str(facts.project_revision),
        branch,
        tuple(
            query_models.BranchOwner(
                str(owner.work_item_id),
                owner.item_state,
                str(owner.attempt_id),
                owner.item_state.value
                if owner.item_state == stored_state.StoredWorkItemState.SUPERSEDED
                else "cancelled"
                if owner.item_state == stored_state.StoredWorkItemState.DROPPED
                else owner.attempt_state.value,
            )
            for owner in facts.owners
        ),
    )


def _checkpoint_selection(
    work_item_id: WorkItemId,
    state: stored_state.StoredWorkItemState,
    attempt_id: AttemptId,
    checkpoint: query_models.IntegrationCheckpointFacts,
) -> (
    query_models.CheckpointSelection
    | query_models.IntegrationCandidateUnavailable
    | query_models.DamagedTransitionReceipt
):
    accepted = decision_models.ActionKind.ACCEPT_CHECKPOINT
    stored = _stored_receipt(attempt_id, checkpoint.receipt, accepted)
    if isinstance(stored, query_models.DamagedTransitionReceipt):
        return stored
    try:
        outcome = msgspec.json.decode(
            bytes(stored.outcome_payload), type=history.CheckpointAcceptanceOutcome, strict=True
        )
    except msgspec.DecodeError as error:
        return _damaged(
            attempt_id,
            checkpoint.receipt,
            accepted,
            f"The outcome does not decode as checkpoint-acceptance/v2: {error}",
        )
    if outcome.outcome != accepted.value:
        return _damaged(attempt_id, checkpoint.receipt, accepted, "The outcome does not record checkpoint acceptance.")
    if checkpoint.package_reference is None:
        return query_models.IntegrationCandidateUnavailable(
            work_item_id,
            state,
            attempt_id,
            query_models.IntegrationUnavailableReason.CHECKPOINT_WITHOUT_CANDIDATE_SNAPSHOT,
        )
    return query_models.CheckpointSelection(
        attempt_id, work_item_id, outcome.checkpoint, outcome.candidate, stored, checkpoint.package_reference
    )


def select_integration_source(
    facts: query_models.IntegrationFacts,
) -> (
    query_models.IntegrationSourceSelection
    | query_models.IntegrationCandidateUnavailable
    | query_models.DamagedTransitionReceipt
):
    """Select the item's reviewed candidate whose accepted diff an integration check compares.

    A live attempt's protected candidate wins; otherwise that attempt's latest checkpoint
    acceptance applies. A done item uses its completion's closing candidate. Accepted-and-
    continued candidates and earlier checkpoints are never selected.
    """

    state = presented_item_state(facts.state)
    unavailable = query_models.IntegrationUnavailableReason
    if stored_state.live_work_state(facts.state) is None:
        closing = facts.closing_attempt
        if facts.closure_action is None:
            return query_models.IntegrationCandidateUnavailable(
                facts.work_item_id, state, None, unavailable.CLOSURE_UNKNOWN
            )
        if facts.closure_action != decision_models.ActionKind.COMPLETE:
            return query_models.IntegrationCandidateUnavailable(
                facts.work_item_id, state, None, unavailable.CLOSED_WITHOUT_COMPLETION
            )
        if closing is None:
            return query_models.IntegrationCandidateUnavailable(
                facts.work_item_id, state, None, unavailable.NO_REVIEWED_CANDIDATE
            )
        if closing.candidate_snapshot is None:
            return query_models.IntegrationCandidateUnavailable(
                facts.work_item_id,
                state,
                closing.attempt_id,
                unavailable.NO_REVIEWED_CANDIDATE
                if closing.candidate_revision is None
                else unavailable.PRE_SNAPSHOT_CANDIDATE,
            )
        return query_models.CompletionSelection(closing.candidate_snapshot)
    attempt = facts.current_attempt
    if attempt is None:
        return query_models.IntegrationCandidateUnavailable(
            facts.work_item_id, state, None, unavailable.NO_REVIEWED_CANDIDATE
        )
    if attempt.candidate_revision is not None:
        if attempt.candidate_snapshot is None:
            return query_models.IntegrationCandidateUnavailable(
                facts.work_item_id, state, attempt.attempt_id, unavailable.PRE_SNAPSHOT_CANDIDATE
            )
        return query_models.ProtectedReviewSelection(attempt.candidate_snapshot)
    if attempt.latest_checkpoint is None:
        return query_models.IntegrationCandidateUnavailable(
            facts.work_item_id, state, attempt.attempt_id, unavailable.NO_REVIEWED_CANDIDATE
        )
    return _checkpoint_selection(facts.work_item_id, state, attempt.attempt_id, attempt.latest_checkpoint)


def select_item_definition(
    reader: ports.ItemDefinitionReader, work_item_id: WorkItemId
) -> DecisionResult[
    query_models.ItemDefinition,
    Literal[DecisionFailureCode.ITEM_DEFINITION_INVALID, DecisionFailureCode.ITEM_NOT_FOUND],
]:
    selected = reader.read_item_definition(work_item_id)
    if selected.item_subject_revision is None:
        return DecisionFailure(DecisionFailureCode.ITEM_NOT_FOUND, f"Item '{work_item_id}' does not exist.", None)
    if selected.definition is None:
        return DecisionFailure(
            DecisionFailureCode.ITEM_DEFINITION_INVALID,
            f"Item '{work_item_id}' has no accepted definition.",
            None,
        )
    return query_models.ItemDefinition(
        "pinboard-item-definition/v1",
        "sqlite-v21",
        selected.project_revision,
        work_item_id,
        selected.item_subject_revision,
        selected.definition.revision,
        selected.definition.digest,
        query_models.project_definition(selected.definition.definition),
    )


def select_item_definition_history(
    reader: ports.ItemDefinitionReader,
    work_item_id: WorkItemId,
    *,
    limit: int,
    before_revision: int | None,
) -> DecisionResult[query_models.ItemDefinitionHistory, Literal[DecisionFailureCode.ITEM_NOT_FOUND]]:
    selected = reader.read_item_definition_history(work_item_id, limit=limit, before_revision=before_revision)
    if not selected.item_exists:
        return DecisionFailure(DecisionFailureCode.ITEM_NOT_FOUND, f"Item '{work_item_id}' does not exist.", None)
    visible = selected.revisions[:limit]
    rows = tuple(
        query_models.ItemDefinitionHistoryRow(
            value.revision,
            value.digest,
            query_models.project_definition(value.definition),
            value.reason,
            value.source_task_id,
            value.accepted_at.isoformat(),
            value.before_digest,
            value.after_digest,
            value.accepted_project_revision,
        )
        for value in visible
    )
    return query_models.ItemDefinitionHistory(
        "pinboard-item-definition-history/v1",
        "sqlite-v21",
        selected.project_revision,
        work_item_id,
        rows,
        rows[-1].revision if len(selected.revisions) > limit else None,
    )


def _classify_parallel_exclusion_reasons(
    item: query_models.ParallelPreviewItemFacts,
    operation_time: datetime,
) -> tuple[query_models.ParallelReason, ...]:
    item_id = item.work_item_id
    match item.state:
        case work_models.WorkState.READY | work_models.WorkState.ACTIVE:
            pass
        case work_models.WorkState.PAUSED | work_models.WorkState.BLOCKED | work_models.WorkState.REVIEW:
            return (
                query_models.ParallelReason(
                    query_models.ParallelReasonCode.STATE_NOT_LAUNCHABLE,
                    f"Item '{item_id}' is {item.state.value}; only ready items and unowned active attempts can launch.",
                ),
            )
        case _ as unreachable:
            assert_never(unreachable)
    if (
        item.preparation is not None
        and item.preparation.status == authority_models.PreparationLeaseStatus.ACTIVE
        and item.preparation.expires_at > operation_time
    ):
        return (
            query_models.ParallelReason(
                query_models.ParallelReasonCode.PREPARATION_OWNED,
                f"Item '{item_id}' is being prepared until {item.preparation.expires_at.isoformat()}.",
            ),
        )
    if item.unsatisfied_dependencies:
        return (
            query_models.ParallelReason(
                query_models.ParallelReasonCode.DEPENDENCY_UNSATISFIED,
                f"Item '{item_id}' has unsatisfied prerequisites: {', '.join(query_models.dependency_label(history.dependency_payload(value)) for value in item.unsatisfied_dependencies)}.",
            ),
        )
    if (
        item.attempt is not None
        and item.attempt.state == work_models.AttemptState.ACTIVE
        and item.attempt.authority_status == authority_models.AttemptLeaseStatus.ACTIVE
        and item.attempt.authority_expires_at is not None
        and operation_time < item.attempt.authority_expires_at
    ):
        return (
            query_models.ParallelReason(
                query_models.ParallelReasonCode.ATTEMPT_OWNED,
                f"Active attempt '{item.attempt.attempt_id}' is owned until "
                f"{item.attempt.authority_expires_at.isoformat()}.",
            ),
        )
    return ()


def _project_parallel_preview_facts(
    facts: query_models.ParallelPreviewFacts,
    selection: query_models.ParallelSelection,
    now: datetime,
) -> query_models.ParallelPreview:
    items: list[query_models.ParallelItem] = []
    for item in facts.items:
        reasons = _classify_parallel_exclusion_reasons(item, now)
        common = (
            str(item.work_item_id),
            item.label,
            item.state,
            None if item.attempt is None else str(item.attempt.attempt_id),
            item.dependency_conditions,
        )
        items.append(
            query_models.ExcludedParallelItem(*common, reasons)
            if reasons
            else query_models.LaunchableParallelItem(*common)
        )
    return query_models.ParallelPreview(
        "pinboard-parallel-preview/v1",
        str(facts.project_revision),
        selection,
        selection == query_models.ParallelSelection.ALL_SAFE
        or not any(isinstance(item, query_models.ExcludedParallelItem) for item in items),
        tuple(sorted(items, key=_parallel_item_key)),
    )


def project_current_parallel_preview(snapshot: LedgerSnapshot, *, now: datetime) -> query_models.ParallelPreview:
    """Project all-safe parallel work from current decision facts only."""

    definitions = {value.work_item_id: value.definition for value in snapshot.definitions}
    attempts = {value.attempt: value for value in snapshot.attempts}
    attempt_authorities = {value.attempt: value for value in snapshot.command_attempt_authorities}
    preparations = {value.work_item_id: value for value in snapshot.command_preparation_authorities}
    unsatisfied_ids = snapshot.unsatisfied_dependency_ids
    items: list[query_models.ParallelPreviewItemFacts] = []
    for item in snapshot.items:
        unsatisfied = tuple(
            target
            for target in item.depends_on
            if not work_models.dependency_satisfied(
                target, work_models.dependency_item(target) not in unsatisfied_ids, snapshot.accepted_checkpoints
            )
        )
        unsatisfied_set = frozenset(unsatisfied)
        command_preparation = preparations.get(item.work_item_id)
        preparation = (
            None
            if command_preparation is None
            else query_models.ParallelPreparationFacts(
                authority_models.PreparationLeaseStatus.ACTIVE,
                command_preparation.expires_at,
            )
        )
        stored_attempt = None if item.attempt is None else attempts.get(item.attempt)
        attempt = None
        if stored_attempt is not None and stored_attempt.state != work_models.AttemptState.DONE:
            command_authority = attempt_authorities.get(stored_attempt.attempt)
            attempt = query_models.ParallelAttemptFacts(
                stored_attempt.attempt,
                stored_attempt.state,
                None if command_authority is None else authority_models.AttemptLeaseStatus.ACTIVE,
                None if command_authority is None else command_authority.expires_at,
            )
        items.append(
            query_models.ParallelPreviewItemFacts(
                item.work_item_id,
                definitions[item.work_item_id].title,
                item.state,
                unsatisfied,
                preparation,
                attempt,
                tuple(
                    query_models.DependencyStatus(
                        history.dependency_payload(target),
                        target not in unsatisfied_set,
                        target in snapshot.accepted_checkpoints,
                    )
                    for target in item.depends_on
                ),
            )
        )
    return _project_parallel_preview_facts(
        query_models.ParallelPreviewFacts(int(snapshot.revision), tuple(items)),
        query_models.ParallelSelection.ALL_SAFE,
        now,
    )


def select_parallel_preview(
    reader: ports.ParallelPreviewReader,
    *,
    selected: tuple[str, ...],
    now: datetime,
) -> query_models.ParallelPreview | query_models.ParallelSelectionInvalid:
    facts = reader.read_parallel_preview(tuple(WorkItemId(item_id) for item_id in selected))
    if facts is None:
        return query_models.ParallelSelectionInvalid("Selected item identities must be current items.")
    return _project_parallel_preview_facts(facts, query_models.ParallelSelection.SELECTED, now)


def present_parallel_preview(preview: query_models.ParallelPreview) -> query_models.ParallelPreviewView:
    """Preserve the neutral v1 launchable/excluded grouping for sibling transports."""
    launchable: list[query_models.ParallelItemView] = []
    excluded: list[query_models.ParallelItemView] = []
    for item in preview.items:
        match item:
            case query_models.LaunchableParallelItem():
                launchable.append(
                    query_models.ParallelItemView(
                        item.item_id,
                        item.label,
                        item.state.value,
                        item.attempt_id,
                        "launchable",
                        (),
                        item.dependency_conditions,
                    )
                )
            case query_models.ExcludedParallelItem(reasons=reasons):
                excluded.append(
                    query_models.ParallelItemView(
                        item.item_id,
                        item.label,
                        item.state.value,
                        item.attempt_id,
                        "excluded",
                        reasons,
                        item.dependency_conditions,
                    )
                )
            case _ as unreachable:
                assert_never(unreachable)
    match preview.selection:
        case query_models.ParallelSelection.SELECTED:
            selection = "selected"
        case query_models.ParallelSelection.ALL_SAFE:
            selection = "all-safe"
        case _ as unreachable:
            assert_never(unreachable)
    return query_models.ParallelPreviewView(
        "pinboard-parallel-preview/v1", preview.revision, selection, preview.safe, tuple(launchable), tuple(excluded)
    )
