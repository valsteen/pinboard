"""Identify the recovery tools and dispatch leaves for the selected return state."""

from typing import Literal, assert_never

from pinboard.application import candidate_snapshots, ports, query_models, work_brief_models
from pinboard.domain.errors import FailureMismatch

CURRENT = (
    "Call pinboard_return_context with selection.kind 'current-candidate', assess the current checkout, "
    "then use pinboard_dispatch dispatch.kind 'candidate-correction'."
)
_HISTORICAL_RETURN = (
    "Call pinboard_return_context with selection.kind 'historical' and verify the original return and snapshot."
)
_REPLACEMENT_ASSESSMENT = (
    "observe the current identity with pinboard_candidate_observe, obtain an independent assessment, "
    "then use pinboard_dispatch dispatch.kind 'replacement-readiness'."
)
REPLACEMENT = f"{_HISTORICAL_RETURN} Next, {_REPLACEMENT_ASSESSMENT}"
HISTORICAL = (
    f"{_HISTORICAL_RETURN} For a cross-boundary replacement, {_REPLACEMENT_ASSESSMENT} "
    "For a local replacement, use pinboard_dispatch dispatch.kind 'ordinary'."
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


def replacement_checkout_mismatch(expected: str, observed: str | None) -> FailureMismatch | None:
    return None if expected == observed else FailureMismatch("checkout_branch", expected, observed)


def replacement_checkout_guidance(mismatch: FailureMismatch, route: str) -> str:
    observed = "detached HEAD" if mismatch.observed is None else f"'{mismatch.observed}'"
    return (
        f"Checkout branch expected '{mismatch.expected}', observed {observed}. "
        f"Select the checkout on the bound branch '{mismatch.expected}' or intentionally rebind the attempt "
        "before candidate observation. To rebind, discover action_id.kind 'rebind-attempt' in pinboard_actions "
        f"and apply it through pinboard_transition. {route}"
    )
