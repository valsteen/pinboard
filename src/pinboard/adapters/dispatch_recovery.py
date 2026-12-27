"""Classify selected dispatch routes and project recovery from typed checkout observations."""

import hashlib
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Literal, assert_never

import msgspec

from pinboard.adapters.files import root
from pinboard.application import candidate_identity, candidate_snapshots, ports, query_models, work_brief_models
from pinboard.application.candidate_identity import candidate_diffs_match
from pinboard.domain import decision_models, work_models
from pinboard.domain.errors import FailureFact, FailureFactValue, FailureMismatch
from pinboard.domain.identifiers import HistoryId

HISTORICAL_RETURN = (
    "Call pinboard_return_context with selection.kind 'historical' and verify the original return and snapshot."
)
REBIND = (
    "Discover action_id.kind 'rebind-attempt' for this attempt in pinboard_actions. Bind the follow-up checkout "
    "through pinboard_transition, supplying early_landing when this attempt's unreviewed work landed on target. "
    "Then rediscover action_id.kind 'dispatch' for the rebound attempt."
)
_CURRENT_CANDIDATE_CONTEXT = "Call pinboard_return_context with selection.kind 'current-candidate'."


@dataclass(frozen=True, slots=True)
class NoReturn:
    pass


@dataclass(frozen=True, slots=True)
class CurrentReturn:
    history_id: HistoryId


@dataclass(frozen=True, slots=True)
class HistoricalReturn:
    history_id: HistoryId


type ReturnRound = NoReturn | CurrentReturn | HistoricalReturn


def latest_review_event(
    store: ports.WorkStore, attempt: query_models.NonterminalAttemptContextFacts
) -> query_models.ReviewEventFacts | None:
    status = store.read_item_status(attempt.work_item_id)
    if status is None:
        return None
    return next((value.review_event for value in status.attempts if value.attempt_id == attempt.attempt_id), None)


def classify_review_event(event: query_models.ReviewEventFacts | None) -> ReturnRound:
    if event is None:
        return NoReturn()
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
            return NoReturn()
        case _ as unreachable:
            assert_never(unreachable)


class CorrectionDrift(Enum):
    SNAPSHOT_LINEAGE = "snapshot-lineage"
    CHECKOUT_LINEAGE = "checkout-lineage"
    CANDIDATE = "candidate"
    UNPROVEN_COMPARISON = "unproven-comparison"
    STALE_ASSESSMENT = "stale-assessment"


@dataclass(frozen=True, slots=True)
class ExactReturnedCheckout:
    pass


@dataclass(frozen=True, slots=True)
class UnboundWorkingTreePaths:
    """Tracked bytes match; the snapshot cannot establish when these paths appeared."""

    paths: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ReturnedCheckoutDrift:
    kind: CorrectionDrift
    mismatches: tuple[FailureMismatch, ...]


type TrackedReturnedCheckout = ExactReturnedCheckout | UnboundWorkingTreePaths
type ReturnedCheckout = TrackedReturnedCheckout | ReturnedCheckoutDrift


@dataclass(frozen=True, slots=True)
class DispatchAvailable:
    kind: Literal["ordinary", "reviewed", "local-correction", "candidate-correction", "replacement-readiness"]
    guidance: str


@dataclass(frozen=True, slots=True)
class DispatchPrerequisite:
    guidance: str
    observed: tuple[FailureFact, ...]
    mismatches: tuple[FailureMismatch, ...]


type DispatchRoute = DispatchAvailable | DispatchPrerequisite


class BriefReviewReadiness(Enum):
    ORDINARY = "ordinary"
    REVIEW_REQUIRED = "review-required"


@dataclass(frozen=True, slots=True)
class InitialDispatch:
    readiness: BriefReviewReadiness


@dataclass(frozen=True, slots=True)
class CorrectionDispatch:
    checkout: ReturnedCheckout


@dataclass(frozen=True, slots=True)
class ReboundDispatch:
    pass


type SelectedDispatch = InitialDispatch | CorrectionDispatch | ReboundDispatch


