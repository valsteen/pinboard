"""Identify the recovery tools and dispatch leaves for the selected return state."""

from typing import Literal, assert_never

from pinboard.application import candidate_snapshots, ports, query_models, work_brief_models
from pinboard.domain import decision_models
from pinboard.domain.errors import FailureMismatch

CURRENT = (
    "Call pinboard_return_context with selection.kind 'current-candidate', assess the current checkout, "
    "then use pinboard_dispatch dispatch.kind 'candidate-correction'."
)
HISTORICAL = (
    "Call pinboard_return_context with selection.kind 'historical' for provenance. For a cross-boundary "
    "replacement, assess the current candidate and use pinboard_dispatch dispatch.kind 'replacement-readiness'. "
    "For a local replacement, use pinboard_dispatch dispatch.kind 'ordinary'."
)
REPLACEMENT = (
    "Call pinboard_return_context with selection.kind 'historical', verify the original return and snapshot, "
    "observe the current identity with pinboard_candidate_observe, and refresh the independent assessment. "
    "Use pinboard_dispatch dispatch.kind 'replacement-readiness'."
)
REBIND = (
    "Discover action_id.kind 'rebind-attempt' for this attempt in pinboard_actions. Bind the follow-up checkout "
    "through pinboard_transition, supplying early_landing when this attempt's unreviewed work landed on target. "
    "Then rediscover action_id.kind 'dispatch' for the rebound attempt."
)


def latest_review_event(
    store: ports.WorkStore, attempt: query_models.NonterminalAttemptContextFacts
) -> query_models.ReviewEventFacts | None:
    status = store.read_item_status(attempt.work_item_id)
    if status is None:
        return None
    return next((value.review_event for value in status.attempts if value.attempt_id == attempt.attempt_id), None)


def lineage_mismatches(
    brief: work_brief_models.WorkBrief,
    snapshot: candidate_snapshots.CandidateSnapshot,
    branch: str,
    head: str,
    working_tree_head_field: Literal["checkout_head", "checkout_preimage"],
) -> tuple[FailureMismatch, ...]:
    match snapshot:
        case (
            candidate_snapshots.WorkingTreeCandidateSnapshot()
            | candidate_snapshots.DeclaredWorkingTreeCandidateSnapshot()
        ):
            head_field, expected_head = working_tree_head_field, snapshot.preimage_revision
        case candidate_snapshots.CommitCandidateSnapshot() | candidate_snapshots.DeclaredCommitCandidateSnapshot():
            head_field, expected_head = "checkout_head", snapshot.candidate
        case _ as unreachable:
            assert_never(unreachable)
    return tuple(
        value
        for value in (
            FailureMismatch("snapshot_branch", brief.branch, snapshot.branch),
            FailureMismatch("snapshot_base", brief.base_revision, snapshot.accepted_base_revision),
            FailureMismatch("checkout_branch", snapshot.branch, branch),
            FailureMismatch(head_field, expected_head, head),
        )
        if value.expected != value.observed
    )


def correction_guidance(mismatches: tuple[FailureMismatch, ...]) -> str:
    if any(value.field in {"snapshot_branch", "snapshot_base", "snapshot_preimage"} for value in mismatches):
        return REBIND
    if any(value.field in {"checkout_branch", "checkout_head", "checkout_preimage"} for value in mismatches):
        return (
            f"If this checkout is the follow-up, use the rebind route. {REBIND} "
            "To correct the original submission, select the checkout at the expected returned branch and HEAD, "
            "then call pinboard_return_context with selection.kind 'current-candidate'."
        )
    return CURRENT


def discovery_guidance(
    event: query_models.ReviewEventFacts | None,
    attempt: query_models.NonterminalAttemptContextFacts,
    brief: work_brief_models.AcceptedBrief,
    current_guidance: str,
) -> str:
    if isinstance(brief, work_brief_models.SmallWorkBrief):
        return "The small brief is delivered inline under attempt authority."
    route = attempt.work_item.route_facts
    cross_boundary = isinstance(brief.checkpoint, work_brief_models.CrossBoundaryCheckpoint)
    if event is not None and event.action_kind == decision_models.ActionKind.RETURN_FOR_CORRECTION:
        return_id = event.receipt.history_id
        if not event.rebound_since:
            return f"Return {return_id} is current. {current_guidance}"
        if cross_boundary:
            return f"Return {return_id} is historical after rebind. {REPLACEMENT}"
        return (
            f"Return {return_id} is historical after rebind. Read pinboard_return_context selection.kind "
            "'historical' for provenance, then use pinboard_dispatch dispatch.kind 'ordinary'."
        )
    if (
        cross_boundary
        and (route is None or route.size_class.requires_cross_boundary_brief_review)
        and attempt.brief_review_binding is None
    ):
        return "Use pinboard_brief_review operation 'status', then pinboard_dispatch dispatch.kind 'reviewed'."
    return "Use pinboard_dispatch dispatch.kind 'ordinary'."
