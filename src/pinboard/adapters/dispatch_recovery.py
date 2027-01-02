"""Classify selected dispatch routes and project recovery from typed checkout observations."""

import hashlib
from dataclasses import dataclass, replace
from enum import Enum
from functools import partial
from pathlib import Path
from typing import Literal, assert_never

import msgspec

from pinboard.adapters.dispatch_failures import (
    CorrectionReadDetails,
    CorrectionReadFailure,
    DispatchErrorCode,
    DispatchFailure,
    DispatchResult,
)
from pinboard.adapters.files import root
from pinboard.adapters.files.brief_sources import select_base_brief_source
from pinboard.application import (
    action_models,
    artifact_identity,
    brief_review_lineage,
    candidate_identity,
    candidate_snapshots,
    ports,
    queries,
    query_models,
    stored_state,
    work_brief_models,
    work_briefs,
)
from pinboard.application.candidate_identity import candidate_diffs_match
from pinboard.application.dispatch import find_dispatch_review_reference
from pinboard.domain import decision_models, work_models
from pinboard.domain.errors import (
    EffectDisposition,
    FailureDetails,
    FailureFact,
    FailureFactValue,
    FailureMismatch,
    RetryDisposition,
)
from pinboard.domain.identifiers import HistoryId

HISTORICAL_RETURN = (
    "Call pinboard_return_context with selection.kind 'historical' and verify the original return and snapshot."
)
REBIND = (
    "Discover action_id.kind 'rebind-attempt' in pinboard_actions for this attempt. Bind the follow-up checkout "
    "through pinboard_transition, supplying early_landing when this attempt's unreviewed work landed on target. "
    "Then rediscover action_id.kind 'dispatch' for the rebound attempt."
)
_CURRENT_CANDIDATE_CONTEXT = "Call pinboard_return_context with selection.kind 'current-candidate'."
_REPLACE_RETURN_BRIEF = "Publish a new brief revision and rebind before dispatch."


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
    store: ports.EvidenceSelectionFacts, attempt: query_models.NonterminalAttemptContextFacts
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


def initial_dispatch_return_conflict(
    round_: ReturnRound,
    checkpoint: work_brief_models.WorkBriefCheckpoint,
    kind: Literal["ordinary", "reviewed"],
) -> CurrentReturn | HistoricalReturn | None:
    """Require the assessed return route before dispatching ordinary or reviewed work."""
    match round_:
        case NoReturn():
            return None
        case HistoricalReturn() if kind == "ordinary" and cross_boundary_checkpoint(checkpoint) is None:
            return None
        case (CurrentReturn() | HistoricalReturn()) as returned:
            return returned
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
class UnbindableCorrectionPaths:
    paths: tuple[str, ...]
    error: str
    offending_path: str | None


@dataclass(frozen=True, slots=True)
class UnboundWorkingTreePaths:
    """Tracked bytes match; the snapshot cannot establish when these paths appeared."""

    paths: tuple[str, ...]
    omission_problem: UnbindableCorrectionPaths | None


@dataclass(frozen=True, slots=True)
class ReturnedCheckoutDrift:
    kind: CorrectionDrift
    mismatches: tuple[FailureMismatch, ...]
    omission_problem: UnbindableCorrectionPaths | None


type TrackedReturnedCheckout = ExactReturnedCheckout | UnboundWorkingTreePaths
type ReturnedCheckout = TrackedReturnedCheckout | ReturnedCheckoutDrift


@dataclass(frozen=True, slots=True)
class DispatchAvailable:
    kind: Literal[
        "ordinary",
        "reviewed",
        "reviewed-file",
        "correction",
        "local-correction",
        "candidate-correction",
        "replacement-readiness",
    ]
    guidance: str


@dataclass(frozen=True, slots=True)
class DispatchPrerequisite:
    guidance: str
    observed: tuple[FailureFact, ...]
    mismatches: tuple[FailureMismatch, ...]


type DispatchRoute = DispatchAvailable | DispatchPrerequisite


@dataclass(frozen=True, slots=True)
class IncumbentReturnCoverage:
    reference: stored_state.EvidenceArtifactReference
    binding: work_models.BriefReviewBinding


@dataclass(frozen=True, slots=True)
class _PendingReturnCoverage:
    reference: stored_state.EvidenceArtifactReference
    content: bytes


