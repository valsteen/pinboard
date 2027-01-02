"""Compose dispatch selection, reviewed sources and immutable prompt publication.

Reads only selected checkout and artifact authorities; publication preserves
terminal effects without changing lifecycle, authority or launching an agent.

Its declared exceptions sit at the artifact and SQLite effect boundaries: an artifact or SQLite invariant violation
is corrupt storage and propagates, and an infrastructure error before any publication changed nothing and
propagates; after a publication the error becomes a typed failure that names it.
"""

import hashlib
from collections.abc import Callable
from dataclasses import dataclass
from dataclasses import replace as dataclass_replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Literal, assert_never

import msgspec

from pinboard.adapters import dispatch_prompts, dispatch_recovery, early_continuations, review_diff_shape
from pinboard.adapters.dispatch_failures import (
    CorrectionReadDetails as CorrectionReadDetails,
)
from pinboard.adapters.dispatch_failures import (
    CorrectionReadFailure as CorrectionReadFailure,
)
from pinboard.adapters.dispatch_failures import (
    DispatchErrorCode as DispatchErrorCode,
)
from pinboard.adapters.dispatch_failures import (
    DispatchFailure as DispatchFailure,
)
from pinboard.adapters.dispatch_failures import (
    DispatchFailureCode as DispatchFailureCode,
)
from pinboard.adapters.dispatch_failures import (
    DispatchResult as DispatchResult,
)
from pinboard.adapters.files import root
from pinboard.adapters.files.brief_sources import (
    observe_base_brief_source,
    observe_checkout_brief_source,
    observe_tracked_candidate_source,
    select_base_brief_source,
)
from pinboard.adapters.files.errors import ArtifactError, ArtifactErrorCode
from pinboard.adapters.native_inputs import project_native_prerequisite, project_native_snapshot
from pinboard.adapters.sqlite.artifact_blobs import ArtifactPurgedError
from pinboard.application import (
    action_models,
    brief_review_lineage,
    candidate_snapshots,
    checkpoint_packages,
    diff_shape,
    queries,
    query_models,
    stored_state,
    work_brief_models,
)
from pinboard.application.artifact_publication import (
    ArtifactAcceptanceFailure,
    PublicationSurface,
    PublishedFailureDetails,
    UnconfirmedWriteDetails,
    UnpublishedFailureDetails,
)
from pinboard.application.brief_source_models import (
    AuthoritySelector,
    BriefSourceFailure,
    parse_authority_selector,
)
from pinboard.application.brief_sources import AbsentBriefSource
from pinboard.application.dispatch import (
    publish_dispatch_review,
    recheck_dispatch_authority,
    select_correction_review_binding_key,
    select_dispatch,
)
from pinboard.application.dispatch_models import (
    DispatchArtifactPort,
    DispatchEnvironment,
    DispatchRejectionCode,
    PublishedAgentPrompt,
    WorkerPromptSubject,
    publish_agent_prompt,
)
from pinboard.application.dispatch_models import DispatchFailure as ApplicationDispatchFailure
from pinboard.application.hotspot_map import AggregateViewScope
from pinboard.application.ports import EvidenceSelectionFacts, EvidenceSelectionSnapshot, WorkStore, WorkStoreError
from pinboard.application.work_briefs import (
    canonical_checkpoint_bytes,
    canonical_correction_source_review_bytes,
    canonical_reviewed_authority_set_bytes,
    canonical_work_brief_bytes,
    canonical_work_brief_review_bytes,
    decode_canonical_accepted_brief,
    decode_canonical_work_brief,
    decode_canonical_work_brief_review,
    ready_review_key_sha256,
    validate_executable_work_brief,
    validate_local_correction_source_review,
    validate_reused_coverage_correction_review,
    validate_reviewed_authority_digests,
    validate_work_brief_review,
)
from pinboard.domain import decision_models, work_models
from pinboard.domain.errors import (
    ChangedSurface,
    DecisionFailure,
    DecisionFailureCode,
    EffectDisposition,
    FailureDetails,
    FailureFact,
    FailureMismatch,
    RetryDisposition,
)
from pinboard.domain.identifiers import ArtifactRefId, AttemptId, HistoryId, ReviewId, WorkItemId


def _correction_read_details(
    observed: tuple[FailureFact, ...], mismatches: tuple[FailureMismatch, ...]
) -> CorrectionReadDetails:
    return CorrectionReadDetails(observed, mismatches, RetryDisposition.CORRECT_INPUT)


@dataclass(frozen=True, slots=True)
class ReviewedDispatch:
    review: work_brief_models.ReadyWorkBriefReview
    review_id: ReviewId


@dataclass(frozen=True, slots=True)
class OrdinaryDispatch:
    pass


@dataclass(frozen=True, slots=True)
class ReturnedEvidence:
    receipt: stored_state.StoredTransitionReceipt
    input_schema: action_models.ReturnReceiptInputSchema
    identity: work_brief_models.PortableArtifactIdentity
    evidence: candidate_snapshots.CandidateSnapshotEvidence
    reason: str
    consolidation_decision: work_models.ReturnConsolidationDecision | None

    @property
    def reference(self) -> stored_state.EvidenceArtifactReference:
        return self.evidence.reference

    @property
    def snapshot(self) -> candidate_snapshots.CandidateSnapshot:
        return self.evidence.snapshot


@dataclass(frozen=True, slots=True)
class CorrectionDispatch:
    review: (
        work_brief_models.CorrectionSourceReview
        | work_brief_models.ReusedCoverageCorrectionReview
        | work_brief_models.LocalCorrectionSourceReview
    )
    review_id: ReviewId
    correction_history_id: HistoryId


@dataclass(frozen=True, slots=True)
class CurrentCandidateCorrectionDispatch:
    review: work_brief_models.CorrectionSourceReview | work_brief_models.LocalCorrectionSourceReview
    review_id: ReviewId
    correction_history_id: HistoryId
    binding: work_brief_models.CorrectionCandidateBinding


type CorrectionPreparation = CorrectionDispatch | CurrentCandidateCorrectionDispatch


@dataclass(frozen=True, slots=True)
class CorrectionContext:
    effective_brief: work_brief_models.WorkBrief
    return_receipt: stored_state.StoredTransitionReceipt
    return_input_schema: action_models.ReturnReceiptInputSchema
    starting_candidate: work_brief_models.PortableArtifactIdentity
    starting_candidate_reference: stored_state.EvidenceArtifactReference
    starting_snapshot: candidate_snapshots.CandidateSnapshot
    correction_reason: str
    correction_history_id: HistoryId
    reuse_eligible: bool
    reuse_blockers: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class VerifiedReturnedCandidate:
    evidence: candidate_snapshots.CandidateSnapshotEvidence
    consolidation_decision: work_models.ReturnConsolidationDecision | None
    observation: dispatch_recovery.TrackedReturnedCheckout


@dataclass(frozen=True, slots=True)
class UnverifiedCheckoutDrift:
    evidence: candidate_snapshots.CandidateSnapshotEvidence
    consolidation_decision: work_models.ReturnConsolidationDecision | None
    observation: dispatch_recovery.ReturnedCheckoutDrift


type CorrectionCheckoutWitness = VerifiedReturnedCandidate | UnverifiedCheckoutDrift


@dataclass(frozen=True, slots=True)
class CorrectionSources:
    brief: work_brief_models.WorkBrief
    removed_selectors: tuple[str, ...]
    base_failures: tuple[FailureFact, ...]
    mismatches: tuple[FailureMismatch, ...]

    @property
    def reviewed_authorities(self) -> tuple[work_brief_models.ReviewedAuthority, ...]:
        checkpoint = dispatch_recovery.cross_boundary_checkpoint(self.brief.checkpoint)
        return () if checkpoint is None else checkpoint.reviewed_authorities


@dataclass(frozen=True, slots=True)
class ReplacementReadiness:
    candidate: str
    proof: stored_state.EvidenceArtifactReference
    ready_review: stored_state.EvidenceArtifactReference
    changed_surfaces: tuple[PublicationSurface, ...]
    aggregate_scope: AggregateViewScope


