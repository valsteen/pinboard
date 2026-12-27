"""Select the next executable operation for an active attempt."""

from typing import Literal, assert_never

from pinboard.application import query_models, work_brief_models, work_briefs
from pinboard.domain import decision_models
from pinboard.domain.errors import DecisionFailure, DecisionFailureCode, DecisionResult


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


def select_active_operation(
    context: query_models.NonterminalAttemptContextFacts,
    actions: tuple[decision_models.ActiveAttemptLegalAction, ...],
    brief: work_brief_models.AcceptedBrief,
    active_worker: bool,
    continued_ready: bool,
) -> DecisionResult[query_models.ActiveActionContinuation, Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE]]:
    completion = delivery = rebind = pause = None
    legacy = isinstance(brief, work_brief_models.CompatibilityWorkBriefV4)
    inline = isinstance(brief, work_brief_models.SmallWorkBrief)
    for action in actions:
        match action:
            case decision_models.CompleteAction():
                if (
                    not legacy
                    and continued_ready
                    and not context.checkpoint_requires_rebind
                    and not isinstance(
                        work_briefs.accepted_brief_disposition(brief), work_brief_models.ContinueCheckpointDisposition
                    )
                ):
                    completion = query_models.ActiveActionContinuation(
                        action, "Discover complete with the applicable continued ready review."
                    )
            case decision_models.DispatchAction():
                if not legacy and not (active_worker or inline):
                    delivery = query_models.ActiveActionContinuation(
                        action,
                        "Discover dispatch in pinboard_actions for this attempt to select the current pinboard_dispatch leaf.",
                    )
            case decision_models.ContinueAction():
                if not legacy and (active_worker or inline):
                    delivery = query_models.ActiveActionContinuation(
                        action,
                        "Follow the accepted brief and current amendments, then submit-review with the worker's lease.",
                    )
            case decision_models.RebindAttemptAction():
                rebind = query_models.ActiveActionContinuation(
                    action, work_briefs.V4_RECOVERY if legacy else _rebind_guidance(context)
                )
            case decision_models.PauseAction():
                pause = query_models.ActiveActionContinuation(
                    action,
                    work_briefs.V4_RECOVERY
                    if legacy
                    else "Preserve the attempt before binding a revised accepted brief.",
                )
            case (
                decision_models.BlockAttemptAction()
                | decision_models.RecordAmendmentAction()
                | decision_models.RecordReplacementAction()
                | decision_models.RetainTemporarilyAction()
                | decision_models.ReviseWorkItemAction()
            ):
                pass
            case _ as unreachable:
                assert_never(unreachable)
    return completion or delivery or rebind or pause or no_supported_continuation(context)


def no_supported_continuation(
    context: query_models.NonterminalAttemptContextFacts,
) -> DecisionFailure[Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE]]:
    return DecisionFailure(
        DecisionFailureCode.ACTION_NOT_AVAILABLE,
        f"Attempt '{context.attempt_id}' has no supported continuation among its current legal actions.",
        None,
    )