@dataclass(frozen=True, slots=True)
class _UnboundReturnCoverage:
    key: str
    pending: _PendingReturnCoverage | None


@dataclass(frozen=True, slots=True)
class PublishReturnCoverage:
    key: str
    content: bytes


@dataclass(frozen=True, slots=True)
class CandidateAssessmentOnly:
    """The correction's effective subject differs from the accepted brief."""


type ReturnCoveragePlan = IncumbentReturnCoverage | PublishReturnCoverage | CandidateAssessmentOnly


def _incompatible_return_coverage(
    reason: str,
    reference: stored_state.ArtifactReference | stored_state.EvidenceArtifactReference | None,
    *,
    code: Literal[DispatchErrorCode.STALE_ACTION, DispatchErrorCode.DISPATCH_BRIEF_REVIEW_COLLISION],
) -> DispatchFailure:
    return DispatchFailure(
        code,
        f"{reason} {_REPLACE_RETURN_BRIEF}",
        FailureDetails(
            observed=() if reference is None else (FailureFact("brief_review_selector", reference.selector),),
            mismatches=(),
            retry=RetryDisposition.REFRESH_ACTION
            if code == DispatchErrorCode.STALE_ACTION
            else RetryDisposition.CORRECT_INPUT,
            effect=EffectDisposition.UNCHANGED,
            changed_surfaces=(),
            alternatives=(),
        ),
    )


def _return_coverage(
    store: ports.EvidenceSelectionSnapshot,
    attempt: query_models.NonterminalAttemptContextFacts,
    brief: work_brief_models.WorkBrief,
) -> DispatchResult[IncumbentReturnCoverage | _UnboundReturnCoverage]:
    if (binding := attempt.brief_review_binding) is not None:
        reference = store.read_artifact_reference_by_id(attempt.brief_artifact_ref_id)
        assert reference is not None
        verified = brief_review_lineage.read_bound_review(store, reference, brief, binding)
        if not isinstance(verified, brief_review_lineage.VerifiedBoundReview):
            return _incompatible_return_coverage(
                f"The bound ready review cannot verify the accepted brief. {verified.message}",
                store.read_artifact_reference_by_id(binding.review_artifact_ref_id),
                code=DispatchErrorCode.STALE_ACTION,
            )
        assert verified.reference.kind == work_models.ArtifactKind.EVIDENCE
        return IncumbentReturnCoverage(
            stored_state.evidence_reference(verified.reference, verified.reference.kind), binding
        )
    key = work_briefs.ready_review_key_sha256(brief)
    reference = find_dispatch_review_reference(store, attempt.attempt_id, key)
    if reference is None:
        return _UnboundReturnCoverage(key, None)
    content = store.read(reference)
    review = work_briefs.decode_canonical_work_brief_review(content)
    owner = artifact_identity.source_artifact_owner(attempt.work_item_id, attempt.attempt_id)
    if (
        not isinstance(review, work_brief_models.WorkBriefReview)
        or owner.relationship not in reference.owners
        or work_briefs.validate_work_brief_review(review, brief) is not None
    ):
        return _incompatible_return_coverage(
            "The unbound ready-review address has incompatible evidence.",
            reference,
            code=DispatchErrorCode.DISPATCH_BRIEF_REVIEW_COLLISION,
        )
    return _UnboundReturnCoverage(key, _PendingReturnCoverage(reference, content))


def return_coverage_route(
    store: ports.EvidenceSelectionSnapshot,
    attempt: query_models.NonterminalAttemptContextFacts,
    brief: work_brief_models.WorkBrief,
    route: DispatchRoute,
) -> DispatchRoute:
    match route:
        case DispatchPrerequisite():
            return route
        case DispatchAvailable():
            if cross_boundary_checkpoint(brief.checkpoint) is None:
                return route
        case _ as unreachable:
            assert_never(unreachable)
    match _return_coverage(store, attempt, brief):
        case DispatchFailure(message=message, details=FailureDetails(observed=observed, mismatches=mismatches)):
            return DispatchPrerequisite(message, observed, mismatches)
        case DispatchFailure(message=message):
            return DispatchPrerequisite(message, (), ())
        case _UnboundReturnCoverage(pending=pending):
            if pending is None:
                return route
            return replace(
                route,
                guidance=(
                    f"Ready review evidence at '{pending.reference.selector}' is published and unbound. "
                    f"Supply the exact ready review to finish binding. If it differs, {_REPLACE_RETURN_BRIEF.lower()} "
                    f"{route.guidance}"
                ),
            )
        case IncumbentReturnCoverage():
            return route
        case _ as unreachable:
            assert_never(unreachable)