class ReplacementReadinessProof(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Bind independent current-candidate assessment to exact historical return evidence."""

    schema: Literal["pinboard-replacement-readiness-proof/v1"]
    source_review: work_brief_models.CorrectionSourceReview
    current_candidate: work_brief_models.NonEmptyLine


type DispatchPreparationChoice = (
    OrdinaryDispatch | ReviewedDispatch | CorrectionDispatch | CurrentCandidateCorrectionDispatch
)


@dataclass(frozen=True, slots=True)
class ReuseAcceptedDispatchReview:
    brief_artifact_ref_id: ArtifactRefId


@dataclass(frozen=True, slots=True)
class PublishSuppliedDispatchReview:
    review_key_sha256: str
    candidate: bytes
    review_id: ReviewId


type DispatchReviewChoice = ReuseAcceptedDispatchReview | PublishSuppliedDispatchReview


def _merge_changed_surfaces(*groups: tuple[PublicationSurface, ...]) -> tuple[PublicationSurface, ...]:
    return tuple(
        surface
        for surface in (
            ChangedSurface.ACCEPTED_ARTIFACT_REFERENCE,
            ChangedSurface.LEDGER,
        )
        if any(surface in group for group in groups)
    )


def _published_selector(
    field: str, selector: str, changed_surfaces: tuple[PublicationSurface, ...]
) -> tuple[FailureFact, ...]:
    return (FailureFact(field, selector),) if changed_surfaces else ()


def _published_surfaces(
    details: FailureDetails | PublishedFailureDetails | UnpublishedFailureDetails | None,
) -> tuple[PublicationSurface, ...]:
    """Name what an earlier publication changed; unchanged failure details changed nothing."""
    match details:
        case PublishedFailureDetails(changed_surfaces=surfaces):
            return surfaces
        case FailureDetails() | UnpublishedFailureDetails() | None:
            return ()
        case _ as unreachable:
            assert_never(unreachable)


def _publication_scope(scope: AggregateViewScope, later: AggregateViewScope) -> AggregateViewScope:
    return (
        AggregateViewScope.BOARD_AND_MAP
        if AggregateViewScope.BOARD_AND_MAP in (scope, later)
        else AggregateViewScope.BOARD_ONLY
    )


def _failed_publication_scope(
    details: PublishedFailureDetails | UnpublishedFailureDetails | FailureDetails | None,
) -> AggregateViewScope:
    return details.aggregate_scope if isinstance(details, PublishedFailureDetails) else AggregateViewScope.BOARD_ONLY


def _after_publication_failure(
    code: DispatchFailureCode,
    message: str,
    changed_surfaces: tuple[PublicationSurface, ...],
    scope: AggregateViewScope,
    details: FailureDetails | PublishedFailureDetails | None,
    published_selectors: tuple[FailureFact, ...],
) -> DispatchFailure:
    if not changed_surfaces:
        return DispatchFailure(code, message, details)
    prior = details
    return DispatchFailure(
        code,
        message,
        PublishedFailureDetails(
            (*published_selectors, *(() if prior is None else prior.observed)),
            () if prior is None else prior.mismatches,
            changed_surfaces,
            () if prior is None else prior.alternatives,
            _publication_scope(scope, _failed_publication_scope(prior)),
            prior.retry if isinstance(prior, PublishedFailureDetails) else RetryDisposition.DO_NOT_RETRY,
        ),
    )


def _artifact_failure_after_publication(
    failure: ArtifactAcceptanceFailure,
    changed_surfaces: tuple[PublicationSurface, ...],
    scope: AggregateViewScope,
    published_selectors: tuple[FailureFact, ...],
) -> ArtifactAcceptanceFailure:
    """Report an artifact failure that followed this operation's earlier publications as published."""
    prior = failure.details
    details_type = UnconfirmedWriteDetails if isinstance(prior, UnconfirmedWriteDetails) else PublishedFailureDetails
    published = details_type(
        (*published_selectors, *prior.observed),
        prior.mismatches,
        _merge_changed_surfaces(changed_surfaces, _published_surfaces(prior)),
        prior.alternatives if isinstance(prior, PublishedFailureDetails) else (),
        _publication_scope(scope, _failed_publication_scope(prior)),
        prior.retry,
    )
    return dataclass_replace(failure, details=published)


def _after_infrastructure_failure(
    code: DispatchErrorCode,
    error: ArtifactError | WorkStoreError,
    changed_surfaces: tuple[PublicationSurface, ...],
    scope: AggregateViewScope,
    published_selectors: tuple[FailureFact, ...],
) -> DispatchFailure:
    return DispatchFailure(
        code,
        str(error),
        PublishedFailureDetails(published_selectors, (), changed_surfaces, (), scope, RetryDisposition.DO_NOT_RETRY),
    )


def _record_dispatch_review_binding(
    store: WorkStore,
    action: decision_models.DispatchAction,
    brief_ref_id: ArtifactRefId,
    review: stored_state.EvidenceArtifactReference,
    surfaces: tuple[PublicationSurface, ...],
    scope: AggregateViewScope,
    selectors: tuple[FailureFact, ...],
) -> bool | DispatchFailure:
    binding = work_models.BriefReviewBinding(
        brief_ref_id,
        action.capability.subject,
        review.artifact_ref_id,
        brief_ref_id,
        work_models.BriefReviewBindingKind.DIRECT,
    )
    facts = (*selectors, FailureFact("binding_review_selector", review.selector))
    try:
        recorded = store.record_dispatch_review_binding(binding, action)
    except WorkStoreError as error:
        if error.invariant_violation:
            raise
        if error.write_unconfirmed:
            return DispatchFailure(
                DispatchErrorCode.DISPATCH_BINDING_FAILED,
                str(error),
                UnconfirmedWriteDetails(facts, (), surfaces, (), scope, RetryDisposition.DO_NOT_RETRY),
            )
        retry = RetryDisposition.RETRY_SAME_INPUT if error.retryable else RetryDisposition.DO_NOT_RETRY
        return DispatchFailure(
            DispatchErrorCode.DISPATCH_BINDING_FAILED,
            str(error),
            PublishedFailureDetails(facts, (), surfaces, (), scope, retry)
            if surfaces
            else FailureDetails(facts, (), retry, EffectDisposition.UNCHANGED, (), ()),
        )
    if isinstance(recorded, DecisionFailure):
        return _after_publication_failure(
            DispatchErrorCode.STALE_ACTION, recorded.message, surfaces, scope, recorded.details, facts
        )
    return recorded


def _route_failure_details(
    route: dispatch_recovery.DispatchRoute,
    observed: tuple[FailureFact, ...],
    mismatches: tuple[FailureMismatch, ...],
) -> FailureDetails:
    if isinstance(route, dispatch_recovery.DispatchPrerequisite):
        observed += route.observed
        mismatches += route.mismatches
    return _fresh_review_details(observed, mismatches)


def _fresh_review_details(
    observed: tuple[FailureFact, ...],
    mismatches: tuple[FailureMismatch, ...],
) -> FailureDetails:
    return FailureDetails(
        observed=observed,
        mismatches=mismatches,
        retry=RetryDisposition.CORRECT_INPUT,
        effect=EffectDisposition.UNCHANGED,
        changed_surfaces=(),
        alternatives=(),
    )


@dataclass(frozen=True, slots=True)
class _CorrectionReviewBindingSource:
    checkout: dispatch_recovery.ReturnedCheckout


@dataclass(frozen=True, slots=True)
class _ReplacementReviewBindingSource:
    route: dispatch_recovery.DispatchAvailable


type _ReviewBindingSource = (
    brief_review_lineage.ReviewScope | _CorrectionReviewBindingSource | _ReplacementReviewBindingSource
)


@dataclass(frozen=True, slots=True)
class _CrossBoundaryReviewBinding:
    review: work_brief_models.ReadyWorkBriefReview
    checkpoint: work_brief_models.CrossBoundaryCheckpoint


def _stale_review_failure(
    binding: (
        _CrossBoundaryReviewBinding
        | work_brief_models.ReusedCoverageCorrectionReview
        | work_brief_models.LocalCorrectionSourceReview
    ),
    brief: work_brief_models.WorkBrief,
    binding_source: _ReviewBindingSource,
) -> DispatchFailure:
    current_accepted_brief_sha256 = hashlib.sha256(canonical_work_brief_bytes(brief)).hexdigest()
    match binding_source:
        case (brief_review_lineage.FullReviewScope() | brief_review_lineage.DeltaReviewScope()) as scope:
            route = dispatch_recovery.initial_review_route(scope)
            source_facts = (
                FailureFact("binding_source_tool", "pinboard_brief_review"),
                FailureFact("binding_source_operation", "status"),
                FailureFact("next_dispatch_kind", route.kind),
            )
            source_hint = "Copy the current digest bindings before retrying. " + route.guidance
        case _ReplacementReviewBindingSource(route=route):
            source_facts = (
                FailureFact("binding_source_tool", "pinboard_brief_review"),
                FailureFact("binding_source_operation", "status"),
                FailureFact("alternate_binding_source_tool", "pinboard_return_context"),
                FailureFact("alternate_binding_source_selection", "historical"),
                FailureFact("next_dispatch_kind", route.kind),
            )
            source_hint = (
                "Read the accepted brief digest bindings with pinboard_brief_review operation 'status'. "
                + route.guidance
            )
        case _CorrectionReviewBindingSource(checkout=checkout):
            route = _correction_route(brief, checkout)
            source_facts = (FailureFact("effective_brief_digest_field", "effective_brief_sha256"),)
            source_hint = route.guidance
            if isinstance(route, dispatch_recovery.DispatchAvailable):
                binding_facts, binding_hint = dispatch_recovery.correction_binding_sources(checkout)
                source_facts += (FailureFact("next_dispatch_kind", route.kind), *binding_facts)
                source_hint += (
                    f"{binding_hint} Use effective_brief_sha256 as accepted_brief_sha256 and copy checkpoint_sha256 "
                    "and reviewed_authority_set_sha256 when applicable."
                )
        case _ as unreachable:
            assert_never(unreachable)
    match binding:
        case _CrossBoundaryReviewBinding(review=review, checkpoint=checkpoint):
            current_checkpoint_sha256 = hashlib.sha256(canonical_checkpoint_bytes(checkpoint)).hexdigest()
            current_authority_set_sha256 = hashlib.sha256(
                canonical_reviewed_authority_set_bytes(checkpoint.reviewed_authorities)
            ).hexdigest()
            observed = (
                FailureFact("provided_accepted_brief_sha256", review.accepted_brief_sha256),
                FailureFact("current_accepted_brief_sha256", current_accepted_brief_sha256),
                FailureFact("provided_checkpoint_sha256", review.checkpoint_sha256),
                FailureFact("current_checkpoint_sha256", current_checkpoint_sha256),
                FailureFact(
                    "provided_reviewed_authority_set_sha256",
                    review.reviewed_authority_set_sha256,
                ),
                FailureFact("current_reviewed_authority_set_sha256", current_authority_set_sha256),
                *source_facts,
            )
            mismatches = (
                *(
                    (
                        FailureMismatch(
                            "accepted_brief_sha256",
                            current_accepted_brief_sha256,
                            review.accepted_brief_sha256,
                        ),
                    )
                    if review.accepted_brief_sha256 != current_accepted_brief_sha256
                    else ()
                ),
                *(
                    (FailureMismatch("checkpoint_sha256", current_checkpoint_sha256, review.checkpoint_sha256),)
                    if review.checkpoint_sha256 != current_checkpoint_sha256
                    else ()
                ),
                *(
                    (
                        FailureMismatch(
                            "reviewed_authority_set_sha256",
                            current_authority_set_sha256,
                            review.reviewed_authority_set_sha256,
                        ),
                    )
                    if review.reviewed_authority_set_sha256 != current_authority_set_sha256
                    else ()
                ),
            )
            message = (
                "Brief review is not bound to the current accepted brief, checkpoint, and reviewed authorities. "
                f"{source_hint}"
            )
        case (
            work_brief_models.ReusedCoverageCorrectionReview() | work_brief_models.LocalCorrectionSourceReview()
        ) as review:
            observed = (
                FailureFact("provided_accepted_brief_sha256", review.accepted_brief_sha256),
                FailureFact("current_accepted_brief_sha256", current_accepted_brief_sha256),
                *source_facts,
            )
            mismatches = (
                (
                    FailureMismatch(
                        "accepted_brief_sha256",
                        current_accepted_brief_sha256,
                        review.accepted_brief_sha256,
                    ),
                )
                if review.accepted_brief_sha256 != current_accepted_brief_sha256
                else ()
            )
            message = f"Brief review is not bound to the current accepted brief. {source_hint}"
        case _ as unreachable:
            assert_never(unreachable)
    return DispatchFailure(
        DispatchErrorCode.DISPATCH_BRIEF_REVIEW_STALE,
        message,
        _fresh_review_details(observed, mismatches),
    )


def _stale_authority_failure(
    authority_id: str,
    provided_sha256: str,
    current_sha256: str,
    message: str,
) -> CorrectionReadFailure:
    return CorrectionReadFailure(
        DispatchErrorCode.DISPATCH_AUTHORITY_STALE,
        message,
        _correction_read_details(
            (
                FailureFact("authority_id", authority_id),
                FailureFact("provided_selected_source_sha256", provided_sha256),
                FailureFact("current_selected_source_sha256", current_sha256),
            ),
            (FailureMismatch("selected_source_sha256", current_sha256, provided_sha256),),
        ),
    )


def review_failure(
    error: work_brief_models.WorkBriefFailure | work_brief_models.ReviewEvidenceFailure,
) -> DispatchFailure:
    match error:
        case work_brief_models.WorkBriefFailure():
            match error.code:
                case (
                    work_brief_models.WorkBriefErrorCode.BRIEF_INVALID
                    | work_brief_models.WorkBriefErrorCode.BRIEF_NOT_CANONICAL
                    | work_brief_models.WorkBriefErrorCode.REVIEW_INVALID
                    | work_brief_models.WorkBriefErrorCode.REVIEW_NOT_CANONICAL
                ):
                    code = DispatchErrorCode.DISPATCH_BRIEF_REVIEW_INVALID
                case work_brief_models.WorkBriefErrorCode.REVIEW_NOT_INDEPENDENT:
                    code = DispatchErrorCode.DISPATCH_BRIEF_REVIEW_NOT_INDEPENDENT
                case work_brief_models.WorkBriefErrorCode.REVIEW_STALE:
                    code = DispatchErrorCode.DISPATCH_BRIEF_REVIEW_STALE
                case _ as unreachable:
                    assert_never(unreachable)
        case work_brief_models.ReviewEvidenceFailure():
            match error.code:
                case (
                    work_brief_models.ReviewEvidenceErrorCode.PACKAGE_INVALID
                    | work_brief_models.ReviewEvidenceErrorCode.PACKAGE_NOT_CANONICAL
                    | work_brief_models.ReviewEvidenceErrorCode.PACKAGE_PROVENANCE_INVALID
                ):
                    code = DispatchErrorCode.DISPATCH_BRIEF_REVIEW_INVALID
                case work_brief_models.ReviewEvidenceErrorCode.REVIEW_NOT_READY:
                    code = DispatchErrorCode.DISPATCH_BRIEF_REVIEW_NOT_READY
                case _ as unreachable:
                    assert_never(unreachable)
        case _ as unreachable:
            assert_never(unreachable)
    return DispatchFailure(code, error.message, None)


def _review_validation_failure(
    failure: work_brief_models.WorkBriefFailure | work_brief_models.ReviewEvidenceFailure,
    review: (
        _CrossBoundaryReviewBinding
        | work_brief_models.ReusedCoverageCorrectionReview
        | work_brief_models.LocalCorrectionSourceReview
    ),
    brief: work_brief_models.WorkBrief,
    binding_source: _ReviewBindingSource,
) -> DispatchFailure:
    if (
        isinstance(failure, work_brief_models.WorkBriefFailure)
        and failure.code == work_brief_models.WorkBriefErrorCode.REVIEW_STALE
    ):
        return _stale_review_failure(review, brief, binding_source)
    return review_failure(failure)


def _dispatch_failure(failure: ApplicationDispatchFailure) -> DispatchFailure:
    match failure.code:
        case DecisionFailureCode() as code:
            return DispatchFailure(code, failure.message, None)
        case DispatchRejectionCode.ACTION_INVALID:
            code = DispatchErrorCode.DISPATCH_ACTION_INVALID
        case DispatchRejectionCode.ACTION_UNAVAILABLE:
            code = DispatchErrorCode.DISPATCH_ACTION_UNAVAILABLE
        case DispatchRejectionCode.ATTEMPT_NOT_ACTIVE:
            code = DispatchErrorCode.DISPATCH_ATTEMPT_NOT_ACTIVE
        case DispatchRejectionCode.BRIEF_MISSING:
            code = DispatchErrorCode.DISPATCH_BRIEF_MISSING
        case DispatchRejectionCode.REVIEW_COLLISION:
            code = DispatchErrorCode.DISPATCH_BRIEF_REVIEW_COLLISION
        case DispatchRejectionCode.STALE_ACTION:
            code = DispatchErrorCode.STALE_ACTION
        case _ as unreachable:
            assert_never(unreachable)
    return DispatchFailure(code, failure.message, failure.details)


def _validate_dispatch_identity(
    brief: work_brief_models.WorkBrief,
    attempt_id: str,
    attempt_branch: str,
    attempt_base_revision: str,
    checkpoint_id: str,
    environment: DispatchEnvironment,
    accepted_item_id: str | None,
    accepted_scope_revision: int | None,
    accepted_scope_digest: str | None,
    source_checkout_root: Path,
) -> DispatchFailure | None:
    if brief.attempt_id != attempt_id:
        return DispatchFailure(
            DispatchErrorCode.DISPATCH_BRIEF_INVALID, "Canonical work brief names a different attempt.", None
        )
    if accepted_item_id is not None and brief.item_id != accepted_item_id:
        return DispatchFailure(
            DispatchErrorCode.DISPATCH_BRIEF_INVALID, "Canonical work brief names a different item.", None
        )
    if accepted_scope_revision is not None and brief.accepted_scope.revision != accepted_scope_revision:
        return DispatchFailure(
            DispatchErrorCode.DISPATCH_BRIEF_INVALID,
            "Canonical work brief names a different accepted scope revision.",
            None,
        )
    if accepted_scope_digest is not None and brief.accepted_scope.digest != accepted_scope_digest:
        return DispatchFailure(
            DispatchErrorCode.DISPATCH_BRIEF_INVALID,
            "Canonical work brief names a different accepted scope digest.",
            None,
        )
    if brief.branch != attempt_branch or environment.branch != attempt_branch:
        return DispatchFailure(
            DispatchErrorCode.DISPATCH_BRANCH_MISMATCH,
            "Canonical brief, attempt, and dispatch environment branches must match.",
            None,
        )
    base_mismatches = tuple(
        mismatch
        for mismatch in (
            FailureMismatch("brief_base_revision", attempt_base_revision, brief.base_revision),
            FailureMismatch("environment_base_revision", attempt_base_revision, environment.starting_revision),
        )
        if mismatch.expected != mismatch.observed
    )
    if base_mismatches:
        return DispatchFailure(
            DispatchErrorCode.DISPATCH_BASE_REVISION_MISMATCH,
            "Canonical brief, attempt, and dispatch environment base revisions must match.",
            FailureDetails(
                observed=(
                    FailureFact("attempt_base_revision", attempt_base_revision),
                    FailureFact("brief_base_revision", brief.base_revision),
                    FailureFact("environment_base_revision", environment.starting_revision),
                ),
                mismatches=base_mismatches,
                retry=RetryDisposition.CORRECT_INPUT,
                effect=EffectDisposition.UNCHANGED,
                changed_surfaces=(),
                alternatives=(),
            ),
        )
    checkout = Path(environment.checkout)
    if not checkout.is_dir():
        return DispatchFailure(
            DispatchErrorCode.DISPATCH_CHECKOUT_MISSING, f"Checkout '{checkout}' is not a directory.", None
        )
    if checkout.resolve() != source_checkout_root.resolve():
        return DispatchFailure(
            DispatchErrorCode.DISPATCH_CHECKOUT_MISMATCH,
            "The dispatch environment checkout must match the selected source checkout.",
            None,
        )
    if brief.checkpoint.checkpoint_id != checkpoint_id:
        return DispatchFailure(
            DispatchErrorCode.DISPATCH_CHECKPOINT_MISSING,
            f"Checkpoint '{checkpoint_id}' is not the current canonical checkpoint.",
            None,
        )
    return None


def _read_dispatch_brief(
    accepted_brief_bytes: bytes,
    attempt_id: str,
    attempt_branch: str,
    attempt_base_revision: str,
    source_checkout_root: Path,
    checkpoint: str,
    environment: DispatchEnvironment,
    accepted_item_id: str | None,
    accepted_scope_revision: int | None,
    accepted_scope_digest: str | None,
    *,
    validate_original_authorities: bool,
    trusted_base_commit: work_models.GitCommitId | None,
) -> DispatchResult[work_brief_models.WorkBrief]:
    brief = decode_canonical_work_brief(accepted_brief_bytes)
    if isinstance(brief, work_brief_models.WorkBriefFailure):
        return DispatchFailure(DispatchErrorCode.DISPATCH_BRIEF_INVALID, brief.message, None)
    if (
        failure := _validate_dispatch_identity(
            brief,
            attempt_id,
            attempt_branch,
            attempt_base_revision,
            checkpoint,
            environment,
            accepted_item_id,
            accepted_scope_revision,
            accepted_scope_digest,
            source_checkout_root,
        )
    ) is not None:
        return failure
    cross_boundary = dispatch_recovery.cross_boundary_checkpoint(brief.checkpoint)
    if validate_original_authorities and cross_boundary is not None:
        failure = validate_reviewed_authority_digests(
            partial(select_base_brief_source, source_checkout_root, trusted_base_commit or attempt_base_revision),
            cross_boundary.reviewed_authorities,
        )
        match failure:
            case None:
                pass
            case work_brief_models.ReviewedAuthoritySelectionFailure(
                authority_id=authority_id,
                selector=selector,
                reason=reason,
            ):
                return DispatchFailure(
                    DispatchErrorCode.DISPATCH_AUTHORITY_UNREADABLE,
                    f"Cannot read reviewed authority '{authority_id}' ('{selector}') at accepted base "
                    f"'{attempt_base_revision}': {reason}",
                    None,
                )
            case work_brief_models.ReviewedAuthorityDigestMismatch(
                authority_id=authority_id,
                selector=selector,
                expected_sha256=provided_sha256,
                observed_sha256=current_sha256,
            ):
                return _stale_authority_failure(
                    authority_id,
                    provided_sha256,
                    current_sha256,
                    f"Reviewed authority '{authority_id}' ('{selector}') changed after review at accepted base "
                    f"'{attempt_base_revision}'.",
                ).dispatch_failure()
            case _ as unreachable:
                assert_never(unreachable)
    return brief


def _bound_checkout_problem(
    checkout: Path, expected_branch: str, branch: str | None, head: str, followup: work_models.GitCommitId | None
) -> dispatch_recovery.DispatchPrerequisite | None:
    problem = dispatch_recovery.rebound_branch_problem(expected_branch, branch)
    if problem is not None:
        return (
            problem
            if followup is None
            else dataclass_replace(
                problem, observed=(FailureFact("checkout_head", head), FailureFact("followup_preimage", followup))
            )
        )
    if (failure := early_continuations.followup_ancestry_failure(checkout, followup, head)) is not None:
        return dispatch_recovery.DispatchPrerequisite(
            failure.message + " Then rediscover action_id.kind 'dispatch'.",
            () if failure.details is None else failure.details.observed,
            (),
        )
    return None


def _replacement_candidate_route(
    checkout: Path,
    brief: work_brief_models.WorkBrief,
    checkpoint: work_brief_models.CrossBoundaryCheckpoint,
    comparison: str | None,
    snapshot: candidate_snapshots.CandidateSnapshot,
    head: str,
    followup: work_models.GitCommitId | None,
    assessed: str | None,
) -> dispatch_recovery.DispatchRoute:
    candidate = dispatch_recovery.observe_replacement_candidate(checkout, brief, comparison, snapshot, head, assessed)
    if isinstance(candidate, dispatch_recovery.DispatchPrerequisite):
        return candidate
    if (failure := early_continuations.followup_ancestry_failure(checkout, followup, candidate.head)) is not None:
        return dispatch_recovery.DispatchPrerequisite(
            failure.message + " Obtain a fresh independent assessment for replacement readiness.",
            () if failure.details is None else failure.details.observed,
            (),
        )
    return dispatch_recovery.select_dispatch_route(checkpoint, dispatch_recovery.ReboundDispatch())


def observe_dispatch_route(
    store: EvidenceSelectionSnapshot,
    checkout: Path,
    attempt: query_models.NonterminalAttemptContextFacts,
    brief: work_brief_models.WorkBrief,
    round_: dispatch_recovery.ReturnRound,
) -> dispatch_recovery.DispatchRoute:
    """Observe only the checkout and accepted return needed by one exact dispatch action."""
    if (problem := dispatch_recovery.checkout_selection_problem(brief, root.classify_checkout(checkout))) is not None:
        return problem
    match round_:
        case dispatch_recovery.CurrentReturn(history_id=history_id):
            evidence = read_selected_returned_evidence(store, attempt.attempt_id, history_id)
            if isinstance(evidence, CorrectionReadFailure):
                return dispatch_recovery.DispatchPrerequisite(
                    evidence.message,
                    () if evidence.details is None else evidence.details.observed,
                    () if evidence.details is None else evidence.details.mismatches,
                )
            return _correction_route(
                brief, dispatch_recovery.observe_returned_checkout(checkout, brief, evidence.snapshot)
            )
        case dispatch_recovery.HistoricalReturn(history_id=history_id):
            comparison, early = early_continuations.candidate_comparison(store, attempt)
            followup = None if early is None else early.landing.followup_preimage
            branch, head = root.observe_candidate_checkout_identity(checkout)
            if (problem := _bound_checkout_problem(checkout, brief.branch, branch, head, followup)) is not None:
                return problem
            checkpoint = dispatch_recovery.cross_boundary_checkpoint(brief.checkpoint)
            if checkpoint is None:
                return dispatch_recovery.select_dispatch_route(checkpoint, dispatch_recovery.ReboundDispatch())
            evidence = read_selected_returned_evidence(store, attempt.attempt_id, history_id)
            if isinstance(evidence, CorrectionReadFailure):
                return dispatch_recovery.DispatchPrerequisite(
                    evidence.message,
                    () if evidence.details is None else evidence.details.observed,
                    () if evidence.details is None else evidence.details.mismatches,
                )
            return _replacement_candidate_route(
                checkout, brief, checkpoint, comparison, evidence.snapshot, head, followup, None
            )
        case dispatch_recovery.NoReturn():
            early = store.read_early_continuation(
                attempt.attempt_id, attempt.brief_artifact_ref_id, attempt.base_revision, snapshot_ref_id=None
            )
            if early is not None:
                branch, head = root.observe_candidate_checkout_identity(checkout)
                if (
                    problem := _bound_checkout_problem(
                        checkout, brief.branch, branch, head, early.landing.followup_preimage
                    )
                ) is not None:
                    return problem
            return dispatch_recovery.observe_initial_dispatch(store, attempt, brief)
        case _ as unreachable:
            assert_never(unreachable)


def _validate_initial_review_return(
    store: EvidenceSelectionSnapshot,
    checkout: Path,
    attempt: query_models.NonterminalAttemptContextFacts,
    brief: work_brief_models.WorkBrief,
    review: work_brief_models.ReadyWorkBriefReview,
) -> DispatchFailure | None:
    match review:
        case work_brief_models.WorkBriefReview():
            return None
        case work_brief_models.WorkBriefDeltaReview():
            round_ = dispatch_recovery.classify_review_event(dispatch_recovery.latest_review_event(store, attempt))
            match round_:
                case dispatch_recovery.NoReturn():
                    return None
                case (
                    dispatch_recovery.CurrentReturn(history_id=history_id)
                    | dispatch_recovery.HistoricalReturn(history_id=history_id)
                ):
                    route = observe_dispatch_route(store, checkout, attempt, brief, round_)
                    return DispatchFailure(
                        DispatchErrorCode.DISPATCH_BRIEF_REVIEW_ARGUMENT_INVALID,
                        f"Initial delta brief review cannot authorize dispatch after a candidate return. {route.guidance}",
                        _route_failure_details(route, (FailureFact("current_review_history_id", history_id),), ()),
                    )
                case _ as unreachable:
                    assert_never(unreachable)
        case _ as unreachable:
            assert_never(unreachable)


def _validate_dispatch_checkout(
    store: EvidenceSelectionFacts, checkout: Path, brief: work_brief_models.WorkBrief
) -> DispatchFailure | None:
    observed = root.classify_checkout(checkout)
    if (problem := dispatch_recovery.checkout_selection_problem(brief, observed)) is not None:
        return DispatchFailure(
            DispatchErrorCode.DISPATCH_BRIEF_INVALID, problem.guidance, _route_failure_details(problem, (), ())
        )
    if (failure := validate_executable_work_brief(store, brief, observed)) is not None:
        return DispatchFailure(DispatchErrorCode.DISPATCH_BRIEF_INVALID, failure.message, None)
    return None


def _validate_replacement_brief(
    store: EvidenceSelectionFacts,
    checkout: Path,
    attempt: query_models.NonterminalAttemptContextFacts,
    brief: work_brief_models.WorkBrief,
) -> DispatchFailure | None:
    if (failure := queries.validate_attempt_brief_identity(attempt, brief)) is not None:
        return DispatchFailure(DispatchErrorCode.DISPATCH_BRIEF_INVALID, failure.message, failure.details)
    return _validate_dispatch_checkout(store, checkout, brief)


def _replacement_readiness_context(
    store: EvidenceSelectionSnapshot,
    source_checkout_root: Path,
    action: decision_models.DispatchAction,
    checkpoint_id: str,
    review: work_brief_models.CorrectionSourceReview,
    current_candidate: str,
    history_id: HistoryId,
) -> DispatchResult[tuple[work_brief_models.WorkBrief, candidate_snapshots.CandidateSnapshot, ArtifactRefId]]:
    selected = select_dispatch(store, action, datetime.now(UTC))
    if isinstance(selected, ApplicationDispatchFailure):
        return _dispatch_failure(selected)
    attempt = selected.attempt
    brief = decode_canonical_work_brief(store.read(selected.brief_reference))
    if isinstance(brief, work_brief_models.WorkBriefFailure):
        return DispatchFailure(
            DispatchErrorCode.DISPATCH_BRIEF_INVALID, "Current canonical brief is unavailable.", None
        )
    if (failure := _validate_replacement_brief(store, source_checkout_root, attempt, brief)) is not None:
        return failure
    event = dispatch_recovery.latest_review_event(store, attempt)
    return_round = dispatch_recovery.classify_review_event(event)
    if not isinstance(return_round, dispatch_recovery.HistoricalReturn) or return_round.history_id != history_id:
        route = observe_dispatch_route(store, source_checkout_root, attempt, brief, return_round)
        return DispatchFailure(
            DispatchErrorCode.DISPATCH_BRIEF_REVIEW_ARGUMENT_INVALID,
            f"Replacement readiness requires the latest return made historical by rebind. {route.guidance}",
            _route_failure_details(
                route,
                (
                    FailureFact("selected_return_history_id", history_id),
                    FailureFact("current_review_history_id", None if event is None else event.receipt.history_id),
                    FailureFact("rebound_since_return", None if event is None else event.rebound_since),
                ),
                (),
            ),
        )
    checkpoint = dispatch_recovery.cross_boundary_checkpoint(brief.checkpoint)
    if checkpoint is None or checkpoint.checkpoint_id != checkpoint_id:
        route = observe_dispatch_route(store, source_checkout_root, attempt, brief, return_round)
        return DispatchFailure(
            DispatchErrorCode.DISPATCH_BRIEF_REVIEW_ARGUMENT_INVALID,
            f"Replacement readiness requires the exact current cross-boundary checkpoint. {route.guidance}",
            _route_failure_details(route, (), ()),
        )
    comparison, early = early_continuations.candidate_comparison(store, attempt)
    followup = None if early is None else early.landing.followup_preimage
    branch, head = root.observe_candidate_checkout_identity(source_checkout_root)
    if (problem := _bound_checkout_problem(source_checkout_root, brief.branch, branch, head, followup)) is not None:
        return DispatchFailure(
            DispatchErrorCode.DISPATCH_BRIEF_REVIEW_STALE, problem.guidance, _route_failure_details(problem, (), ())
        )
    returned = read_selected_returned_evidence(store, attempt.attempt_id, history_id)
    if isinstance(returned, CorrectionReadFailure):
        return returned.dispatch_failure()
    snapshot = returned.snapshot
    route = _replacement_candidate_route(
        source_checkout_root, brief, checkpoint, comparison, snapshot, head, followup, current_candidate
    )
    if isinstance(route, dispatch_recovery.DispatchPrerequisite):
        return DispatchFailure(
            DispatchErrorCode.DISPATCH_BRIEF_REVIEW_STALE, route.guidance, _route_failure_details(route, (), ())
        )
    if (
        failure := _match_returned_evidence(
            returned, review.starting_candidate, review.correction_input.reason, lambda: route
        )
    ) is not None:
        return failure.dispatch_failure()
    if (failure := validate_work_brief_review(review.contract_review, brief)) is not None:
        return _review_validation_failure(
            failure,
            _CrossBoundaryReviewBinding(review.contract_review, checkpoint),
            brief,
            _ReplacementReviewBindingSource(route),
        )
    trusted_base = brief.base_revision if early is None else early.trusted_base_commit
    if (
        failure := _validate_replacement_sources(
            source_checkout_root,
            (comparison or trusted_base) if early is None else trusted_base,
            checkpoint.reviewed_authorities,
        )
    ) is not None:
        return failure
    return brief, snapshot, attempt.brief_artifact_ref_id


def _validate_replacement_sources(
    source_checkout_root: Path,
    base_revision: str,
    authorities: tuple[work_brief_models.ReviewedAuthority, ...],
) -> DispatchFailure | None:
    """Apply the shared base-pin rule to each authority so one refusal names every failing pin; no effects."""
    select_source = partial(select_base_brief_source, source_checkout_root, base_revision)
    base_failures: list[FailureFact] = []
    mismatches: list[FailureMismatch] = []
    for authority in authorities:
        failure = validate_reviewed_authority_digests(select_source, (authority,))
        match failure:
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
        f"Correct the accepted brief's source bindings at that base. {dispatch_recovery.REBIND}",
        _fresh_review_details(tuple(base_failures), tuple(mismatches)),
    )