def select_dispatch_route(
    checkpoint: work_brief_models.WorkBriefCheckpoint, selected: SelectedDispatch
) -> DispatchRoute:
    """Select the leaf, or the prerequisite that must be met before choosing one."""
    match selected:
        case InitialDispatch(readiness=readiness):
            match readiness:
                case BriefReviewReadiness.ORDINARY:
                    return _ordinary()
                case BriefReviewReadiness.REVIEW_REQUIRED:
                    return DispatchAvailable(
                        "reviewed",
                        "Use pinboard_brief_review operation 'status', then pinboard_dispatch dispatch.kind 'reviewed'.",
                    )
                case _ as unreachable:
                    assert_never(unreachable)
        case CorrectionDispatch(checkout=checkout):
            return _correction_route(checkpoint, checkout)
        case ReboundDispatch():
            match checkpoint:
                case work_brief_models.LocalCheckpoint():
                    return DispatchAvailable("ordinary", f"{HISTORICAL_RETURN} {_ordinary().guidance}")
                case work_brief_models.CrossBoundaryCheckpoint():
                    return DispatchAvailable(
                        "replacement-readiness",
                        f"{HISTORICAL_RETURN} Next, call pinboard_candidate_observe for the current identity, "
                        "independently assess the eligible candidate (use the full clean HEAD when a commit is required), "
                        "then use pinboard_dispatch "
                        "dispatch.kind 'replacement-readiness'.",
                    )
                case _ as unreachable:
                    assert_never(unreachable)
        case _ as unreachable:
            assert_never(unreachable)


def brief_review_readiness(
    attempt: query_models.NonterminalAttemptContextFacts, brief: work_brief_models.WorkBrief
) -> BriefReviewReadiness:
    route = attempt.work_item.route_facts
    if (
        isinstance(brief.checkpoint, work_brief_models.CrossBoundaryCheckpoint)
        and (route is None or route.size_class.requires_cross_boundary_brief_review)
        and attempt.brief_review_binding is None
    ):
        return BriefReviewReadiness.REVIEW_REQUIRED
    return BriefReviewReadiness.ORDINARY


def _ordinary() -> DispatchAvailable:
    return DispatchAvailable("ordinary", "Use pinboard_dispatch dispatch.kind 'ordinary'.")


def _candidate_correction(prerequisite: str) -> DispatchAvailable:
    return DispatchAvailable(
        "candidate-correction",
        f"{prerequisite}{_CURRENT_CANDIDATE_CONTEXT} Obtain a fresh independent assessment of the current "
        "checkout, then use pinboard_dispatch dispatch.kind 'candidate-correction' "
        "with its current_candidate binding.",
    )


def _correction_route(checkpoint: work_brief_models.WorkBriefCheckpoint, checkout: ReturnedCheckout) -> DispatchRoute:
    match checkout:
        case ExactReturnedCheckout():
            return _exact_correction_route(checkpoint)
        case UnboundWorkingTreePaths(paths=paths):
            return _candidate_correction(
                f"Git shows {len(paths)} untracked paths outside the returned snapshot's evidence. "
                "The snapshot cannot establish when those paths appeared. "
            )
        case ReturnedCheckoutDrift(kind=kind, mismatches=mismatches):
            match kind:
                case CorrectionDrift.SNAPSHOT_LINEAGE:
                    return DispatchPrerequisite(REBIND, (), mismatches)
                case CorrectionDrift.CHECKOUT_LINEAGE:
                    return DispatchPrerequisite(
                        "Select the checkout at the expected returned branch and HEAD to correct the original "
                        f"submission. Then rediscover action_id.kind 'dispatch' for the original checkout. "
                        f"For an intentional follow-up, {REBIND}",
                        (),
                        mismatches,
                    )
                case CorrectionDrift.CANDIDATE:
                    return _candidate_correction("The checkout differs from the returned snapshot. ")
                case CorrectionDrift.UNPROVEN_COMPARISON:
                    return _candidate_correction(
                        "The returned snapshot has no immutable comparison commit for exact checkout verification. "
                    )
                case CorrectionDrift.STALE_ASSESSMENT:
                    return _candidate_correction("The current-candidate assessment is stale. ")
                case _ as unreachable:
                    assert_never(unreachable)
        case _ as unreachable:
            assert_never(unreachable)


