"""Identify the recovery tools and dispatch leaves for the selected return state."""

from pinboard.application import ports, query_models, work_brief_models
from pinboard.domain import decision_models

CURRENT = (
    "Call pinboard_return_context with selection.kind 'current-candidate', assess the current checkout, "
    "then use pinboard_dispatch choice.kind 'candidate-correction'."
)
HISTORICAL = (
    "Call pinboard_return_context with selection.kind 'historical' for provenance. For a cross-boundary "
    "replacement, assess the current candidate and use pinboard_dispatch choice.kind 'replacement-readiness'. "
    "For a local replacement, use pinboard_dispatch choice.kind 'ordinary'."
)
REPLACEMENT = (
    "Call pinboard_return_context with selection.kind 'historical', verify the original return and snapshot, "
    "observe the current identity with pinboard_candidate_observe, and refresh the independent assessment. "
    "Use pinboard_dispatch choice.kind 'replacement-readiness'."
)


def latest_review_event(
    store: ports.WorkStore, attempt: query_models.NonterminalAttemptContextFacts
) -> query_models.ReviewEventFacts | None:
    status = store.read_item_status(attempt.work_item_id)
    if status is None:
        return None
    return next((value.review_event for value in status.attempts if value.attempt_id == attempt.attempt_id), None)


def discovery_guidance(
    event: query_models.ReviewEventFacts | None,
    attempt: query_models.NonterminalAttemptContextFacts,
    brief: work_brief_models.AcceptedBrief,
) -> str:
    if isinstance(brief, work_brief_models.SmallWorkBrief):
        return "The small brief is delivered inline under attempt authority."
    route = attempt.work_item.route_facts
    cross_boundary = isinstance(brief.checkpoint, work_brief_models.CrossBoundaryCheckpoint)
    if event is not None and event.action_kind == decision_models.ActionKind.RETURN_FOR_CORRECTION:
        return_id = event.receipt.history_id
        if not event.rebound_since:
            return f"Return {return_id} is current. {CURRENT}"
        if cross_boundary:
            return f"Return {return_id} is historical after rebind. {REPLACEMENT}"
        return (
            f"Return {return_id} is historical after rebind. Read pinboard_return_context selection.kind "
            "'historical' for provenance, then use pinboard_dispatch choice.kind 'ordinary'."
        )
    if (
        cross_boundary
        and (route is None or route.size_class.requires_cross_boundary_brief_review)
        and attempt.brief_review_binding is None
    ):
        return "Use pinboard_brief_review operation 'status', then pinboard_dispatch choice.kind 'reviewed'."
    return "Use pinboard_dispatch choice.kind 'ordinary'."