def prepare_replacement_readiness(
    store: WorkStore,
    artifacts: DispatchArtifactPort,
    source_checkout_root: Path,
    action: decision_models.DispatchAction,
    checkpoint_id: str,
    review: work_brief_models.CorrectionSourceReview,
    current_candidate: str,
    review_id: ReviewId,
    history_id: HistoryId,
) -> DispatchResult[ReplacementReadiness] | ArtifactAcceptanceFailure:
    """Publish candidate proof then plain readiness; never publish a prompt or change lifecycle/authority."""
    with store.evidence_snapshot() as selected:
        context = _replacement_readiness_context(
            selected, source_checkout_root, action, checkpoint_id, review, current_candidate, history_id
        )
    if isinstance(context, DispatchFailure):
        return context
    brief, snapshot, brief_artifact_ref_id = context
    proof_key = (
        "replacement-readiness-"
        + hashlib.sha256(
            msgspec.json.encode((_correction_review_subject(review, snapshot), current_candidate))
        ).hexdigest()
    )
    proof_bytes = (
        msgspec.json.encode(
            ReplacementReadinessProof("pinboard-replacement-readiness-proof/v1", review, current_candidate),
            order="sorted",
        )
        + b"\n"
    )
    surfaces: tuple[PublicationSurface, ...] = ()
    scope = AggregateViewScope.BOARD_ONLY
    selectors: tuple[FailureFact, ...] = ()
    publications: list[stored_state.EvidenceArtifactReference] = []
    try:
        for key, content in (
            (proof_key, proof_bytes),
            (ready_review_key_sha256(brief), canonical_work_brief_review_bytes(review.contract_review)),
        ):
            publication = publish_dispatch_review(
                store,
                artifacts,
                WorkItemId(brief.item_id),
                AttemptId(brief.attempt_id),
                key,
                content,
                review_id,
                datetime.now(UTC),
            )
            if isinstance(publication, ApplicationDispatchFailure):
                failure = _dispatch_failure(publication)
                return _after_publication_failure(
                    failure.code,
                    failure.message,
                    _merge_changed_surfaces(surfaces, _published_surfaces(failure.details)),
                    scope,
                    failure.details,
                    selectors,
                )
            if isinstance(publication, ArtifactAcceptanceFailure):
                if not surfaces:
                    return publication
                return _artifact_failure_after_publication(publication, surfaces, scope, selectors)
            surfaces = _merge_changed_surfaces(surfaces, publication.changed_surfaces)
            scope = _publication_scope(scope, publication.aggregate_scope)
            selectors += _published_selector(
                "published_readiness_selector", publication.reference.selector, publication.changed_surfaces
            )
            publications.append(publication.reference)
            with store.evidence_snapshot() as selected:
                if selected.read(publication.reference) != content:
                    raise AssertionError("Accepted readiness bytes differ from their immutable publication.")
                rechecked = _replacement_readiness_context(
                    selected, source_checkout_root, action, checkpoint_id, review, current_candidate, history_id
                )
            if isinstance(rechecked, DispatchFailure):
                return _after_publication_failure(
                    rechecked.code, rechecked.message, surfaces, scope, rechecked.details, selectors
                )
    except (ArtifactError, WorkStoreError) as error:
        if (
            not surfaces
            or (isinstance(error, ArtifactError) and error.code == ArtifactErrorCode.STORAGE_INVARIANT_VIOLATION)
            or (isinstance(error, WorkStoreError) and error.invariant_violation)
        ):
            raise
        return _after_infrastructure_failure(
            DispatchErrorCode.DISPATCH_REVIEW_READ_FAILED, error, surfaces, scope, selectors
        )
    proof, ready_review = publications
    binding_changed = _record_dispatch_review_binding(
        store, action, brief_artifact_ref_id, ready_review, surfaces, scope, selectors
    )
    if isinstance(binding_changed, DispatchFailure):
        return binding_changed
    if binding_changed:
        surfaces = _merge_changed_surfaces(surfaces, (ChangedSurface.LEDGER,))
    return ReplacementReadiness(current_candidate, proof, ready_review, surfaces, scope)