def _plan_return_publication(
    store: ports.EvidenceSelectionSnapshot,
    attempt: query_models.NonterminalAttemptContextFacts,
    brief: work_brief_models.WorkBrief,
    review: work_brief_models.WorkBriefReview,
) -> DispatchResult[IncumbentReturnCoverage | PublishReturnCoverage]:
    selected = _return_coverage(store, attempt, brief)
    match selected:
        case DispatchFailure() | IncumbentReturnCoverage():
            return selected
        case _UnboundReturnCoverage(key=key, pending=pending):
            content = work_briefs.canonical_work_brief_review_bytes(review)
            if pending is not None and pending.content != content:
                return _incompatible_return_coverage(
                    "Different ready review evidence is already published without a binding.",
                    pending.reference,
                    code=DispatchErrorCode.DISPATCH_BRIEF_REVIEW_COLLISION,
                )
            return PublishReturnCoverage(key, content)
        case _ as unreachable:
            assert_never(unreachable)


def plan_return_coverage(
    store: ports.EvidenceSelectionSnapshot,
    attempt: query_models.NonterminalAttemptContextFacts,
    brief: work_brief_models.WorkBrief,
    review: work_brief_models.WorkBriefReview,
) -> DispatchResult[ReturnCoveragePlan]:
    """Separate coverage of the accepted brief from the independent candidate assessment."""
    coverage = _plan_return_publication(store, attempt, brief, review)
    match coverage:
        case PublishReturnCoverage(key=key) if review.accepted_brief_sha256 != key:
            return CandidateAssessmentOnly()
        case DispatchFailure() | IncumbentReturnCoverage() | PublishReturnCoverage():
            return coverage
        case _ as unreachable:
            assert_never(unreachable)


def recheck_return_coverage(
    expected: ReturnCoveragePlan, observed: DispatchResult[ReturnCoveragePlan]
) -> DispatchFailure | None:
    if isinstance(observed, DispatchFailure):
        return observed
    if expected != observed:
        return DispatchFailure(
            DispatchErrorCode.STALE_ACTION,
            "Brief coverage changed during return assessment publication. Inspect the current dispatch and retry.",
            None,
        )
    return None


def plan_replacement_coverage(
    store: ports.EvidenceSelectionSnapshot,
    attempt: query_models.NonterminalAttemptContextFacts,
    brief: work_brief_models.WorkBrief,
    checkpoint: work_brief_models.CrossBoundaryCheckpoint,
    review: work_brief_models.WorkBriefReview,
    checkout: Path,
    base_revision: str,
) -> DispatchResult[IncumbentReturnCoverage | PublishReturnCoverage]:
    if (failure := _validate_replacement_sources(checkout, base_revision, checkpoint.reviewed_authorities)) is not None:
        return failure
    coverage = _plan_return_publication(store, attempt, brief, review)
    match coverage:
        case DispatchFailure() | IncumbentReturnCoverage():
            return coverage
        case PublishReturnCoverage(key=key):
            assert review.accepted_brief_sha256 == key  # Replacement already verified the brief pin.
            return coverage
        case _ as unreachable:
            assert_never(unreachable)