def _exact_correction_route(checkpoint: work_brief_models.WorkBriefCheckpoint) -> DispatchAvailable:
    match checkpoint:
        case work_brief_models.LocalCheckpoint():
            return DispatchAvailable(
                "local-correction",
                f"{_CURRENT_CANDIDATE_CONTEXT} Obtain an independent assessment of the exact "
                "returned snapshot, then use pinboard_dispatch dispatch.kind 'local-correction'.",
            )
        case work_brief_models.CrossBoundaryCheckpoint():
            return _candidate_correction("")
        case _ as unreachable:
            assert_never(unreachable)


def exact_correction_restoration(checkpoint: work_brief_models.WorkBriefCheckpoint) -> str:
    match checkpoint:
        case work_brief_models.LocalCheckpoint():
            return (
                f"To use the exact-snapshot route, {HISTORICAL_RETURN} Then restore the exact returned checkout "
                "using that evidence, obtain an independent assessment of the snapshot, and use pinboard_dispatch "
                "dispatch.kind 'local-correction'."
            )
        case work_brief_models.CrossBoundaryCheckpoint():
            return (
                f"To use the exact-snapshot route, {HISTORICAL_RETURN} Then restore the exact returned checkout "
                "using that evidence, obtain a full independent source review, and use pinboard_dispatch "
                "dispatch.kind 'correction'."
            )
        case _ as unreachable:
            assert_never(unreachable)


def changed_fields(*fields: tuple[str, FailureFactValue, FailureFactValue]) -> tuple[FailureMismatch, ...]:
    return tuple(
        FailureMismatch(name, expected, observed) for name, expected, observed in fields if expected != observed
    )


def _expected_head(snapshot: candidate_snapshots.CandidateSnapshot) -> str:
    match snapshot:
        case (
            candidate_snapshots.WorkingTreeCandidateSnapshot()
            | candidate_snapshots.DeclaredWorkingTreeCandidateSnapshot()
        ):
            return snapshot.preimage_revision
        case candidate_snapshots.CommitCandidateSnapshot() | candidate_snapshots.DeclaredCommitCandidateSnapshot():
            return snapshot.candidate
        case _ as unreachable:
            assert_never(unreachable)


def returned_lineage_drift(
    brief: work_brief_models.WorkBrief,
    snapshot: candidate_snapshots.CandidateSnapshot,
    branch: str | None,
    head: str,
    *,
    exact_checkout: bool,
) -> ReturnedCheckoutDrift | None:
    snapshot_mismatches = changed_fields(
        ("snapshot_branch", brief.branch, snapshot.branch),
        ("snapshot_base", brief.base_revision, snapshot.accepted_base_revision),
    )
    head_field = (
        "checkout_preimage"
        if exact_checkout and candidate_snapshots.candidate_kind(snapshot) == "working-tree"
        else "checkout_head"
    )
    checkout_mismatches = changed_fields(
        ("checkout_branch", snapshot.branch, branch), (head_field, _expected_head(snapshot), head)
    )
    if snapshot_mismatches:
        return ReturnedCheckoutDrift(CorrectionDrift.SNAPSHOT_LINEAGE, snapshot_mismatches + checkout_mismatches)
    if checkout_mismatches:
        return ReturnedCheckoutDrift(CorrectionDrift.CHECKOUT_LINEAGE, checkout_mismatches)
    return None