def _validate_correction_history(
    store: EvidenceSelectionSnapshot,
    source_checkout_root: Path,
    attempt: query_models.NonterminalAttemptContextFacts,
    brief: work_brief_models.WorkBrief,
    correction_history_id: HistoryId,
) -> CorrectionReadFailure | None:
    facts = store.read_review_job_context(attempt.attempt_id, None, correction_history_id, None, None)
    if facts is None or not isinstance(facts.attempt, query_models.NonterminalAttemptContextFacts):
        return CorrectionReadFailure(
            DispatchErrorCode.DISPATCH_BRIEF_REVIEW_ARGUMENT_INVALID,
            "The selected correction attempt is unavailable. Reinspect it with pinboard_attempt_inspect.",
            None,
        )
    if (
        facts.attempt.subject_revision != attempt.subject_revision
        or facts.attempt.brief_artifact_ref_id != attempt.brief_artifact_ref_id
    ):
        return CorrectionReadFailure(
            DispatchErrorCode.DISPATCH_AUTHORITY_STALE,
            "The attempt or its accepted brief changed. Reinspect the current correction before dispatch.",
            _correction_read_details((), ()),
        )
    receipt = facts.correction_receipt
    if receipt is not None and str(receipt.project_revision) == attempt.subject_revision:
        return None
    event = dispatch_recovery.latest_review_event(store, attempt)
    round_ = dispatch_recovery.classify_review_event(event)
    if (
        receipt is not None
        and isinstance(round_, dispatch_recovery.CurrentReturn)
        and round_.history_id == correction_history_id
    ):
        return None
    route = observe_dispatch_route(store, source_checkout_root, attempt, brief, round_)
    details = _route_failure_details(
        route,
        (
            FailureFact("selected_correction_history_id", correction_history_id),
            FailureFact("selected_correction_project_revision", None if receipt is None else receipt.project_revision),
            FailureFact("current_attempt_subject_revision", attempt.subject_revision),
            FailureFact("current_review_history_id", None if event is None else event.receipt.history_id),
            FailureFact("rebound_since_return", None if event is None else event.rebound_since),
        ),
        ()
        if receipt is None
        else (FailureMismatch("correction_project_revision", attempt.subject_revision, receipt.project_revision),),
    )
    return CorrectionReadFailure(
        DispatchErrorCode.DISPATCH_BRIEF_REVIEW_ARGUMENT_INVALID,
        f"Selected correction history is not the attempt's current correction round. {route.guidance}",
        _correction_read_details(details.observed, details.mismatches),
    )


def _starting_candidate_identity(
    reference: stored_state.ArtifactReference | stored_state.EvidenceArtifactReference,
) -> work_brief_models.PortableArtifactIdentity:
    return work_brief_models.PortableArtifactIdentity(
        "candidate",
        "evidence",
        reference.key,
        reference.revision,
        reference.selector,
        reference.content_sha256,
        reference.size_bytes,
    )


def read_returned_evidence(
    store: WorkStore,
    attempt_id: AttemptId,
    history_id: HistoryId,
) -> ReturnedEvidence | CorrectionReadFailure:
    with store.evidence_snapshot() as snapshot:
        return read_selected_returned_evidence(snapshot, attempt_id, history_id)


def read_selected_returned_evidence(
    store: EvidenceSelectionSnapshot,
    attempt_id: AttemptId,
    history_id: HistoryId,
) -> ReturnedEvidence | CorrectionReadFailure:
    """Verify the selected original receipt and submission snapshot; no current authority or effects."""
    facts = store.read_returned_candidate_context(attempt_id, history_id)
    context = None if facts is None else facts.returned_candidate_snapshot
    receipt = None if facts is None else facts.correction_receipt
    if context is None or receipt is None:
        return CorrectionReadFailure(
            DispatchErrorCode.DISPATCH_BRIEF_REVIEW_STALE,
            "Selected return or its accepted submission snapshot is unavailable for this attempt. "
            "Read pinboard_item_status operation 'item' for the exact review event. Use pinboard_return_context "
            "selection.kind 'current-candidate' for a current return or 'historical' after rebind.",
            _correction_read_details((FailureFact("selected_return_history_id", history_id),), ()),
        )
    decoded = checkpoint_packages.decode_correction_receipt(receipt, attempt_id)
    if isinstance(decoded, DecisionFailure):
        # The correction outcome decoder records no failure details.
        return CorrectionReadFailure(DispatchErrorCode.DISPATCH_BRIEF_REVIEW_ARGUMENT_INVALID, decoded.message, None)
    outcome = decoded.outcome
    if outcome.evidence is None:
        return CorrectionReadFailure(
            DispatchErrorCode.DISPATCH_BRIEF_REVIEW_ARGUMENT_INVALID, "Canonical return reason is unavailable.", None
        )
    try:
        verified = candidate_snapshots.verify_candidate_snapshot_context(
            context, outcome.candidate, store.read(context.reference)
        )
    except ArtifactPurgedError as error:
        return CorrectionReadFailure(
            DispatchErrorCode.ARTIFACT_PURGED,
            f"{error} Its bytes are permanently unavailable.",
            CorrectionReadDetails(
                (
                    FailureFact("selected_return_history_id", history_id),
                    FailureFact("artifact_selector", context.reference.selector),
                ),
                (),
                RetryDisposition.DO_NOT_RETRY,
            ),
        )
    except (ArtifactError, msgspec.DecodeError, ValueError) as error:
        return CorrectionReadFailure(
            DispatchErrorCode.DISPATCH_BRIEF_REVIEW_INVALID,
            f"Selected return {history_id} has invalid accepted snapshot evidence: {error}. "
            "Report this selected evidence defect; do not reconstruct or overwrite historical bytes.",
            _correction_read_details((), ()),
        )
    reference = verified.reference
    identity = _starting_candidate_identity(reference)
    return ReturnedEvidence(
        receipt,
        decoded.input_schema,
        identity,
        verified,
        outcome.evidence,
        decoded.consolidation_decision,
    )


def _match_returned_evidence(
    evidence: ReturnedEvidence,
    identity: work_brief_models.PortableArtifactIdentity,
    reason: str,
    route: Callable[[], dispatch_recovery.DispatchRoute],
) -> CorrectionReadFailure | None:
    correction_history_id = evidence.receipt.history_id
    if identity == evidence.identity and reason == evidence.reason:
        return None
    retry = route()
    recovery = retry.guidance
    checkout_mismatches = retry.mismatches if isinstance(retry, dispatch_recovery.DispatchPrerequisite) else ()
    if identity != evidence.identity:
        return CorrectionReadFailure(
            DispatchErrorCode.DISPATCH_BRIEF_REVIEW_STALE,
            "Returned snapshot does not match its exact accepted submission artifact identity. "
            f"{dispatch_recovery.HISTORICAL_RETURN} {recovery}",
            _correction_read_details(
                (FailureFact("selected_return_history_id", correction_history_id),),
                tuple(
                    mismatch
                    for mismatch in (
                        FailureMismatch("snapshot_selector", evidence.identity.selector, identity.selector),
                        FailureMismatch("snapshot_sha256", evidence.identity.content_sha256, identity.content_sha256),
                        FailureMismatch("snapshot_size_bytes", evidence.identity.size_bytes, identity.size_bytes),
                        FailureMismatch("snapshot_key", evidence.identity.key, identity.key),
                        FailureMismatch("snapshot_revision", evidence.identity.revision, identity.revision),
                    )
                    if mismatch.expected != mismatch.observed
                )
                + checkout_mismatches,
            ),
        )
    if reason != evidence.reason:
        if reason.replace(r"\r", "\r").replace(r"\n", "\n") == evidence.reason.replace(r"\r", "\r").replace(
            r"\n", "\n"
        ):
            return CorrectionReadFailure(
                DispatchErrorCode.DISPATCH_BRIEF_REVIEW_STALE,
                "Source review does not identify the canonical return reason: the supplied correction_input.reason "
                "and the canonical return reason differ only by literal '\\n' or '\\r' escape sequences versus "
                "actual line breaks. Copy correction_reason verbatim from pinboard_return_context with "
                f"selection.kind 'historical'. {recovery}",
                _correction_read_details(
                    (
                        FailureFact("correction_reason_difference", "escaped-versus-actual-line-breaks"),
                        FailureFact("canonical_reason_source_tool", "pinboard_return_context"),
                        FailureFact("canonical_reason_source_selection", "historical"),
                    ),
                    (FailureMismatch("correction_reason", evidence.reason, reason), *checkout_mismatches),
                ),
            )
        return CorrectionReadFailure(
            DispatchErrorCode.DISPATCH_BRIEF_REVIEW_STALE,
            "Source review does not identify the canonical return reason. Copy correction_reason verbatim from "
            f"pinboard_return_context with selection.kind 'historical'. {recovery}",
            _correction_read_details(
                (FailureFact("selected_return_history_id", correction_history_id),),
                (FailureMismatch("correction_reason", evidence.reason, reason), *checkout_mismatches),
            ),
        )
    return None