def _validate_replacement_sources(
    checkout: Path, base_revision: str, authorities: tuple[work_brief_models.ReviewedAuthority, ...]
) -> DispatchFailure | None:
    """Apply the base-pin rule to each authority so one refusal names every failing pin."""
    select_source = partial(select_base_brief_source, checkout, base_revision)
    base_failures: list[FailureFact] = []
    mismatches: list[FailureMismatch] = []
    for authority in authorities:
        match work_briefs.validate_reviewed_authority_digests(select_source, (authority,)):
            case None:
                pass
            case work_brief_models.ReviewedAuthoritySelectionFailure(authority_id=authority_id, reason=reason):
                base_failures.append(FailureFact(f"reviewed_authorities.{authority_id}.base", reason))
            case work_brief_models.ReviewedAuthorityDigestMismatch(
                authority_id=authority_id, expected_sha256=reviewed, observed_sha256=observed
            ):
                mismatches.append(
                    FailureMismatch(f"reviewed_authorities.{authority_id}.reviewed_sha256", reviewed, observed)
                )
            case _ as unreachable:
                assert_never(unreachable)
    if not base_failures and not mismatches:
        return None
    return DispatchFailure(
        DispatchErrorCode.DISPATCH_BRIEF_REVIEW_STALE,
        f"Cannot confirm replacement source pins at accepted base '{base_revision}'. "
        f"Correct the accepted brief's source bindings at that base. {REBIND}",
        fresh_review_details(tuple(base_failures), tuple(mismatches)),
    )


def validate_dispatch_checkout(
    store: ports.EvidenceSelectionFacts, checkout: Path, brief: work_brief_models.WorkBrief
) -> DispatchFailure | None:
    observed = root.classify_checkout(checkout)
    if (problem := checkout_selection_problem(brief, observed)) is not None:
        return DispatchFailure(
            DispatchErrorCode.DISPATCH_BRIEF_INVALID,
            problem.guidance,
            fresh_review_details(problem.observed, problem.mismatches),
        )
    if (failure := work_briefs.validate_executable_work_brief(store, brief, observed)) is not None:
        return DispatchFailure(DispatchErrorCode.DISPATCH_BRIEF_INVALID, failure.message, None)
    return None


def validate_replacement_brief(
    store: ports.EvidenceSelectionFacts,
    checkout: Path,
    attempt: query_models.NonterminalAttemptContextFacts,
    brief: work_brief_models.WorkBrief,
) -> DispatchFailure | None:
    if (failure := queries.validate_attempt_brief_identity(attempt, brief)) is not None:
        return DispatchFailure(DispatchErrorCode.DISPATCH_BRIEF_INVALID, failure.message, failure.details)
    return validate_dispatch_checkout(store, checkout, brief)


def fresh_review_details(observed: tuple[FailureFact, ...], mismatches: tuple[FailureMismatch, ...]) -> FailureDetails:
    return FailureDetails(observed, mismatches, RetryDisposition.CORRECT_INPUT, EffectDisposition.UNCHANGED, (), ())


def route_failure_details(
    route: DispatchRoute, observed: tuple[FailureFact, ...], mismatches: tuple[FailureMismatch, ...]
) -> FailureDetails:
    match route:
        case DispatchPrerequisite():
            return fresh_review_details((*observed, *route.observed), (*mismatches, *route.mismatches))
        case DispatchAvailable():
            return fresh_review_details(observed, mismatches)
        case _ as unreachable:
            assert_never(unreachable)


class BriefReviewReadiness(Enum):
    NOT_REQUIRED = "not-required"
    BOUND = "bound"
    MISSING = "missing"


def brief_review_required(readiness: BriefReviewReadiness) -> bool:
    match readiness:
        case BriefReviewReadiness.NOT_REQUIRED:
            return False
        case BriefReviewReadiness.BOUND | BriefReviewReadiness.MISSING:
            return True
        case _ as unreachable:
            assert_never(unreachable)


def cross_boundary_checkpoint(
    checkpoint: work_brief_models.WorkBriefCheckpoint,
) -> work_brief_models.CrossBoundaryCheckpoint | None:
    """Classify the boundary and preserve the checkpoint with review contracts."""
    match checkpoint:
        case work_brief_models.LocalCheckpoint():
            return None
        case work_brief_models.CrossBoundaryCheckpoint():
            return checkpoint
        case _ as unreachable:
            assert_never(unreachable)


@dataclass(frozen=True, slots=True)
class CorrectionDispatch:
    checkout: ReturnedCheckout


@dataclass(frozen=True, slots=True)
class ReboundDispatch:
    pass


type SelectedDispatch = CorrectionDispatch | ReboundDispatch


def correction_route(brief: work_brief_models.WorkBrief, observation: ReturnedCheckout) -> DispatchRoute:
    return select_dispatch_route(cross_boundary_checkpoint(brief.checkpoint), CorrectionDispatch(observation))