def observe_returned_checkout(
    checkout: Path, brief: work_brief_models.WorkBrief, snapshot: candidate_snapshots.CandidateSnapshot
) -> ReturnedCheckout:
    branch, head = root.observe_candidate_checkout_identity(checkout)
    if (lineage := returned_lineage_drift(brief, snapshot, branch, head, exact_checkout=True)) is not None:
        return lineage
    excluded = candidate_snapshots.excluded_untracked_paths(snapshot)
    match snapshot:
        case (
            candidate_snapshots.WorkingTreeCandidateSnapshot()
            | candidate_snapshots.DeclaredWorkingTreeCandidateSnapshot()
        ):
            observed = root.read_working_tree_candidate(checkout)
            if (
                lineage := returned_lineage_drift(
                    brief, snapshot, branch, observed.preimage_revision, exact_checkout=True
                )
            ) is not None:
                return lineage
            if (drift := _diff_drift(snapshot.diff, observed.diff)) is not None:
                return drift
            declared_paths = frozenset(excluded)
            unbound = tuple(path for path in root.read_untracked_paths(checkout) if path not in declared_paths)
            return UnboundWorkingTreePaths(unbound) if unbound else ExactReturnedCheckout()
        case candidate_snapshots.CommitCandidateSnapshot() | candidate_snapshots.DeclaredCommitCandidateSnapshot():
            preimage = candidate_snapshots.live_comparison_preimage(snapshot)
            if preimage is None:
                return ReturnedCheckoutDrift(
                    CorrectionDrift.UNPROVEN_COMPARISON,
                    (FailureMismatch("snapshot_preimage", "full Git commit ID", snapshot.preimage_revision),),
                )
            committed = root.read_current_head_candidate(
                checkout, snapshot.candidate, preimage, excluded_untracked_paths=excluded
            )
            match committed:
                case root.CurrentHeadCandidate():
                    return _diff_drift(snapshot.diff, committed.diff) or ExactReturnedCheckout()
                case root.DifferentHeadCandidate():
                    return ReturnedCheckoutDrift(
                        CorrectionDrift.CHECKOUT_LINEAGE,
                        (FailureMismatch("checkout_head", snapshot.candidate, committed.current_head),),
                    )
                case root.DirtyHeadCandidate():
                    return ReturnedCheckoutDrift(
                        CorrectionDrift.CANDIDATE, (FailureMismatch("checkout_state", "clean", "dirty"),)
                    )
                case _ as unreachable:
                    assert_never(unreachable)
        case _ as unreachable:
            assert_never(unreachable)


def _diff_drift(expected: bytes, observed: bytes) -> ReturnedCheckoutDrift | None:
    if candidate_diffs_match(expected, observed):
        return None
    return ReturnedCheckoutDrift(
        CorrectionDrift.CANDIDATE,
        (FailureMismatch("checkout_diff", hashlib.sha256(expected).hexdigest(), hashlib.sha256(observed).hexdigest()),),
    )


def assessed_candidate_drift(
    brief: work_brief_models.WorkBrief,
    snapshot: candidate_snapshots.CandidateSnapshot,
    branch: str | None,
    head: str,
    current: work_brief_models.CorrectionCandidateBinding,
    assessed: work_brief_models.CorrectionCandidateBinding,
) -> ReturnedCheckoutDrift | None:
    lineage = returned_lineage_drift(brief, snapshot, branch, head, exact_checkout=False)
    assessed_mismatches = changed_fields(
        ("current_candidate", assessed.candidate, current.candidate),
        (
            "omitted_untracked_paths",
            msgspec.json.encode(assessed.omitted_untracked_paths).decode(),
            msgspec.json.encode(current.omitted_untracked_paths).decode(),
        ),
    )
    if lineage is not None:
        return ReturnedCheckoutDrift(lineage.kind, lineage.mismatches + assessed_mismatches)
    if assessed_mismatches:
        return ReturnedCheckoutDrift(CorrectionDrift.STALE_ASSESSMENT, assessed_mismatches)
    return None


def checkout_selection_problem(
    brief: work_brief_models.WorkBrief, observed: work_models.CheckoutSelection
) -> DispatchPrerequisite | None:
    expected = brief.checkout_selection
    if observed == expected:
        return None
    match expected:
        case work_models.CheckoutSelection.MAIN:
            checkout = "main checkout"
        case work_models.CheckoutSelection.ISOLATED:
            checkout = "isolated worktree"
        case _ as unreachable:
            assert_never(unreachable)
    return DispatchPrerequisite(
        f"Select the {checkout} bound to branch '{brief.branch}' as project_root. "
        "Then rediscover action_id.kind 'dispatch' with that checkout and the same work_root.",
        (),
        (FailureMismatch("checkout_selection", expected.value, observed.value),),
    )


def rebound_branch_problem(expected: str, branch: str | None) -> DispatchPrerequisite | None:
    if branch == expected:
        return None
    observed = "detached HEAD" if branch is None else f"'{branch}'"
    return DispatchPrerequisite(
        f"Checkout branch expected '{expected}', observed {observed}. Select the checkout on the bound branch "
        f"'{expected}' before candidate observation. To use a different follow-up checkout, {REBIND}",
        (),
        (FailureMismatch("checkout_branch", expected, branch),),
    )


