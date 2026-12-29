"""Convert a live attempt's legal actions and next operation to their closed MCP result shapes."""

from typing import Literal, assert_never

from pinboard.application import query_models
from pinboard.domain import decision_models
from pinboard.mcp import contracts


def _live_item_action(
    action: decision_models.RecordReplacementAction
    | decision_models.RetainTemporarilyAction
    | decision_models.ReviseWorkItemAction,
) -> contracts.LiveItemAction:
    match action:
        case decision_models.RecordReplacementAction():
            return contracts.LiveItemAction("record-replacement")
        case decision_models.RetainTemporarilyAction():
            return contracts.LiveItemAction("retain-temporarily")
        case decision_models.ReviseWorkItemAction():
            return contracts.LiveItemAction("revise-item")
        case _ as unreachable:
            assert_never(unreachable)


def held_item_action(
    action: decision_models.RecordReplacementAction
    | decision_models.CloseAction
    | decision_models.RetainTemporarilyAction
    | decision_models.ReviseWorkItemAction
    | decision_models.ResumeAction,
) -> contracts.HeldItemAction:
    match action:
        case decision_models.RecordReplacementAction():
            return contracts.HeldItemAction("record-replacement")
        case decision_models.CloseAction():
            return contracts.HeldItemAction("close")
        case decision_models.RetainTemporarilyAction():
            return contracts.HeldItemAction("retain-temporarily")
        case decision_models.ReviseWorkItemAction():
            return contracts.HeldItemAction("revise-item")
        case decision_models.ResumeAction():
            return contracts.HeldItemAction("resume")
        case _ as unreachable:
            assert_never(unreachable)


def active_legal_action(action: decision_models.ActiveAttemptLegalAction) -> contracts.ActiveLegalAction:
    match action:
        case decision_models.ContinueAction():
            return contracts.ActiveAttemptAction("continue")
        case decision_models.DispatchAction():
            return contracts.ActiveAttemptAction("dispatch")
        case decision_models.RecordAmendmentAction():
            return contracts.ActiveAttemptAction("record-amendment")
        case decision_models.RebindAttemptAction():
            return contracts.ActiveAttemptAction("rebind-attempt")
        case decision_models.PauseAction():
            return contracts.ActiveAttemptAction("pause")
        case decision_models.BlockAttemptAction():
            return contracts.ActiveAttemptAction("block")
        case decision_models.CompleteAction():
            return contracts.ActiveAttemptAction("complete")
        case (
            decision_models.RecordReplacementAction()
            | decision_models.RetainTemporarilyAction()
            | decision_models.ReviseWorkItemAction()
        ):
            return _live_item_action(action)
        case _ as unreachable:
            assert_never(unreachable)


def review_legal_action(action: decision_models.ReviewAttemptLegalAction) -> contracts.ReviewLegalAction:
    match action:
        case decision_models.ReturnForCorrectionAction():
            return contracts.ReviewAttemptAction("return-for-correction")
        case decision_models.ReviewCandidateAction():
            return contracts.ReviewAttemptAction("review-candidate")
        case decision_models.RefreshBaseAction():
            return contracts.ReviewAttemptAction("refresh-base")
        case decision_models.RebindAttemptAction():
            return contracts.ReviewAttemptAction("rebind-attempt")
        case decision_models.AcceptCheckpointAction():
            return contracts.ReviewAttemptAction("accept-checkpoint")
        case decision_models.AcceptReviewAndContinueAction():
            return contracts.ReviewAttemptAction("accept-review-and-continue")
        case decision_models.RecordAmendmentAction():
            return contracts.ReviewAttemptAction("record-amendment")
        case decision_models.PauseAction():
            return contracts.ReviewAttemptAction("pause")
        case decision_models.CompleteAction():
            return contracts.ReviewAttemptAction("complete")
        case (
            decision_models.RecordReplacementAction()
            | decision_models.RetainTemporarilyAction()
            | decision_models.ReviseWorkItemAction()
        ):
            return _live_item_action(action)
        case _ as unreachable:
            assert_never(unreachable)


def paused_legal_action(action: decision_models.PausedAttemptLegalAction) -> contracts.PausedLegalAction:
    match action:
        case decision_models.CompleteAction():
            return contracts.PausedAttemptAction("complete")
        case decision_models.RebindAttemptAction():
            return contracts.PausedAttemptAction("rebind-attempt")
        case (
            decision_models.RecordReplacementAction()
            | decision_models.CloseAction()
            | decision_models.RetainTemporarilyAction()
            | decision_models.ReviseWorkItemAction()
            | decision_models.ResumeAction()
        ):
            return held_item_action(action)
        case _ as unreachable:
            assert_never(unreachable)