def select_dispatch_route(
    cross_boundary: work_brief_models.CrossBoundaryCheckpoint | None, selected: SelectedDispatch
) -> DispatchRoute:
    """Select the leaf, or the prerequisite that must be met before choosing one."""
    match selected:
        case CorrectionDispatch(checkout=checkout):
            return _correction_route(cross_boundary, checkout, exact_refusal=False)
        case ReboundDispatch():
            if cross_boundary is None:
                return DispatchAvailable("ordinary", f"{HISTORICAL_RETURN} {_ordinary().guidance}")
            return DispatchAvailable(
                "replacement-readiness",
                f"{HISTORICAL_RETURN} Next, call pinboard_candidate_observe for the current identity, "
                "independently assess the eligible candidate (use the full clean HEAD when a commit is required), "
                "then use pinboard_dispatch "
                "dispatch.kind 'replacement-readiness'.",
            )
        case _ as unreachable:
            assert_never(unreachable)


def brief_review_readiness(
    attempt: query_models.NonterminalAttemptContextFacts,
    cross_boundary: work_brief_models.CrossBoundaryCheckpoint | None,
) -> BriefReviewReadiness:
    route = attempt.work_item.route_facts
    if cross_boundary is None or (route is not None and not route.size_class.requires_cross_boundary_brief_review):
        return BriefReviewReadiness.NOT_REQUIRED
    return BriefReviewReadiness.MISSING if attempt.brief_review_binding is None else BriefReviewReadiness.BOUND


DELTA_REVIEW_FILE_FORMAT = (
    "The 'reviewed-file' input takes a complete pinboard-work-brief-review/v4 JSON file "
    "(schema in review_scope.payload_schema), its brief_review_path and raw brief_review_sha256."
)


def initial_review_route(scope: brief_review_lineage.ReviewScope) -> DispatchAvailable:
    match scope:
        case brief_review_lineage.DeltaReviewScope():
            return DispatchAvailable(
                "reviewed-file",
                "Read pinboard_brief_review operation 'status' for the changed and carried scope and pinned predecessor. "
                f"Use pinboard_dispatch dispatch.kind 'reviewed-file'. {DELTA_REVIEW_FILE_FORMAT}",
            )
        case brief_review_lineage.FullReviewScope():
            return DispatchAvailable(
                "reviewed",
                "Use pinboard_brief_review operation 'status', then pinboard_dispatch dispatch.kind 'reviewed'.",
            )
        case _ as unreachable:
            assert_never(unreachable)


def initial_review_scope(
    store: ports.EvidenceSelectionSnapshot,
    attempt: query_models.NonterminalAttemptContextFacts,
    brief: work_brief_models.WorkBrief,
) -> brief_review_lineage.ReviewScope:
    reference = store.read_artifact_reference_by_id(attempt.brief_artifact_ref_id)
    if reference is None:
        return brief_review_lineage.FullReviewScope()
    return brief_review_lineage.current_review_scope(store, attempt, reference, brief)


def validate_supplied_review(
    snapshot: ports.EvidenceSelectionSnapshot,
    reference: stored_state.ArtifactReference,
    brief: work_brief_models.WorkBrief,
    review: work_brief_models.ReadyWorkBriefReview,
    scope: brief_review_lineage.ReviewScope,
) -> work_brief_models.WorkBriefFailure | work_brief_models.ReviewEvidenceFailure | None:
    failure = brief_review_lineage.validate_supplied_review(snapshot, reference, brief, review, scope)
    if isinstance(failure, brief_review_lineage.ReviewScopeMismatch):
        return work_brief_models.WorkBriefFailure(
            work_brief_models.WorkBriefErrorCode.REVIEW_INVALID, initial_review_route(failure.expected).guidance
        )
    return failure