def _observe_returned(
    checkout: Path, brief: work_brief_models.WorkBrief, returned: ReturnedEvidence
) -> CorrectionCheckoutWitness:
    observation = dispatch_recovery.observe_returned_checkout(checkout, brief, returned.snapshot)
    if isinstance(observation, dispatch_recovery.ReturnedCheckoutDrift):
        return UnverifiedCheckoutDrift(returned.evidence, returned.consolidation_decision, observation)
    return VerifiedReturnedCandidate(returned.evidence, returned.consolidation_decision, observation)


def _correction_route(
    brief: work_brief_models.WorkBrief, observation: dispatch_recovery.ReturnedCheckout
) -> dispatch_recovery.DispatchRoute:
    checkpoint = dispatch_recovery.cross_boundary_checkpoint(brief.checkpoint)
    return dispatch_recovery.select_dispatch_route(checkpoint, dispatch_recovery.CorrectionDispatch(observation))


def _exact_correction_failure(
    brief: work_brief_models.WorkBrief, drift: dispatch_recovery.ReturnedCheckoutDrift
) -> CorrectionReadFailure:
    route = dispatch_recovery.exact_correction_refusal_route(brief.checkpoint, drift)
    observed = route.observed if isinstance(route, dispatch_recovery.DispatchPrerequisite) else ()
    return CorrectionReadFailure(
        DispatchErrorCode.DISPATCH_BRIEF_REVIEW_STALE,
        "Correction review does not identify the exact returned candidate, reason and starting checkout. "
        + route.guidance,
        _correction_read_details(observed, drift.mismatches),
    )


def _read_correction_snapshot(
    store: EvidenceSelectionSnapshot,
    source_checkout_root: Path,
    brief: work_brief_models.WorkBrief,
    correction_history_id: HistoryId,
    identity: work_brief_models.PortableArtifactIdentity,
    reason: str,
) -> DispatchResult[VerifiedReturnedCandidate]:
    """Verify the caller's selected return and exact tracked snapshot before source review."""
    returned = read_selected_returned_evidence(store, AttemptId(brief.attempt_id), correction_history_id)
    if isinstance(returned, CorrectionReadFailure):
        return returned.dispatch_failure()
    checkout = _observe_returned(source_checkout_root, brief, returned)
    if (
        failure := _match_returned_evidence(
            returned, identity, reason, lambda: _correction_route(brief, checkout.observation)
        )
    ) is not None:
        return failure.dispatch_failure()
    if isinstance(checkout, UnverifiedCheckoutDrift):
        return _exact_correction_failure(brief, checkout.observation).dispatch_failure()
    return checkout


def _read_correction_start(
    store: EvidenceSelectionSnapshot,
    source_checkout_root: Path,
    brief: work_brief_models.WorkBrief,
    choice: CorrectionPreparation,
) -> DispatchResult[CorrectionCheckoutWitness]:
    match choice:
        case CorrectionDispatch():
            return _read_correction_snapshot(
                store,
                source_checkout_root,
                brief,
                choice.correction_history_id,
                choice.review.starting_candidate,
                choice.review.correction_input.reason,
            )
        case CurrentCandidateCorrectionDispatch(binding=binding):
            returned = read_selected_returned_evidence(store, AttemptId(brief.attempt_id), choice.correction_history_id)
            if isinstance(returned, CorrectionReadFailure):
                return returned.dispatch_failure()
            if (
                failure := _match_returned_evidence(
                    returned,
                    choice.review.starting_candidate,
                    choice.review.correction_input.reason,
                    lambda: _correction_route(
                        brief,
                        dispatch_recovery.observe_returned_checkout(source_checkout_root, brief, returned.snapshot),
                    ),
                )
            ) is not None:
                return failure.dispatch_failure()
            checked = _read_current_correction_binding(source_checkout_root, brief, returned.snapshot, binding)
            if isinstance(checked, CorrectionReadFailure):
                return checked.dispatch_failure()
            return _observe_returned(source_checkout_root, brief, returned)
        case _ as unreachable:
            assert_never(unreachable)


@dataclass(frozen=True, slots=True)
class _PublishedCorrectionReview:
    reference: stored_state.EvidenceArtifactReference


@dataclass(frozen=True, slots=True)
class _PublishedCorrectionPrompt:
    accepted_brief_bytes: bytes
    action: decision_models.DispatchAction


def _recheck_prompt_authority(
    selected: EvidenceSelectionFacts,
    action: decision_models.DispatchAction,
    surfaces: tuple[PublicationSurface, ...],
    scope: AggregateViewScope,
    selectors: tuple[FailureFact, ...],
) -> DispatchFailure | None:
    try:
        failure = recheck_dispatch_authority(selected, action, surfaces, scope, datetime.now(UTC))
    except WorkStoreError as error:
        if error.invariant_violation or not surfaces:
            raise
        return _after_infrastructure_failure(
            DispatchErrorCode.DISPATCH_AUTHORITY_RECHECK_FAILED, error, surfaces, scope, selectors
        )
    if failure is None:
        return None
    mapped = _dispatch_failure(failure)
    return _after_publication_failure(mapped.code, mapped.message, surfaces, scope, mapped.details, selectors)


def _recheck_published_correction(
    store: WorkStore,
    source_checkout_root: Path,
    attempt: query_models.NonterminalAttemptContextFacts,
    brief: work_brief_models.WorkBrief,
    choice: CorrectionPreparation,
    publication: _PublishedCorrectionReview | _PublishedCorrectionPrompt,
    surfaces: tuple[PublicationSurface, ...],
    scope: AggregateViewScope,
    selectors: tuple[FailureFact, ...],
) -> DispatchResult[CorrectionCheckoutWitness]:
    try:
        with store.evidence_snapshot() as selected:
            match publication:
                case _PublishedCorrectionReview(reference=reference):
                    assert selected.read(reference) == _correction_review_bytes(choice)
                case _PublishedCorrectionPrompt(accepted_brief_bytes=original, action=action):
                    if (failure := _recheck_prompt_authority(selected, action, surfaces, scope, selectors)) is not None:
                        return failure
                    try:
                        current_brief = selected.read(attempt.brief_reference)
                    except (ArtifactError, WorkStoreError) as error:
                        return _after_publication_failure(
                            DispatchErrorCode.DISPATCH_REVIEW_READ_FAILED,
                            str(error),
                            surfaces,
                            scope,
                            _fresh_review_details((), ()),
                            selectors,
                        )
                    if current_brief != original:
                        return _after_publication_failure(
                            DispatchErrorCode.DISPATCH_AUTHORITY_STALE,
                            "Correction brief changed during prompt publication. Inspect the committed evidence before continuing.",
                            surfaces,
                            scope,
                            _fresh_review_details((), ()),
                            selectors,
                        )
                case _ as unreachable:
                    assert_never(unreachable)
            history = _validate_correction_history(
                selected, source_checkout_root, attempt, brief, choice.correction_history_id
            )
            checked = (
                _read_correction_start(selected, source_checkout_root, brief, choice)
                if history is None
                else history.dispatch_failure()
            )
    except (ArtifactError, WorkStoreError) as error:
        if not surfaces or (
            error.invariant_violation
            if isinstance(error, WorkStoreError)
            else error.code == ArtifactErrorCode.STORAGE_INVARIANT_VIOLATION
        ):
            raise
        return _after_infrastructure_failure(
            DispatchErrorCode.DISPATCH_REVIEW_READ_FAILED, error, surfaces, scope, selectors
        )
    if isinstance(checked, DispatchFailure):
        return _after_publication_failure(checked.code, checked.message, surfaces, scope, checked.details, selectors)
    return checked


def _read_current_correction_binding(
    source_checkout_root: Path,
    brief: work_brief_models.WorkBrief,
    snapshot: candidate_snapshots.CandidateSnapshot,
    assessed: work_brief_models.CorrectionCandidateBinding | None,
) -> work_brief_models.CorrectionCandidateBinding | CorrectionReadFailure:
    observed = dispatch_recovery.observe_current_correction_candidate(source_checkout_root, brief, snapshot, assessed)
    match observed:
        case work_brief_models.CorrectionCandidateBinding():
            return observed
        case dispatch_recovery.UnbindableCorrectionPaths():
            prerequisite = dispatch_recovery.omission_binding_prerequisite(observed)
            return CorrectionReadFailure(
                DispatchErrorCode.DISPATCH_CHECKOUT_MISMATCH,
                prerequisite.guidance,
                _correction_read_details(prerequisite.observed, prerequisite.mismatches),
            )
        case dispatch_recovery.ReturnedCheckoutDrift():
            message = (
                "The current correction requires the returned Git lineage. "
                if assessed is None
                else "Current correction assessment no longer matches its candidate, omitted path names or returned Git lineage. "
            )
            return CorrectionReadFailure(
                DispatchErrorCode.DISPATCH_BRIEF_REVIEW_STALE,
                message + _correction_route(brief, observed).guidance,
                _correction_read_details((), observed.mismatches),
            )
        case _ as unreachable:
            assert_never(unreachable)


def _correction_review_bytes(choice: CorrectionPreparation) -> bytes:
    match choice:
        case CorrectionDispatch():
            return canonical_correction_source_review_bytes(choice.review)
        case CurrentCandidateCorrectionDispatch(binding=binding):
            match choice.review:
                case work_brief_models.CorrectionSourceReview():
                    review = work_brief_models.CurrentCrossBoundaryCorrectionReview(
                        "pinboard-current-correction-source-review/v1", choice.review, binding
                    )
                case work_brief_models.LocalCorrectionSourceReview():
                    review = work_brief_models.CurrentLocalCorrectionReview(
                        "pinboard-current-correction-source-review/v1", choice.review, binding
                    )
                case _ as unreachable:
                    assert_never(unreachable)
            return msgspec.json.encode(review, order="sorted") + b"\n"
        case _ as unreachable:
            assert_never(unreachable)


def _read_current_return(
    store: EvidenceSelectionSnapshot,
    source_checkout_root: Path,
    attempt_id: AttemptId,
    correction_history_id: HistoryId,
) -> (
    tuple[query_models.NonterminalAttemptContextFacts, work_brief_models.WorkBrief, ReturnedEvidence]
    | CorrectionReadFailure
):
    attempt = store.read_attempt_context(attempt_id)
    if not isinstance(attempt, query_models.NonterminalAttemptContextFacts):
        return CorrectionReadFailure(
            DispatchErrorCode.DISPATCH_ATTEMPT_NOT_ACTIVE, "Attempt is unavailable for correction.", None
        )
    if attempt.state != work_models.AttemptState.ACTIVE:
        return CorrectionReadFailure(
            DispatchErrorCode.DISPATCH_ATTEMPT_NOT_ACTIVE, "Attempt is not active for correction.", None
        )
    try:
        brief = decode_canonical_accepted_brief(store.read(attempt.brief_reference))
    except ArtifactError as error:
        return CorrectionReadFailure(DispatchErrorCode.DISPATCH_BRIEF_INVALID, str(error), None)
    if isinstance(brief, work_brief_models.SmallWorkBrief):
        return CorrectionReadFailure(
            DispatchErrorCode.DISPATCH_BRIEF_INVALID,
            f"Attempt '{attempt_id}' has an accepted small brief, so its corrections are made inline with no "
            "correction context or correction dispatch: the owning coordinator acquires attempt authority with its "
            "own identity, makes the correction, resubmits for review, releases and commissions a correction review.",
            None,
        )
    if isinstance(brief, work_brief_models.WorkBriefFailure):
        return CorrectionReadFailure(
            DispatchErrorCode.DISPATCH_BRIEF_INVALID, "Current canonical work brief is unavailable.", None
        )
    if (failure := queries.validate_attempt_brief_identity(attempt, brief)) is not None:
        # The identity check records no failure details.
        return CorrectionReadFailure(DispatchErrorCode.DISPATCH_BRIEF_INVALID, failure.message, None)
    if (
        failure := _validate_correction_history(store, source_checkout_root, attempt, brief, correction_history_id)
    ) is not None:
        return failure
    if (failure := _validate_dispatch_checkout(store, source_checkout_root, brief)) is not None:
        details = failure.details
        return CorrectionReadFailure(
            DispatchErrorCode.DISPATCH_BRIEF_INVALID,
            failure.message,
            None if details is None else _correction_read_details(details.observed, details.mismatches),
        )
    returned = read_selected_returned_evidence(store, attempt_id, correction_history_id)
    if isinstance(returned, CorrectionReadFailure):
        return returned
    return attempt, brief, returned


def read_correction_context(
    store: WorkStore, checkout: Path, attempt_id: AttemptId, history_id: HistoryId
) -> CorrectionContext | CorrectionReadFailure:
    """Read the exact effective source and returned candidate before independent review."""
    with store.evidence_snapshot() as snapshot:
        selected = _read_current_return(snapshot, checkout, attempt_id, history_id)
        if isinstance(selected, CorrectionReadFailure):
            return selected
        attempt, brief, returned = selected
        observed = _observe_returned(checkout, brief, returned)
        if isinstance(observed, UnverifiedCheckoutDrift):
            return _exact_correction_failure(brief, observed.observation)
        return _correction_context(snapshot, checkout, attempt, brief, returned, observed)