def active_next_action(action: query_models.ActiveNextAction) -> contracts.ActiveNextAction:
    match action:
        case decision_models.ContinueAction():
            return contracts.ActiveNextAction("continue")
        case decision_models.DispatchAction():
            return contracts.ActiveNextAction("dispatch")
        case decision_models.RebindAttemptAction():
            return contracts.ActiveNextAction("rebind-attempt")
        case decision_models.PauseAction():
            return contracts.ActiveNextAction("pause")
        case decision_models.CompleteAction():
            return contracts.ActiveNextAction("complete")
        case _ as unreachable:
            assert_never(unreachable)


def _pending_relation(relation: query_models.PendingCandidateRelation) -> contracts.PendingCandidateRelation:
    match relation:
        case query_models.IntegrationRelation.CANDIDATE_PENDING_ON_ACCEPTED_BASE:
            return "candidate-pending-on-accepted-base"
        case query_models.IntegrationRelation.CANDIDATE_PENDING_ON_SQUASH_EQUIVALENT_BASE:
            return "candidate-pending-on-squash-equivalent-base"
        case _ as unreachable:
            assert_never(unreachable)


def _recoverable_status(status: query_models.RecoverableEffectStatus) -> Literal["denied", "unknown", "missing"]:
    match status:
        case query_models.RuntimeEffectStatus.DENIED:
            return "denied"
        case query_models.RuntimeEffectStatus.UNKNOWN:
            return "unknown"
        case None:
            return "missing"
        case _ as unreachable:
            assert_never(unreachable)


def _review_next_action(action: query_models.ReviewNextAction) -> contracts.ReviewNextAction:
    match action:
        case decision_models.AcceptCheckpointAction():
            return contracts.ReviewNextAction("accept-checkpoint")
        case decision_models.CompleteAction():
            return contracts.ReviewNextAction("complete")
        case decision_models.ReturnForCorrectionAction():
            return contracts.ReviewNextAction("return-for-correction")
        case decision_models.RebindAttemptAction():
            return contracts.ReviewNextAction("rebind-attempt")
        case _ as unreachable:
            assert_never(unreachable)


def review_operation(operation: query_models.ReviewContinuationOperation) -> contracts.ReviewContinuationOperation:
    match operation:
        case query_models.ReviewActionContinuation(action=action, condition=condition):
            return contracts.ReviewContinuationAction(_review_next_action(action), condition)
        case query_models.ReviewContinuation(candidate_revision=candidate, required_capability=capability):
            return contracts.ContinuationReview(candidate, capability)
        case query_models.ReconcileRepositoryContinuation(candidate_revision=candidate, condition=condition):
            return contracts.ContinuationReconcileRepository(candidate, condition)
        case query_models.RefreshTargetContinuation(target_revision=target_revision):
            return contracts.ContinuationRefreshTarget(target_revision)
        case query_models.PermissionRecoveryContinuation(target_revision=target_revision, effect=effect, status=status):
            return contracts.ContinuationPermissionRecovery(target_revision, effect, _recoverable_status(status))
        case query_models.RepositoryDispositionContinuation(target_revision=target_revision, relation=relation):
            return contracts.ContinuationRepositoryDisposition(target_revision, _pending_relation(relation))
        case query_models.CommitThenReinspectContinuation(target_revision=target_revision, relation=relation):
            return contracts.ContinuationCommitThenReinspect(target_revision, _pending_relation(relation))
        case query_models.RepositoryCleanupContinuation(target_revision=target_revision):
            return contracts.ContinuationRepositoryCleanup(target_revision)
        case _ as unreachable:
            assert_never(unreachable)


def _held_next_action(action: query_models.HeldNextAction) -> contracts.HeldNextAction:
    match action:
        case decision_models.ResumeAction():
            return contracts.HeldNextAction("resume")
        case decision_models.CloseAction():
            return contracts.HeldNextAction("close")
        case _ as unreachable:
            assert_never(unreachable)


def held_operation(operation: query_models.HeldContinuationOperation) -> contracts.HeldContinuationOperation:
    match operation:
        case query_models.HeldActionContinuation(action=action, condition=condition):
            return contracts.HeldContinuationAction(_held_next_action(action), condition)
        case query_models.DependencyContinuation(dependencies=dependencies):
            return contracts.ContinuationDependencies(dependencies)
        case _ as unreachable:
            assert_never(unreachable)