def observe_initial_dispatch(
    store: ports.EvidenceSelectionSnapshot,
    attempt: query_models.NonterminalAttemptContextFacts,
    brief: work_brief_models.WorkBrief,
) -> DispatchRoute:
    checkpoint = cross_boundary_checkpoint(brief.checkpoint)
    readiness = brief_review_readiness(attempt, checkpoint)
    match readiness:
        case BriefReviewReadiness.NOT_REQUIRED:
            return _ordinary()
        case BriefReviewReadiness.MISSING:
            return initial_review_route(initial_review_scope(store, attempt, brief))
        case BriefReviewReadiness.BOUND:
            reference = store.read_artifact_reference_by_id(attempt.brief_artifact_ref_id)
            binding = attempt.brief_review_binding
            assert reference is not None and binding is not None
            bound = brief_review_lineage.read_bound_review(store, reference, brief, binding)
            if not isinstance(bound, brief_review_lineage.VerifiedBoundReview):
                return DispatchPrerequisite(bound.message, (), ())
            return _ordinary()
        case _ as unreachable:
            assert_never(unreachable)


def _ordinary() -> DispatchAvailable:
    return DispatchAvailable("ordinary", "Use pinboard_dispatch dispatch.kind 'ordinary'.")


def _candidate_correction(prerequisite: str) -> DispatchAvailable:
    return DispatchAvailable(
        "candidate-correction",
        f"{prerequisite}{_CURRENT_CANDIDATE_CONTEXT} Obtain a fresh independent assessment of the current "
        "checkout, then use pinboard_dispatch dispatch.kind 'candidate-correction' "
        "with its current_candidate binding.",
    )


def exact_correction_failure(
    checkpoint: work_brief_models.WorkBriefCheckpoint, drift: ReturnedCheckoutDrift
) -> CorrectionReadFailure:
    route = _correction_route(cross_boundary_checkpoint(checkpoint), drift, exact_refusal=True)
    match route:
        case DispatchPrerequisite(observed=observed):
            pass
        case DispatchAvailable():
            observed = ()
        case _ as unreachable:
            assert_never(unreachable)
    return CorrectionReadFailure(
        DispatchErrorCode.DISPATCH_BRIEF_REVIEW_STALE,
        "Correction review does not identify the exact returned candidate, reason and starting checkout. "
        + route.guidance,
        CorrectionReadDetails(observed, drift.mismatches, RetryDisposition.CORRECT_INPUT),
    )


def _exact_correction_route(
    cross_boundary: work_brief_models.CrossBoundaryCheckpoint | None,
) -> DispatchAvailable:
    if cross_boundary is not None:
        return _candidate_correction("")
    return DispatchAvailable(
        "local-correction",
        f"{_CURRENT_CANDIDATE_CONTEXT} Obtain an independent assessment of the exact "
        "returned snapshot, then use pinboard_dispatch dispatch.kind 'local-correction'.",
    )


def _correction_route(
    cross_boundary: work_brief_models.CrossBoundaryCheckpoint | None, checkout: ReturnedCheckout, *, exact_refusal: bool
) -> DispatchRoute:
    match checkout:
        case ExactReturnedCheckout():
            return _exact_correction_route(cross_boundary)
        case UnboundWorkingTreePaths(paths=paths, omission_problem=omission_problem):
            unknown_provenance = (
                f"Git shows {len(paths)} untracked path(s) outside the returned snapshot's evidence. "
                "The snapshot cannot establish when those paths appeared. "
            )
            if omission_problem is None:
                return _candidate_correction(unknown_provenance)
            exact = _tracked_snapshot_route(cross_boundary, restore=False)
            return replace(
                exact,
                guidance=(
                    f"{unknown_provenance}{exact.guidance} For a fresh current-candidate assessment, "
                    f"{omission_binding_prerequisite(omission_problem).guidance}"
                ),
            )
        case ReturnedCheckoutDrift(kind=kind, mismatches=mismatches, omission_problem=omission_problem):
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
                    route = _assessment_route(
                        omission_problem, "The checkout differs from the returned snapshot. ", mismatches
                    )
                    if exact_refusal:
                        restoration = _tracked_snapshot_route(cross_boundary, restore=True)
                        return replace(route, guidance=f"{route.guidance} {restoration.guidance}")
                    return route
                case CorrectionDrift.UNPROVEN_COMPARISON:
                    return _assessment_route(
                        omission_problem,
                        "The returned snapshot has no immutable comparison commit for exact checkout verification. ",
                        mismatches,
                    )
                case CorrectionDrift.STALE_ASSESSMENT:
                    return _assessment_route(
                        omission_problem, "The current-candidate assessment is stale. ", mismatches
                    )
                case _ as unreachable:
                    assert_never(unreachable)
        case _ as unreachable:
            assert_never(unreachable)