def read_current_correction_context(
    store: WorkStore, checkout: Path, attempt_id: AttemptId, history_id: HistoryId
) -> tuple[CorrectionContext, work_brief_models.CorrectionCandidateBinding] | CorrectionReadFailure:
    with store.evidence_snapshot() as snapshot:
        selected = _read_current_return(snapshot, checkout, attempt_id, history_id)
        if isinstance(selected, CorrectionReadFailure):
            return selected
        attempt, brief, returned = selected
        observed = _observe_returned(checkout, brief, returned)
        binding = _read_current_correction_binding(checkout, brief, returned.snapshot, None)
        if isinstance(binding, CorrectionReadFailure):
            return binding
        context = _correction_context(snapshot, checkout, attempt, brief, returned, observed)
        return context if isinstance(context, CorrectionReadFailure) else (context, binding)


def _correction_context(
    store: EvidenceSelectionSnapshot,
    source_checkout_root: Path,
    attempt: query_models.NonterminalAttemptContextFacts,
    brief: work_brief_models.WorkBrief,
    returned: ReturnedEvidence,
    checkout: CorrectionCheckoutWitness,
) -> CorrectionContext | CorrectionReadFailure:
    sources = _observe_correction_sources(source_checkout_root, brief, checkout)
    if isinstance(sources, CorrectionReadFailure):
        return sources
    effective_brief = sources.brief
    if dispatch_recovery.cross_boundary_checkpoint(brief.checkpoint) is None:
        reuse_blockers = ("Local checkpoints use the local correction review.",)
    elif isinstance(checkout, UnverifiedCheckoutDrift):
        reuse_blockers = (_correction_route(brief, checkout.observation).guidance,)
    else:
        ready = _read_reusable_ready_review(
            store,
            attempt,
            brief,
            sources,
            _CorrectionReviewBindingSource(checkout.observation),
        )
        reuse_blockers = (ready.message,) if isinstance(ready, DispatchFailure) else ()
    return CorrectionContext(
        effective_brief,
        returned.receipt,
        returned.input_schema,
        returned.identity,
        returned.reference,
        returned.snapshot,
        returned.reason,
        returned.receipt.history_id,
        not reuse_blockers,
        reuse_blockers,
    )


def _correction_review_subject(
    review: (
        work_brief_models.CorrectionSourceReview
        | work_brief_models.ReusedCoverageCorrectionReview
        | work_brief_models.LocalCorrectionSourceReview
    ),
    snapshot: candidate_snapshots.CandidateSnapshot,
) -> str:
    # Recording/receipt identities are provenance, not new semantic subjects.
    match review:
        case work_brief_models.CorrectionSourceReview(contract_review=contract_review):
            brief_binding = (
                contract_review.accepted_brief_sha256,
                contract_review.checkpoint_sha256,
                contract_review.reviewed_authority_set_sha256,
            )
        case (
            work_brief_models.LocalCorrectionSourceReview(accepted_brief_sha256=accepted_brief_sha256)
            | work_brief_models.ReusedCoverageCorrectionReview(accepted_brief_sha256=accepted_brief_sha256)
        ):
            brief_binding = (accepted_brief_sha256,)
        case _ as unreachable:
            assert_never(unreachable)
    return hashlib.sha256(
        msgspec.json.encode(
            (
                *brief_binding,
                snapshot.attempt_id,
                snapshot.item_id,
                snapshot.candidate,
                snapshot.branch,
                snapshot.preimage_revision,
                snapshot.accepted_base_revision,
                snapshot.diff,
                review.correction_input,
            ),
            order="sorted",
        )
    ).hexdigest()


def _correction_source_unreadable(authority: work_brief_models.ReviewedAuthority, reason: str) -> CorrectionReadFailure:
    return CorrectionReadFailure(
        DispatchErrorCode.DISPATCH_AUTHORITY_UNREADABLE,
        f"Cannot verify reviewed authority '{authority.authority_id}' at '{authority.selector}': {reason}",
        _correction_read_details((FailureFact("authority_selector", authority.selector),), ()),
    )


def _verify_removed_authority(
    source_checkout_root: Path,
    base_revision: str,
    authority: work_brief_models.ReviewedAuthority,
    selector: AuthoritySelector,
) -> CorrectionReadFailure | None:
    """Confirm the tracked candidate itself lost the selection and the accepted base still matches its pin."""
    tracked = observe_tracked_candidate_source(source_checkout_root, base_revision, selector, True)
    if isinstance(tracked, BriefSourceFailure):
        return _correction_source_unreadable(authority, tracked.message)
    if not isinstance(tracked, AbsentBriefSource):
        return _correction_source_unreadable(
            authority,
            "The missing selection is outside the tracked candidate removals. Git's candidate content still has it.",
        )
    base_source = select_base_brief_source(source_checkout_root, base_revision, selector, True)
    if isinstance(base_source, BriefSourceFailure):
        return _correction_source_unreadable(authority, base_source.message)
    base_digest = hashlib.sha256(base_source.content).hexdigest()
    if base_digest != authority.reviewed_sha256:
        return _stale_authority_failure(
            authority.authority_id,
            authority.reviewed_sha256,
            base_digest,
            f"Reviewed authority '{authority.authority_id}' differs from '{authority.selector}' at accepted base "
            f"'{base_revision}'. Inspect the accepted brief and base with pinboard_attempt_inspect.",
        )
    return None


def _observe_correction_sources(
    source_checkout_root: Path,
    brief: work_brief_models.WorkBrief,
    checkout: CorrectionCheckoutWitness,
) -> CorrectionSources | CorrectionReadFailure:
    """Read structural candidate bytes, reserving base-pin credit for verified candidates."""
    checkpoint = dispatch_recovery.cross_boundary_checkpoint(brief.checkpoint)
    if checkpoint is None:
        return CorrectionSources(brief, (), (), ())
    verified = isinstance(checkout, VerifiedReturnedCandidate)
    mismatches: list[FailureMismatch] = []
    base_failures: list[FailureFact] = []
    refreshed: list[work_brief_models.ReviewedAuthority] = []
    removed: list[str] = []
    for authority in checkpoint.reviewed_authorities:
        selector = parse_authority_selector(authority.selector)
        if isinstance(selector, BriefSourceFailure):
            return _correction_source_unreadable(authority, selector.message)
        selected = observe_checkout_brief_source(source_checkout_root, selector, True)
        if isinstance(selected, BriefSourceFailure):
            return _correction_source_unreadable(authority, selected.message)
        if isinstance(selected, AbsentBriefSource):
            if (
                failure := _verify_removed_authority(source_checkout_root, brief.base_revision, authority, selector)
            ) is not None:
                return failure
            removed.append(authority.selector)
            refreshed.append(authority)
        else:
            current_sha256 = hashlib.sha256(selected.content).hexdigest()
            reviewed = authority.reviewed_sha256
            base_source = observe_base_brief_source(source_checkout_root, brief.base_revision, selector, True)
            # A fresh assessment can use candidate bytes even when base proof fails.
            # Only proven structural absence allows those bytes alone to support reuse.
            if isinstance(base_source, BriefSourceFailure):
                base_failures.append(
                    FailureFact(f"reviewed_authorities.{authority.authority_id}.base", base_source.message)
                )
                observed = current_sha256
            elif isinstance(base_source, AbsentBriefSource):
                observed = current_sha256
            else:
                base_digest = hashlib.sha256(base_source.content).hexdigest()
                observed = current_sha256 if not verified and base_digest == reviewed else base_digest
            if observed != reviewed:
                mismatches.append(
                    FailureMismatch(
                        f"reviewed_authorities.{authority.authority_id}.reviewed_sha256", reviewed, observed
                    )
                )
                refreshed.append(msgspec.structs.replace(authority, reviewed_sha256=current_sha256))
            else:
                refreshed.append(authority)
    effective_checkpoint = msgspec.structs.replace(checkpoint, reviewed_authorities=tuple(refreshed))
    return CorrectionSources(
        msgspec.structs.replace(brief, checkpoint=effective_checkpoint),
        tuple(dict.fromkeys(removed)),
        tuple(base_failures),
        tuple(mismatches),
    )


def _read_bound_ready_review(
    store: EvidenceSelectionSnapshot,
    attempt: query_models.NonterminalAttemptContextFacts,
    accepted_brief: work_brief_models.WorkBrief,
) -> DispatchResult[tuple[bytes, work_brief_models.WorkBrief]]:
    binding = attempt.brief_review_binding
    if binding is None:
        return DispatchFailure(
            DispatchErrorCode.DISPATCH_BRIEF_REVIEW_MISSING,
            "The exact ready brief review is absent.",
            None,
        )
    reference = store.read_artifact_reference_by_id(attempt.brief_artifact_ref_id)
    if reference is None:
        return DispatchFailure(
            DispatchErrorCode.DISPATCH_BRIEF_REVIEW_MISSING,
            "The accepted brief artifact is absent.",
            None,
        )
    verified = brief_review_lineage.read_bound_review(store, reference, accepted_brief, binding)
    if not isinstance(verified, brief_review_lineage.VerifiedBoundReview):
        return review_failure(verified)
    return canonical_work_brief_review_bytes(verified.review), verified.reviewed_brief


def _read_reusable_ready_review(
    store: EvidenceSelectionSnapshot,
    attempt: query_models.NonterminalAttemptContextFacts,
    accepted_brief: work_brief_models.WorkBrief,
    sources: CorrectionSources,
    review_source: _CorrectionReviewBindingSource,
) -> DispatchResult[tuple[bytes, work_brief_models.WorkBrief]]:
    if sources.removed_selectors:
        removed = ", ".join(sources.removed_selectors)
        return DispatchFailure(
            DispatchErrorCode.DISPATCH_BRIEF_REVIEW_STALE,
            f"Candidate removed reviewed sources ({removed}). Their accepted-base bytes were verified. "
            "Read pinboard_correction_context and use pinboard_dispatch dispatch.kind 'correction' "
            "with a full cross-boundary review of the removals.",
            _fresh_review_details(
                (FailureFact("removed_authority_selectors", removed), *sources.base_failures), sources.mismatches
            ),
        )
    effective_brief = sources.brief
    if sources.base_failures or sources.mismatches:
        return DispatchFailure(
            DispatchErrorCode.DISPATCH_BRIEF_REVIEW_STALE,
            "Cannot confirm reviewed source pins. Read pinboard_correction_context and use pinboard_dispatch "
            "dispatch.kind 'correction' with a full cross-boundary review.",
            _fresh_review_details(sources.base_failures, sources.mismatches),
        )
    try:
        bound = _read_bound_ready_review(store, attempt, accepted_brief)
    except ArtifactError as error:
        if error.code == ArtifactErrorCode.STORAGE_INVARIANT_VIOLATION:
            raise
        return DispatchFailure(
            DispatchErrorCode.DISPATCH_BRIEF_REVIEW_MISSING,
            f"Accepted ready coverage is unreadable: {error}. Use the full cross-boundary correction review.",
            _fresh_review_details((), ()),
        )
    if isinstance(bound, DispatchFailure):
        return DispatchFailure(
            bound.code,
            f"{bound.message} Use pinboard_correction_context and dispatch.kind 'correction' "
            "with a full cross-boundary review.",
            _fresh_review_details((), ()) if bound.details is None else bound.details,
        )
    ready_bytes, reviewed_brief = bound
    if (
        failure := _validate_accepted_review(effective_brief, reviewed_brief, ready_bytes, review_source, True)
    ) is not None:
        return DispatchFailure(
            failure.code,
            f"Accepted ready coverage is invalid: {failure.message} Use pinboard_correction_context and "
            "dispatch.kind 'correction' with a full cross-boundary review.",
            failure.details,
        )
    return ready_bytes, reviewed_brief


def _recheck_correction_sources(
    source_checkout_root: Path,
    accepted_brief: work_brief_models.WorkBrief,
    expected: CorrectionSources,
    checkout: CorrectionCheckoutWitness,
) -> DispatchFailure | None:
    current = _observe_correction_sources(source_checkout_root, accepted_brief, checkout)
    if isinstance(current, CorrectionReadFailure):
        return current.dispatch_failure()
    if current.removed_selectors != expected.removed_selectors:
        return DispatchFailure(
            DispatchErrorCode.DISPATCH_AUTHORITY_STALE,
            "Tracked removals of reviewed authorities changed during correction dispatch. Inspect the current return "
            "and any published evidence before commissioning another review.",
            _fresh_review_details(
                (),
                (
                    FailureMismatch(
                        "removed_authority_selectors",
                        ", ".join(expected.removed_selectors),
                        ", ".join(current.removed_selectors),
                    ),
                ),
            ),
        )
    if current.base_failures != expected.base_failures:
        return DispatchFailure(
            DispatchErrorCode.DISPATCH_AUTHORITY_STALE,
            "Base source availability changed during correction dispatch. Recheck the accepted base and sources.",
            _fresh_review_details(current.base_failures, current.mismatches),
        )
    for before, after in zip(expected.reviewed_authorities, current.reviewed_authorities, strict=True):
        if before.reviewed_sha256 != after.reviewed_sha256:
            return _stale_authority_failure(
                before.authority_id,
                before.reviewed_sha256,
                after.reviewed_sha256,
                f"Reviewed authority '{before.authority_id}' changed during correction dispatch. "
                "Inspect the current return and any published evidence before commissioning another review.",
            ).dispatch_failure()
    return None


