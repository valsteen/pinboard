"""Identify the recovery tools and dispatch leaves for the selected return state."""

from dataclasses import dataclass
from pathlib import Path
from typing import Literal, assert_never

from pinboard.adapters.files.root import observe_candidate_checkout_identity
from pinboard.application import candidate_snapshots, ports, query_models, work_brief_models
from pinboard.domain import decision_models
from pinboard.domain.errors import FailureMismatch
from pinboard.domain.identifiers import HistoryId

_HISTORICAL_RETURN = (
    "Call pinboard_return_context with selection.kind 'historical' and verify the original return and snapshot."
)
_REPLACEMENT_ASSESSMENT = (
    "observe the current identity with pinboard_candidate_observe, obtain an independent assessment, "
    "then use pinboard_dispatch dispatch.kind 'replacement-readiness'."
)
REPLACEMENT = f"{_HISTORICAL_RETURN} Next, {_REPLACEMENT_ASSESSMENT}"
_ORDINARY = "Use pinboard_dispatch dispatch.kind 'ordinary'."
REBIND = (
    "Discover action_id.kind 'rebind-attempt' for this attempt in pinboard_actions. Bind the follow-up checkout "
    "through pinboard_transition, supplying early_landing when this attempt's unreviewed work landed on target. "
    "Then rediscover action_id.kind 'dispatch' for the rebound attempt."
)
_CURRENT_CANDIDATE_CONTEXT = "Call pinboard_return_context with selection.kind 'current-candidate'."


@dataclass(frozen=True, slots=True)
class CurrentReturn:
    history_id: HistoryId


@dataclass(frozen=True, slots=True)
class HistoricalReturn:
    history_id: HistoryId


def latest_review_event(
    store: ports.WorkStore, attempt: query_models.NonterminalAttemptContextFacts
) -> query_models.ReviewEventFacts | None:
    status = store.read_item_status(attempt.work_item_id)
    if status is None:
        return None
    return next((value.review_event for value in status.attempts if value.attempt_id == attempt.attempt_id), None)


def classify_review_event(event: query_models.ReviewEventFacts | None) -> CurrentReturn | HistoricalReturn | None:
    if event is None:
        return None
    match event.action_kind:
        case decision_models.ActionKind.RETURN_FOR_CORRECTION:
            return (
                HistoricalReturn(event.receipt.history_id)
                if event.rebound_since
                else CurrentReturn(event.receipt.history_id)
            )
        case (
            decision_models.ActionKind.SUBMIT_REVIEW
            | decision_models.ActionKind.REFRESH_BASE
            | decision_models.ActionKind.ACCEPT_REVIEW_AND_CONTINUE
            | decision_models.ActionKind.ACCEPT_CHECKPOINT
        ):
            return None
        case _ as unreachable:
            assert_never(unreachable)


def dispatch_without_return(
    attempt: query_models.NonterminalAttemptContextFacts, brief: work_brief_models.WorkBrief
) -> str:
    route = attempt.work_item.route_facts
    if (
        isinstance(brief.checkpoint, work_brief_models.CrossBoundaryCheckpoint)
        and (route is None or route.size_class.requires_cross_boundary_brief_review)
        and attempt.brief_review_binding is None
    ):
        return "Use pinboard_brief_review operation 'status', then pinboard_dispatch dispatch.kind 'reviewed'."
    return _ORDINARY


def lineage_mismatches(
    brief: work_brief_models.WorkBrief,
    snapshot: candidate_snapshots.CandidateSnapshot,
    branch: str | None,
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


def current_correction_dispatch(
    checkpoint: work_brief_models.WorkBriefCheckpoint,
) -> tuple[Literal["candidate-correction", "local-correction"], str]:
    match checkpoint:
        case work_brief_models.CrossBoundaryCheckpoint():
            return (
                "candidate-correction",
                "Obtain an independent assessment of the current checkout, "
                "then use pinboard_dispatch dispatch.kind 'candidate-correction'.",
            )
        case work_brief_models.LocalCheckpoint():
            return (
                "local-correction",
                "If the checkout has drifted, restore the exact returned checkout first. "
                "Obtain an independent assessment of the exact returned snapshot, "
                "then use pinboard_dispatch dispatch.kind 'local-correction'.",
            )
        case _ as unreachable:
            assert_never(unreachable)


def current_correction_guidance(brief: work_brief_models.WorkBrief) -> str:
    _, dispatch_hint = current_correction_dispatch(brief.checkpoint)
    return f"{_CURRENT_CANDIDATE_CONTEXT} {dispatch_hint}"


def correction_guidance(brief: work_brief_models.WorkBrief, mismatches: tuple[FailureMismatch, ...]) -> str:
    if any(value.field in {"snapshot_branch", "snapshot_base", "snapshot_preimage"} for value in mismatches):
        return REBIND
    if any(value.field in {"checkout_branch", "checkout_head", "checkout_preimage"} for value in mismatches):
        return (
            f"If this checkout is the follow-up, use the rebind route. {REBIND} "
            "To correct the original submission, select the checkout at the expected returned branch and HEAD, "
            "then call pinboard_return_context with selection.kind 'current-candidate'."
        )
    if mismatches and all(value.field in {"current_candidate", "omitted_untracked_paths"} for value in mismatches):
        return (
            f"{_CURRENT_CANDIDATE_CONTEXT} Obtain a fresh independent assessment, then use pinboard_dispatch "
            "dispatch.kind 'candidate-correction' with the refreshed current_candidate binding."
        )
    return current_correction_guidance(brief)


def historical_guidance(checkout: Path, brief: work_brief_models.WorkBrief) -> tuple[str, FailureMismatch | None]:
    route = (
        REPLACEMENT
        if isinstance(brief.checkpoint, work_brief_models.CrossBoundaryCheckpoint)
        else f"{_HISTORICAL_RETURN} {_ORDINARY}"
    )
    branch, _ = observe_candidate_checkout_identity(checkout)
    if branch != brief.branch:
        mismatch = FailureMismatch("checkout_branch", brief.branch, branch)
        return _replacement_checkout_guidance(mismatch, route), mismatch
    return route, None


def stale_dispatch_guidance(
    checkout: Path,
    attempt: query_models.NonterminalAttemptContextFacts,
    brief: work_brief_models.WorkBrief,
    return_round: CurrentReturn | HistoricalReturn | None,
) -> tuple[str, FailureMismatch | None]:
    match return_round:
        case CurrentReturn():
            return current_correction_guidance(brief), None
        case HistoricalReturn():
            return historical_guidance(checkout, brief)
        case None:
            return dispatch_without_return(attempt, brief), None
        case _ as unreachable:
            assert_never(unreachable)


def _replacement_checkout_guidance(mismatch: FailureMismatch, route: str) -> str:
    observed = "detached HEAD" if mismatch.observed is None else f"'{mismatch.observed}'"
    return (
        f"Checkout branch expected '{mismatch.expected}', observed {observed}. "
        f"Select the checkout on the bound branch '{mismatch.expected}' or intentionally rebind the attempt "
        "before candidate observation. To rebind, discover action_id.kind 'rebind-attempt' in pinboard_actions "
        f"and apply it through pinboard_transition. {route}"
    )