def _tracked_snapshot_route(
    cross_boundary: work_brief_models.CrossBoundaryCheckpoint | None, *, restore: bool
) -> DispatchAvailable:
    starting_evidence = (
        f"To use the exact-snapshot route, {HISTORICAL_RETURN} Then restore the exact returned checkout using that evidence. "
        if restore
        else f"{HISTORICAL_RETURN} The exact tracked snapshot can still be assessed through pinboard_correction_context. "
    )
    if cross_boundary is None:
        return DispatchAvailable(
            "local-correction",
            f"{starting_evidence}Obtain an independent assessment of the snapshot, "
            "then use pinboard_dispatch dispatch.kind 'local-correction'.",
        )
    return DispatchAvailable(
        "correction",
        f"{starting_evidence}Obtain a full independent source review, "
        "then use pinboard_dispatch dispatch.kind 'correction'.",
    )


def _assessment_route(
    omission_problem: UnbindableCorrectionPaths | None, reason: str, mismatches: tuple[FailureMismatch, ...]
) -> DispatchRoute:
    if omission_problem is None:
        return _candidate_correction(reason)
    prerequisite = omission_binding_prerequisite(omission_problem)
    return DispatchPrerequisite(reason + prerequisite.guidance, prerequisite.observed, mismatches)


def _omission_problem(paths: tuple[str, ...]) -> UnbindableCorrectionPaths | None:
    for path in paths:
        try:
            msgspec.convert(path, type=action_models.CanonicalRepoRelativeFile, strict=True)
        except msgspec.ValidationError as error:
            return UnbindableCorrectionPaths(paths, str(error), path)
    try:
        action_models.require_canonical_excluded_paths(paths)
    except ValueError as error:
        return UnbindableCorrectionPaths(paths, str(error), None)
    return None


def correction_candidate_binding(
    candidate: root.WorkingTreeCandidate, paths: tuple[str, ...]
) -> work_brief_models.CorrectionCandidateBinding | UnbindableCorrectionPaths:
    return _omission_problem(paths) or work_brief_models.CorrectionCandidateBinding(candidate.identity, paths)


def omission_binding_prerequisite(problem: UnbindableCorrectionPaths) -> DispatchPrerequisite:
    paths = msgspec.json.encode(problem.paths).decode()
    incompatible = (
        "Omitted checkout path names"
        if problem.offending_path is None
        else f"Untracked path {msgspec.json.encode(problem.offending_path).decode()}"
    )
    return DispatchPrerequisite(
        f"{incompatible} cannot form a canonical correction binding ({problem.error}). "
        "Move the offending untracked files outside the checkout or rename the offending path components "
        "to unused names using letters, digits and hyphens. Preserve the file contents. "
        f"{_CURRENT_CANDIDATE_CONTEXT} Then rediscover action_id.kind 'dispatch' for the updated checkout.",
        (FailureFact("omitted_untracked_paths", paths),),
        (),
    )