def _validate_supplied_dispatch_review(
    selection: EvidenceSelectionSnapshot,
    brief_ref: stored_state.ArtifactReference,
    brief: work_brief_models.WorkBrief,
    review: work_brief_models.ReadyWorkBriefReview,
    review_source: _ReviewBindingSource,
) -> work_brief_models.WorkBriefFailure | work_brief_models.ReviewEvidenceFailure | None:
    match review_source:
        case (brief_review_lineage.FullReviewScope() | brief_review_lineage.DeltaReviewScope()) as scope:
            pass
        case _CorrectionReviewBindingSource() | _ReplacementReviewBindingSource():
            scope = brief_review_lineage.FullReviewScope()
        case _ as unreachable:
            assert_never(unreachable)
    failure = brief_review_lineage.validate_supplied_review(selection, brief_ref, brief, review, scope)
    if isinstance(failure, brief_review_lineage.ReviewScopeMismatch):
        return work_brief_models.WorkBriefFailure(
            work_brief_models.WorkBriefErrorCode.REVIEW_INVALID,
            dispatch_recovery.initial_review_route(failure.expected).guidance,
        )
    return failure


def _select_supplied_dispatch_review(  # noqa: PLR0912 - exact checkpoint and dispatch-family choices
    selection: EvidenceSelectionSnapshot,
    brief_ref: stored_state.ArtifactReference,
    brief: work_brief_models.WorkBrief,
    choice: ReviewedDispatch | CorrectionDispatch | CurrentCandidateCorrectionDispatch,
    review_source: _ReviewBindingSource,
) -> DispatchResult[PublishSuppliedDispatchReview]:
    match brief.checkpoint:
        case work_brief_models.LocalCheckpoint():
            match choice:
                case (
                    CorrectionDispatch(review=work_brief_models.LocalCorrectionSourceReview() as review)
                    | CurrentCandidateCorrectionDispatch(
                        review=work_brief_models.LocalCorrectionSourceReview() as review
                    )
                ):
                    if (failure := validate_local_correction_source_review(review, brief)) is not None:
                        return _review_validation_failure(failure, review, brief, review_source)
                    return PublishSuppliedDispatchReview(
                        ready_review_key_sha256(brief),
                        canonical_correction_source_review_bytes(review),
                        choice.review_id,
                    )
                case ReviewedDispatch() | CorrectionDispatch() | CurrentCandidateCorrectionDispatch():
                    return DispatchFailure(
                        DispatchErrorCode.DISPATCH_BRIEF_REVIEW_ARGUMENT_INVALID,
                        "Local checkpoints do not publish cross-boundary brief reviews.",
                        None,
                    )
                case _ as unreachable:
                    assert_never(unreachable)
        case work_brief_models.CrossBoundaryCheckpoint() as checkpoint:
            match choice:
                case ReviewedDispatch():
                    review = choice.review
                case CorrectionDispatch(review=work_brief_models.ReusedCoverageCorrectionReview() as reused):
                    if (failure := validate_reused_coverage_correction_review(reused, brief)) is not None:
                        return _review_validation_failure(failure, reused, brief, review_source)
                    return PublishSuppliedDispatchReview(
                        ready_review_key_sha256(brief),
                        canonical_correction_source_review_bytes(reused),
                        choice.review_id,
                    )
                case CorrectionDispatch() | CurrentCandidateCorrectionDispatch():
                    if not isinstance(choice.review, work_brief_models.CorrectionSourceReview):
                        return DispatchFailure(
                            DispatchErrorCode.DISPATCH_BRIEF_REVIEW_ARGUMENT_INVALID,
                            "Cross-boundary correction requires a contract review.",
                            None,
                        )
                    review = choice.review.contract_review
                case _ as unreachable:
                    assert_never(unreachable)
            if (
                failure := _validate_supplied_dispatch_review(selection, brief_ref, brief, review, review_source)
            ) is not None:
                return _review_validation_failure(
                    failure, _CrossBoundaryReviewBinding(review, checkpoint), brief, review_source
                )
            candidate = (
                canonical_correction_source_review_bytes(choice.review)
                if isinstance(choice, (CorrectionDispatch, CurrentCandidateCorrectionDispatch))
                else canonical_work_brief_review_bytes(review)
            )
            return PublishSuppliedDispatchReview(ready_review_key_sha256(brief), candidate, choice.review_id)
        case _ as unreachable:
            assert_never(unreachable)


def _validate_accepted_review(
    brief: work_brief_models.WorkBrief,
    reviewed_brief: work_brief_models.WorkBrief,
    accepted_review: bytes | None,
    binding_source: _ReviewBindingSource,
    requires_brief_review: bool,
) -> DispatchFailure | None:
    if not requires_brief_review and accepted_review is None:
        return None
    match brief.checkpoint:
        case work_brief_models.LocalCheckpoint():
            if accepted_review is not None:
                return DispatchFailure(
                    DispatchErrorCode.DISPATCH_BRIEF_REVIEW_ARGUMENT_INVALID,
                    "Local checkpoints do not use cross-boundary brief reviews.",
                    None,
                )
        case work_brief_models.CrossBoundaryCheckpoint() as checkpoint:
            if accepted_review is None:
                return DispatchFailure(
                    DispatchErrorCode.DISPATCH_BRIEF_REVIEW_MISSING,
                    "The exact ready brief review is absent.",
                    None,
                )
            review = decode_canonical_work_brief_review(accepted_review)
            if isinstance(review, work_brief_models.WorkBriefFailure):
                return review_failure(review)
            failure = brief_review_lineage.validate_review_readback(review, brief, reviewed_brief)
            if failure is not None:
                return _review_validation_failure(
                    failure, _CrossBoundaryReviewBinding(review, checkpoint), brief, binding_source
                )
        case _ as unreachable:
            assert_never(unreachable)
    return None


def _render_dispatch_prompt(
    brief: work_brief_models.WorkBrief,
    reviewed_brief: work_brief_models.WorkBrief,
    accepted_brief_bytes: bytes,
    work_root: Path,
    attempt_path: Path,
    checkpoint: str,
    environment: DispatchEnvironment,
    accepted_review: bytes | None,
    supplied_prompt: bytes | None,
    choice: DispatchPreparationChoice,
    requires_brief_review: bool,
    current_amendments: tuple[stored_state.StoredAttemptAmendment, ...],
    diff_shape_summary: diff_shape.DiffShapeSummary | None,
    native_correction_snapshot: Path | None,
    consolidation_decision: work_models.ReturnConsolidationDecision | None,
    early: work_models.ObservedEarlyContinuation | None,
    review_source: _ReviewBindingSource,
) -> DispatchResult[str]:
    if (
        failure := _validate_accepted_review(
            brief, reviewed_brief, accepted_review, review_source, requires_brief_review
        )
    ) is not None:
        return failure
    correction: dispatch_prompts.CorrectionPromptContext | None = None
    if isinstance(choice, (CorrectionDispatch, CurrentCandidateCorrectionDispatch)):
        assert native_correction_snapshot is not None
        correction = dispatch_prompts.CorrectionPromptContext(
            choice.correction_history_id,
            native_correction_snapshot,
            choice.review.starting_candidate,
            choice.review.correction_input.reason,
            choice.binding if isinstance(choice, CurrentCandidateCorrectionDispatch) else None,
            diff_shape_summary,
            consolidation_decision,
        )
    prompt = dispatch_prompts.canonical_prompt(
        work_root,
        attempt_path,
        accepted_brief_bytes,
        brief,
        checkpoint,
        environment,
        current_amendments,
        correction,
        early,
    )
    if supplied_prompt is not None and supplied_prompt != prompt.encode():
        return DispatchFailure(
            DispatchErrorCode.DISPATCH_PROMPT_NOT_CANONICAL,
            "The launch adds or changes instructions outside the canonical attempt brief; render and use the exact prompt.",
            None,
        )
    return prompt