@dataclass(frozen=True, slots=True)
class ReplacementCandidate:
    head: str


def observe_replacement_candidate(
    checkout: Path,
    brief: work_brief_models.WorkBrief,
    comparison: str | None,
    snapshot: candidate_snapshots.CandidateSnapshot,
    head: str,
    assessed: str | None,
) -> ReplacementCandidate | DispatchPrerequisite:
    """Use one admission check for discovery and a caller's replacement assessment."""
    if assessed is not None and assessed.startswith(candidate_identity.WORKING_TREE_CANDIDATE_PREFIX):
        current = root.read_working_tree_candidate(checkout)
        if current.identity != assessed:
            return _replacement_stale(brief, assessed, current.identity)
        return _replacement_working_tree_problem(brief, comparison, current) or ReplacementCandidate(
            current.preimage_revision
        )

    excluded = candidate_snapshots.excluded_untracked_paths(snapshot)
    committed = root.read_current_head_candidate(
        checkout, assessed or head, comparison or brief.base_revision, excluded_untracked_paths=excluded
    )
    match committed:
        case root.CurrentHeadCandidate(identity=identity):
            return ReplacementCandidate(identity)
        case root.DifferentHeadCandidate(candidate_revision=expected, current_head=observed):
            return _replacement_stale(brief, expected, observed)
        case root.DirtyHeadCandidate():
            current = root.read_working_tree_candidate(checkout)
            problem = _replacement_working_tree_problem(brief, comparison, current)
            if assessed is None:
                return problem or ReplacementCandidate(current.preimage_revision)
            mismatches = (FailureMismatch("checkout_state", "clean", "dirty"),)
            if problem is not None:
                return DispatchPrerequisite(problem.guidance, problem.observed, mismatches + problem.mismatches)
            return DispatchPrerequisite(
                "The assessed commit has a dirty checkout. Restore its clean state or call pinboard_candidate_observe "
                "and obtain a fresh independent assessment of the eligible working-tree candidate before a new "
                "replacement-readiness request.",
                (),
                mismatches,
            )
        case _ as unreachable:
            assert_never(unreachable)


def _replacement_working_tree_problem(
    brief: work_brief_models.WorkBrief, comparison: str | None, current: root.WorkingTreeCandidate
) -> DispatchPrerequisite | None:
    match candidate_identity.working_tree_submission(
        brief.checkout_selection, brief.base_revision, comparison, current.preimage_revision, current.diff
    ):
        case candidate_identity.WorkingTreeSubmittable():
            return None
        case candidate_identity.WorkingTreeCommitRequired(head_revision=head, step=step, mismatches=mismatches):
            match step:
                case candidate_identity.CommitStep.COMMIT_TRACKED_CHANGES:
                    prepare = f"Commit the tracked changes on the attempt branch at HEAD {head}."
                case candidate_identity.CommitStep.SUBMIT_HEAD_COMMIT:
                    prepare = f"Prepare the full HEAD commit {head} on the attempt branch."
                case _ as unreachable:
                    assert_never(unreachable)
            return DispatchPrerequisite(
                f"{prepare} Set aside or commit Git-visible untracked paths outside the returned snapshot's "
                "declared omissions. Independently assess the resulting clean HEAD commit, "
                "then rediscover action_id.kind 'dispatch' for replacement readiness.",
                (FailureFact("current_head_revision", head),),
                mismatches,
            )
        case _ as unreachable:
            assert_never(unreachable)


def _replacement_stale(brief: work_brief_models.WorkBrief, expected: str, observed: str) -> DispatchPrerequisite:
    match brief.checkout_selection:
        case work_models.CheckoutSelection.ISOLATED:
            step = "Prepare the full clean HEAD commit on the bound branch and obtain a fresh independent assessment."
        case work_models.CheckoutSelection.MAIN:
            step = (
                "Call pinboard_candidate_observe for this attempt and independently assess the eligible candidate "
                "on the bound branch."
            )
        case _ as unreachable:
            assert_never(unreachable)
    return DispatchPrerequisite(
        f"Replacement review does not identify the exact current candidate. {step} "
        "Then rediscover action_id.kind 'dispatch' for replacement readiness.",
        (),
        (FailureMismatch("current_candidate", expected, observed),),
    )