def correction_binding_sources(checkout: ReturnedCheckout) -> tuple[tuple[FailureFact, ...], str]:
    exact_context = FailureFact("binding_source_tool", "pinboard_correction_context")
    exact_hint = " The exact snapshot bindings are also available from pinboard_correction_context."
    match checkout:
        case ReturnedCheckoutDrift():
            return (
                FailureFact("binding_source_tool", "pinboard_return_context"),
                FailureFact("binding_source_selection", "current-candidate"),
            ), ""
        case ExactReturnedCheckout() | UnboundWorkingTreePaths(omission_problem=None):
            return (
                exact_context,
                FailureFact("alternate_binding_source_tool", "pinboard_return_context"),
                FailureFact("alternate_binding_source_selection", "current-candidate"),
            ), exact_hint
        case UnboundWorkingTreePaths():
            return (exact_context,), exact_hint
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
        return ReturnedCheckoutDrift(CorrectionDrift.SNAPSHOT_LINEAGE, snapshot_mismatches + checkout_mismatches, None)
    if checkout_mismatches:
        return ReturnedCheckoutDrift(CorrectionDrift.CHECKOUT_LINEAGE, checkout_mismatches, None)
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
            observed = root.read_working_tree_candidate_at_head(checkout, head)
            if (
                lineage := returned_lineage_drift(
                    brief, snapshot, branch, observed.preimage_revision, exact_checkout=True
                )
            ) is not None:
                return lineage
            paths = root.read_untracked_paths(checkout)
            if (drift := _diff_drift(snapshot.diff, observed.diff)) is not None:
                return replace(drift, omission_problem=_omission_problem(paths))
            declared_paths = frozenset(excluded)
            unbound = tuple(path for path in paths if path not in declared_paths)
            return UnboundWorkingTreePaths(unbound, _omission_problem(paths)) if unbound else ExactReturnedCheckout()
        case candidate_snapshots.CommitCandidateSnapshot() | candidate_snapshots.DeclaredCommitCandidateSnapshot():
            preimage = candidate_snapshots.live_comparison_preimage(snapshot)
            if preimage is None:
                return ReturnedCheckoutDrift(
                    CorrectionDrift.UNPROVEN_COMPARISON,
                    (FailureMismatch("snapshot_preimage", "full Git commit ID", snapshot.preimage_revision),),
                    _omission_problem(root.read_untracked_paths(checkout)),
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
                        None,
                    )
                case root.DirtyHeadCandidate():
                    return ReturnedCheckoutDrift(
                        CorrectionDrift.CANDIDATE,
                        (FailureMismatch("checkout_state", "clean", "dirty"),),
                        _omission_problem(root.read_untracked_paths(checkout)),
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
        None,
    )


def observe_current_correction_candidate(
    checkout: Path,
    brief: work_brief_models.WorkBrief,
    snapshot: candidate_snapshots.CandidateSnapshot,
    assessed: work_brief_models.CorrectionCandidateBinding | None,
) -> work_brief_models.CorrectionCandidateBinding | ReturnedCheckoutDrift | UnbindableCorrectionPaths:
    """Bind the live candidate after selecting its returned lineage, or recheck an existing assessment."""
    branch, head = root.observe_candidate_checkout_identity(checkout)
    if (
        assessed is None
        and (lineage := returned_lineage_drift(brief, snapshot, branch, head, exact_checkout=False)) is not None
    ):
        return lineage
    candidate = root.read_working_tree_candidate_at_head(checkout, head)
    lineage = returned_lineage_drift(brief, snapshot, branch, candidate.preimage_revision, exact_checkout=False)
    if assessed is None and lineage is not None:
        return lineage
    current = correction_candidate_binding(candidate, root.read_untracked_paths(checkout))
    if assessed is None or isinstance(current, UnbindableCorrectionPaths):
        return lineage or current
    return _assessed_candidate_drift(lineage, current, assessed) or current


def _assessed_candidate_drift(
    lineage: ReturnedCheckoutDrift | None,
    current: work_brief_models.CorrectionCandidateBinding,
    assessed: work_brief_models.CorrectionCandidateBinding,
) -> ReturnedCheckoutDrift | None:
    assessed_mismatches = changed_fields(
        ("current_candidate", assessed.candidate, current.candidate),
        (
            "omitted_untracked_paths",
            msgspec.json.encode(assessed.omitted_untracked_paths).decode(),
            msgspec.json.encode(current.omitted_untracked_paths).decode(),
        ),
    )
    if lineage is not None:
        return replace(lineage, mismatches=lineage.mismatches + assessed_mismatches)
    if assessed_mismatches:
        return ReturnedCheckoutDrift(CorrectionDrift.STALE_ASSESSMENT, assessed_mismatches, None)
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
        current = root.read_working_tree_candidate_at_head(checkout, head)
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
            current = root.read_working_tree_candidate_at_head(checkout, head)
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
                "declared omissions. Obtain an independent assessment of the clean HEAD commit, "
                "then rediscover action_id.kind 'dispatch' for replacement readiness.",
                (FailureFact("current_head_revision", head),),
                mismatches,
            )
        case _ as unreachable:
            assert_never(unreachable)


def _replacement_stale(brief: work_brief_models.WorkBrief, expected: str, observed: str) -> DispatchPrerequisite:
    match brief.checkout_selection:
        case work_models.CheckoutSelection.ISOLATED:
            step = "On the bound branch, prepare and independently assess its full clean HEAD commit."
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