def prepare_dispatch(  # noqa: C901, PLR0912, PLR0915 - one ordered selection, review, source, and authority recheck
    store: WorkStore,
    artifacts: DispatchArtifactPort,
    source_checkout_root: Path,
    action: decision_models.Action,
    checkpoint: str,
    environment: DispatchEnvironment,
    supplied_prompt: bytes | None,
    choice: DispatchPreparationChoice,
) -> DispatchResult[PublishedAgentPrompt] | ArtifactAcceptanceFailure:
    with store.evidence_snapshot() as selection:
        selected_dispatch = select_dispatch(selection, action, datetime.now(UTC))
        if isinstance(selected_dispatch, ApplicationDispatchFailure):
            return _dispatch_failure(selected_dispatch)
        attempt = selected_dispatch.attempt
        if attempt.work_item.route_facts is None:
            return DispatchFailure(
                DispatchErrorCode.DISPATCH_BRIEF_INVALID,
                "The current item has no recorded route facts. Read its current definition and submit the complete explicit classification through revise-item before dispatch; then rebind the stale accepted brief.",
                None,
            )
        accepted_brief_reference = selected_dispatch.brief_reference
        accepted_brief_bytes = selection.read(accepted_brief_reference)
        decoded_brief = decode_canonical_accepted_brief(accepted_brief_bytes)
        if isinstance(decoded_brief, work_brief_models.SmallWorkBrief):
            return DispatchFailure(
                DispatchErrorCode.DISPATCH_BRIEF_INVALID,
                f"Attempt '{attempt.attempt_id}' has an accepted small brief, which is delivered inline by its owning "
                "coordinator rather than dispatched. Acquire attempt authority with your own identity, make the edit, "
                "run the brief's check, write result.md, submit for review and release; then commission one independent "
                "candidate review. Corrections are made inline the same way.",
                None,
            )
        if (
            isinstance(choice, ReviewedDispatch)
            and isinstance(decoded_brief, work_brief_models.WorkBrief)
            and (
                return_failure := _validate_initial_review_return(
                    selection, source_checkout_root, attempt, decoded_brief, choice.review
                )
            )
            is not None
        ):
            return return_failure
        if isinstance(
            accepted_brief_path := project_native_prerequisite(
                artifacts.work_root, accepted_brief_reference.selector, accepted_brief_bytes
            ),
            DecisionFailure,
        ):
            return DispatchFailure(
                DispatchErrorCode.DISPATCH_ACTION_UNAVAILABLE, accepted_brief_path.message, accepted_brief_path.details
            )
        early = selection.read_early_continuation(
            attempt.attempt_id, attempt.brief_artifact_ref_id, attempt.base_revision, snapshot_ref_id=None
        )
        if early is not None:
            branch, head = root.observe_candidate_checkout_identity(source_checkout_root)
            if (
                problem := _bound_checkout_problem(
                    source_checkout_root, attempt.branch, branch, head, early.landing.followup_preimage
                )
            ) is not None:
                return DispatchFailure(
                    DispatchErrorCode.DISPATCH_BRANCH_MISMATCH,
                    "Dispatch requires the bound follow-up branch descending from its selected followup_preimage. "
                    + problem.guidance,
                    _route_failure_details(problem, (), ()),
                )
        validated_brief = _read_dispatch_brief(
            accepted_brief_bytes,
            str(selected_dispatch.attempt.attempt_id),
            selected_dispatch.attempt.branch,
            selected_dispatch.attempt.base_revision,
            source_checkout_root,
            checkpoint,
            environment,
            str(selected_dispatch.attempt.work_item_id),
            selected_dispatch.attempt.accepted_scope_revision,
            selected_dispatch.attempt.accepted_scope_digest,
            validate_original_authorities=not isinstance(
                choice, (CorrectionDispatch, CurrentCandidateCorrectionDispatch)
            ),
            trusted_base_commit=None if early is None else early.trusted_base_commit,
        )
        if isinstance(validated_brief, DispatchFailure):
            return validated_brief
        if (failure := _validate_dispatch_checkout(selection, source_checkout_root, validated_brief)) is not None:
            return failure
        readiness = dispatch_recovery.brief_review_readiness(
            attempt, dispatch_recovery.cross_boundary_checkpoint(validated_brief.checkpoint)
        )
        requires_brief_review = dispatch_recovery.brief_review_required(readiness)
        reusable_ready_bytes: bytes | None = None
        accepted_source_brief = validated_brief
        correction_sources: CorrectionSources | None = None
        correction_subject: str | None = None
        native_correction_snapshot: Path | None = None
        review_source: _ReviewBindingSource = brief_review_lineage.FullReviewScope()
        if isinstance(choice, ReviewedDispatch):
            review_source = dispatch_recovery.initial_review_scope(selection, attempt, validated_brief)
        if isinstance(choice, (CorrectionDispatch, CurrentCandidateCorrectionDispatch)):
            if (
                failure := _validate_correction_history(
                    selection, source_checkout_root, attempt, accepted_source_brief, choice.correction_history_id
                )
            ) is not None:
                return failure.dispatch_failure()
            starting_checkout = _read_correction_start(selection, source_checkout_root, accepted_source_brief, choice)
            if isinstance(starting_checkout, DispatchFailure):
                return starting_checkout
            review_source = _CorrectionReviewBindingSource(starting_checkout.observation)
            observed = _observe_correction_sources(source_checkout_root, accepted_source_brief, starting_checkout)
            if isinstance(observed, CorrectionReadFailure):
                return observed.dispatch_failure()
            correction_sources = observed
            validated_brief = observed.brief
            reusable_reviewed_brief: work_brief_models.WorkBrief = validated_brief
            if isinstance(choice.review, work_brief_models.ReusedCoverageCorrectionReview):
                reusable = _read_reusable_ready_review(
                    selection, attempt, accepted_source_brief, observed, review_source
                )
                if isinstance(reusable, DispatchFailure):
                    return reusable
                reusable_ready_bytes, reusable_reviewed_brief = reusable
            snapshot = starting_checkout.evidence
            correction_subject = _correction_review_subject(choice.review, snapshot.snapshot)
            projected = project_native_snapshot(artifacts.work_root, snapshot)
            if isinstance(projected, DecisionFailure):
                return DispatchFailure(
                    DispatchErrorCode.DISPATCH_ACTION_UNAVAILABLE, projected.message, projected.details
                )
            native_correction_snapshot = projected
            if isinstance(choice, CurrentCandidateCorrectionDispatch):
                correction_subject = hashlib.sha256(
                    msgspec.json.encode((correction_subject, choice.binding))
                ).hexdigest()
        else:
            reusable_reviewed_brief = validated_brief
        review_choice: DispatchReviewChoice | None
        if isinstance(choice, OrdinaryDispatch):
            review_choice = (
                ReuseAcceptedDispatchReview(attempt.brief_artifact_ref_id) if requires_brief_review else None
            )
        else:
            brief_ref = selection.read_artifact_reference_by_id(attempt.brief_artifact_ref_id)
            assert brief_ref is not None
            supplied = _select_supplied_dispatch_review(selection, brief_ref, validated_brief, choice, review_source)
            if isinstance(supplied, DispatchFailure):
                return supplied
            if isinstance(choice, (CorrectionDispatch, CurrentCandidateCorrectionDispatch)):
                assert correction_subject is not None
                supplied = dataclass_replace(
                    supplied, review_key_sha256=correction_subject, candidate=_correction_review_bytes(choice)
                )
            review_choice = supplied
        bound = None
        if isinstance(review_choice, ReuseAcceptedDispatchReview):
            bound = _read_bound_ready_review(selection, attempt, accepted_source_brief)
    accepted_review_bytes: bytes | None = None
    reviewed_brief_for_validation: work_brief_models.WorkBrief = reusable_reviewed_brief
    review_selector_facts: tuple[FailureFact, ...] = ()
    review_publication_surfaces: tuple[PublicationSurface, ...] = ()
    review_scope = AggregateViewScope.BOARD_ONLY
    correction_publication: _PublishedCorrectionReview | None = None
    match review_choice:
        case None:
            pass
        case ReuseAcceptedDispatchReview():
            assert bound is not None
            if isinstance(bound, DispatchFailure):
                if attempt.brief_review_binding is None:
                    with store.evidence_snapshot() as selection:
                        round_ = dispatch_recovery.classify_review_event(
                            dispatch_recovery.latest_review_event(selection, attempt)
                        )
                        route = observe_dispatch_route(
                            selection, source_checkout_root, attempt, accepted_source_brief, round_
                        )
                    return DispatchFailure(
                        bound.code, f"{bound.message} {route.guidance}", _route_failure_details(route, (), ())
                    )
                return bound
            accepted_review_bytes, reviewed_brief_for_validation = bound
        case PublishSuppliedDispatchReview(
            review_key_sha256=review_key_sha256,
            candidate=candidate,
            review_id=review_id,
        ):
            accepted_review = publish_dispatch_review(
                store,
                artifacts,
                attempt.work_item_id,
                attempt.attempt_id,
                review_key_sha256,
                candidate,
                review_id,
                datetime.now(UTC),
            )
            if isinstance(accepted_review, ApplicationDispatchFailure):
                return _dispatch_failure(accepted_review)
            if isinstance(accepted_review, ArtifactAcceptanceFailure):
                return accepted_review
            accepted_review_reference = accepted_review.reference
            review_publication_surfaces = accepted_review.changed_surfaces
            review_scope = accepted_review.aggregate_scope
            review_selector_facts = _published_selector(
                "published_review_selector", accepted_review_reference.selector, review_publication_surfaces
            )
            binding_reference: stored_state.EvidenceArtifactReference | None = None
            if isinstance(choice, ReviewedDispatch):
                binding_reference = accepted_review_reference
            elif isinstance(choice, (CorrectionDispatch, CurrentCandidateCorrectionDispatch)) and isinstance(
                choice.review, work_brief_models.CorrectionSourceReview
            ):
                plain_bytes = canonical_work_brief_review_bytes(choice.review.contract_review)
                assert correction_subject is not None
                try:
                    with store.evidence_snapshot() as selection:
                        plain_key = select_correction_review_binding_key(
                            selection,
                            attempt,
                            ready_review_key_sha256(validated_brief),
                            correction_subject,
                            plain_bytes,
                        )
                    if isinstance(plain_key, ApplicationDispatchFailure):
                        return _after_publication_failure(
                            DispatchErrorCode.DISPATCH_AUTHORITY_STALE,
                            plain_key.message,
                            review_publication_surfaces,
                            review_scope,
                            plain_key.details,
                            review_selector_facts,
                        )
                    plain_publication = (
                        None
                        if plain_key is None
                        else publish_dispatch_review(
                            store,
                            artifacts,
                            attempt.work_item_id,
                            attempt.attempt_id,
                            plain_key,
                            plain_bytes,
                            review_id,
                            datetime.now(UTC),
                        )
                    )
                except (ArtifactError, WorkStoreError) as error:
                    if not review_publication_surfaces or (
                        error.invariant_violation
                        if isinstance(error, WorkStoreError)
                        else error.code == ArtifactErrorCode.STORAGE_INVARIANT_VIOLATION
                    ):
                        raise
                    return _after_infrastructure_failure(
                        DispatchErrorCode.DISPATCH_REVIEW_READ_FAILED,
                        error,
                        review_publication_surfaces,
                        review_scope,
                        review_selector_facts,
                    )
                if isinstance(plain_publication, ApplicationDispatchFailure):
                    failure = _dispatch_failure(plain_publication)
                    return _after_publication_failure(
                        failure.code,
                        failure.message,
                        _merge_changed_surfaces(review_publication_surfaces, _published_surfaces(failure.details)),
                        review_scope,
                        failure.details,
                        review_selector_facts,
                    )
                if isinstance(plain_publication, ArtifactAcceptanceFailure):
                    return (
                        _artifact_failure_after_publication(
                            plain_publication, review_publication_surfaces, review_scope, review_selector_facts
                        )
                        if review_publication_surfaces
                        else plain_publication
                    )
                if plain_publication is not None:
                    review_publication_surfaces = _merge_changed_surfaces(
                        review_publication_surfaces, plain_publication.changed_surfaces
                    )
                    review_scope = _publication_scope(review_scope, plain_publication.aggregate_scope)
                    binding_reference = plain_publication.reference
                    review_selector_facts += _published_selector(
                        "published_ready_review_selector",
                        binding_reference.selector,
                        plain_publication.changed_surfaces,
                    )
            if binding_reference is not None:
                binding_changed = _record_dispatch_review_binding(
                    store,
                    selected_dispatch.action,
                    attempt.brief_artifact_ref_id,
                    binding_reference,
                    review_publication_surfaces,
                    review_scope,
                    review_selector_facts,
                )
                if isinstance(binding_changed, DispatchFailure):
                    return binding_changed
                if binding_changed:
                    review_publication_surfaces = _merge_changed_surfaces(
                        review_publication_surfaces, (ChangedSurface.LEDGER,)
                    )
                    review_selector_facts = (
                        *review_selector_facts,
                        FailureFact("binding_review_selector", binding_reference.selector),
                    )
            if isinstance(choice, (CorrectionDispatch, CurrentCandidateCorrectionDispatch)):
                correction_publication = _PublishedCorrectionReview(accepted_review_reference)
            else:
                try:
                    accepted_review_bytes = artifacts.read(accepted_review_reference)
                except (ArtifactError, WorkStoreError) as error:
                    if not review_publication_surfaces or (
                        error.invariant_violation
                        if isinstance(error, WorkStoreError)
                        else error.code == ArtifactErrorCode.STORAGE_INVARIANT_VIOLATION
                    ):
                        raise
                    return _after_infrastructure_failure(
                        DispatchErrorCode.DISPATCH_REVIEW_READ_FAILED,
                        error,
                        review_publication_surfaces,
                        review_scope,
                        review_selector_facts,
                    )
        case _ as unreachable:
            assert_never(unreachable)
    correction_consolidation: work_models.ReturnConsolidationDecision | None = None
    if isinstance(choice, (CorrectionDispatch, CurrentCandidateCorrectionDispatch)):
        assert correction_publication is not None
        checked_start = _recheck_published_correction(
            store,
            source_checkout_root,
            attempt,
            validated_brief,
            choice,
            correction_publication,
            review_publication_surfaces,
            review_scope,
            review_selector_facts,
        )
        if isinstance(checked_start, DispatchFailure):
            return checked_start
        review_source = _CorrectionReviewBindingSource(checked_start.observation)
        correction_consolidation = checked_start.consolidation_decision
        if isinstance(choice.review, work_brief_models.LocalCorrectionSourceReview):
            if (failure := validate_local_correction_source_review(choice.review, validated_brief)) is not None:
                mapped = (
                    _stale_review_failure(choice.review, validated_brief, review_source)
                    if failure.code == work_brief_models.WorkBriefErrorCode.REVIEW_STALE
                    else review_failure(failure)
                )
                return _after_publication_failure(
                    mapped.code,
                    mapped.message,
                    review_publication_surfaces,
                    review_scope,
                    mapped.details,
                    review_selector_facts,
                )
            accepted_review_bytes = None
        else:
            accepted_review_bytes = (
                reusable_ready_bytes
                if isinstance(choice.review, work_brief_models.ReusedCoverageCorrectionReview)
                else canonical_work_brief_review_bytes(choice.review.contract_review)
            )
            assert accepted_review_bytes is not None
            assert correction_sources is not None
            if (
                failure := _recheck_correction_sources(
                    source_checkout_root, accepted_source_brief, correction_sources, checked_start
                )
            ) is not None:
                return _after_publication_failure(
                    failure.code,
                    failure.message,
                    review_publication_surfaces,
                    review_scope,
                    failure.details,
                    review_selector_facts,
                )
    correction_diff_shape: diff_shape.DiffShapeSummary | None = None
    if isinstance(choice, (CorrectionDispatch, CurrentCandidateCorrectionDispatch)):
        try:
            with store.evidence_snapshot() as snapshot:
                diff_shape_context = snapshot.read_diff_shape_context(
                    selected_dispatch.attempt.attempt_id, choice.correction_history_id
                )
                if diff_shape_context is not None:
                    correction_diff_shape = review_diff_shape.analyze_diff_shape_context(
                        source_checkout_root,
                        snapshot.read,
                        diff_shape_context,
                        projected_return_increment=0,
                    )
        except (ArtifactError, WorkStoreError) as error:
            if not review_publication_surfaces or (
                error.invariant_violation
                if isinstance(error, WorkStoreError)
                else error.code == ArtifactErrorCode.STORAGE_INVARIANT_VIOLATION
            ):
                raise
            return _after_infrastructure_failure(
                DispatchErrorCode.DISPATCH_REVIEW_READ_FAILED,
                error,
                review_publication_surfaces,
                review_scope,
                review_selector_facts,
            )
    rendered_prompt = _render_dispatch_prompt(
        validated_brief,
        reviewed_brief_for_validation,
        accepted_brief_bytes,
        artifacts.work_root,
        accepted_brief_path,
        checkpoint,
        environment,
        accepted_review_bytes,
        supplied_prompt,
        choice,
        requires_brief_review,
        attempt.amendments.current,
        correction_diff_shape,
        native_correction_snapshot,
        correction_consolidation,
        early,
        review_source,
    )
    if isinstance(rendered_prompt, DispatchFailure):
        return _after_publication_failure(
            rendered_prompt.code,
            rendered_prompt.message,
            review_publication_surfaces,
            review_scope,
            rendered_prompt.details,
            review_selector_facts,
        )
    published_prompt = publish_agent_prompt(
        store,
        artifacts,
        subject=WorkerPromptSubject(str(attempt.attempt_id)),
        item_id=attempt.work_item_id,
        prompt=rendered_prompt,
        accepted_at=datetime.now(UTC),
    )
    if isinstance(published_prompt, DecisionFailure):
        return _after_publication_failure(
            DispatchErrorCode.STALE_ACTION,
            published_prompt.message,
            _merge_changed_surfaces(review_publication_surfaces, _published_surfaces(published_prompt.details)),
            review_scope,
            published_prompt.details,
            review_selector_facts,
        )
    if isinstance(published_prompt, ArtifactAcceptanceFailure):
        if not review_publication_surfaces:
            return published_prompt
        return _artifact_failure_after_publication(
            published_prompt, review_publication_surfaces, review_scope, review_selector_facts
        )
    invocation_surfaces = _merge_changed_surfaces(review_publication_surfaces, published_prompt.changed_surfaces)
    invocation_scope = _publication_scope(review_scope, published_prompt.aggregate_scope)
    invocation_selector_facts = review_selector_facts + _published_selector(
        "published_prompt_selector", published_prompt.reference.selector, published_prompt.changed_surfaces
    )
    if isinstance(choice, (CorrectionDispatch, CurrentCandidateCorrectionDispatch)):
        checked_start = _recheck_published_correction(
            store,
            source_checkout_root,
            attempt,
            validated_brief,
            choice,
            _PublishedCorrectionPrompt(accepted_brief_bytes, selected_dispatch.action),
            invocation_surfaces,
            invocation_scope,
            invocation_selector_facts,
        )
        if isinstance(checked_start, DispatchFailure):
            return checked_start
        assert correction_sources is not None
        if (
            failure := _recheck_correction_sources(
                source_checkout_root, accepted_source_brief, correction_sources, checked_start
            )
        ) is not None:
            return _after_publication_failure(
                failure.code,
                failure.message,
                invocation_surfaces,
                invocation_scope,
                failure.details,
                invocation_selector_facts,
            )
    elif (
        failure := _recheck_prompt_authority(
            store, selected_dispatch.action, invocation_surfaces, invocation_scope, invocation_selector_facts
        )
    ) is not None:
        return failure
    return PublishedAgentPrompt(
        str(published_prompt), published_prompt.reference, invocation_surfaces, invocation_scope
    )
