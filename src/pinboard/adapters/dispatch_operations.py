"""Compose dispatch selection, reviewed sources and immutable prompt publication.

Reads only selected checkout and artifact authorities; publication preserves
terminal effects without changing lifecycle, authority or launching an agent.

Its declared exceptions sit at the artifact and SQLite effect boundaries: an artifact or SQLite invariant violation
is corrupt storage and propagates, and an infrastructure error before any publication changed nothing and
propagates; after a publication the error becomes a typed failure that names it.
"""

import hashlib
from dataclasses import dataclass
from dataclasses import replace as dataclass_replace
from datetime import UTC, datetime
from enum import Enum
from functools import partial
from pathlib import Path
from typing import Literal, assert_never, override

import msgspec

from pinboard.adapters import review_operations
from pinboard.adapters.files import root
from pinboard.adapters.files.brief_sources import (
    observe_base_brief_source,
    observe_checkout_brief_source,
    observe_tracked_candidate_source,
    select_base_brief_source,
)
from pinboard.adapters.files.errors import ArtifactError, ArtifactErrorCode
from pinboard.application import (
    action_models,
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
    ArtifactWriteFailure,
    PublicationSurface,
    PublishedArtifactRejected,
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
from pinboard.application.candidate_identity import (
    WorkingTreeCommitRequired,
    WorkingTreeSubmittable,
    candidate_diffs_match,
    working_tree_identity,
    working_tree_submission,
)
from pinboard.application.dispatch import (
    publish_dispatch_review,
    recheck_dispatch_authority,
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
from pinboard.application.ports import WorkStore, WorkStoreError
from pinboard.application.work_brief_views import brief_limits
from pinboard.application.work_briefs import (
    V4_RECOVERY,
    canonical_checkpoint_bytes,
    canonical_correction_source_review_bytes,
    canonical_reviewed_authority_set_bytes,
    canonical_work_brief_bytes,
    canonical_work_brief_review_bytes,
    decode_bound_work_brief_review,
    decode_canonical_accepted_brief,
    decode_canonical_work_brief,
    decode_canonical_work_brief_review,
    ready_review_key_sha256,
    validate_bound_work_brief_review,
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
    DescribedCode,
    EffectDisposition,
    FailureDetails,
    FailureFact,
    FailureMismatch,
    RetryDisposition,
)
from pinboard.domain.identifiers import ArtifactRefId, AttemptId, HistoryId, ReviewId


class DispatchErrorCode(DescribedCode):
    DISPATCH_ACTION_INVALID = (
        "DISPATCH_ACTION_INVALID",
        "The dispatch action receipt failed validation for this operation.",
    )
    DISPATCH_ACTION_UNAVAILABLE = (
        "DISPATCH_ACTION_UNAVAILABLE",
        "The selected dispatch action is not legal for the current attempt.",
    )
    DISPATCH_ATTEMPT_NOT_ACTIVE = (
        "DISPATCH_ATTEMPT_NOT_ACTIVE",
        "The selected attempt is not active for worker dispatch.",
    )
    DISPATCH_AUTHORITY_STALE = (
        "DISPATCH_AUTHORITY_STALE",
        "The dispatch authority no longer matches the current recorded revision.",
    )
    DISPATCH_AUTHORITY_UNREADABLE = (
        "DISPATCH_AUTHORITY_UNREADABLE",
        "The dispatch authority could not be read from its selected source.",
    )
    DISPATCH_BASE_REVISION_MISMATCH = (
        "DISPATCH_BASE_REVISION_MISMATCH",
        "The checkout base revision does not match the recorded attempt or request facts.",
    )
    DISPATCH_BRANCH_MISMATCH = (
        "DISPATCH_BRANCH_MISMATCH",
        "The checkout branch does not match the recorded attempt or request facts.",
    )
    DISPATCH_BRIEF_INVALID = (
        "DISPATCH_BRIEF_INVALID",
        "The accepted dispatch brief failed validation for this operation.",
    )
    DISPATCH_BRIEF_MISSING = ("DISPATCH_BRIEF_MISSING", "The attempt has no accepted brief for worker dispatch.")
    DISPATCH_BRIEF_REVIEW_ARGUMENT_INVALID = (
        "DISPATCH_BRIEF_REVIEW_ARGUMENT_INVALID",
        "The selected correction history or brief-review arguments are invalid for this dispatch.",
    )
    DISPATCH_BRIEF_REVIEW_COLLISION = (
        "DISPATCH_BRIEF_REVIEW_COLLISION",
        "The independent dispatch brief review conflicts with an existing publication.",
    )
    DISPATCH_BRIEF_REVIEW_INVALID = (
        "DISPATCH_BRIEF_REVIEW_INVALID",
        "The independent dispatch brief review failed validation for this operation.",
    )
    DISPATCH_BRIEF_REVIEW_MISSING = (
        "DISPATCH_BRIEF_REVIEW_MISSING",
        "The independent dispatch brief review is required but has no selected record.",
    )
    DISPATCH_BRIEF_REVIEW_NOT_INDEPENDENT = (
        "DISPATCH_BRIEF_REVIEW_NOT_INDEPENDENT",
        "The independent dispatch brief review was not supplied by a separate reviewer.",
    )
    DISPATCH_BRIEF_REVIEW_NOT_READY = (
        "DISPATCH_BRIEF_REVIEW_NOT_READY",
        "The independent dispatch brief review has not satisfied the recorded review prerequisites.",
    )
    DISPATCH_BRIEF_REVIEW_STALE = (
        "DISPATCH_BRIEF_REVIEW_STALE",
        "The independent dispatch brief review no longer matches the current recorded revision.",
    )
    DISPATCH_CHECKOUT_MISSING = (
        "DISPATCH_CHECKOUT_MISSING",
        "The declared worker checkout does not exist at its selected path.",
    )
    DISPATCH_CHECKOUT_MISMATCH = (
        "DISPATCH_CHECKOUT_MISMATCH",
        "The worker checkout does not match the recorded attempt or request facts.",
    )
    DISPATCH_CHECKPOINT_MISSING = (
        "DISPATCH_CHECKPOINT_MISSING",
        "The accepted brief does not contain the requested checkpoint.",
    )
    DISPATCH_PROMPT_NOT_CANONICAL = (
        "DISPATCH_PROMPT_NOT_CANONICAL",
        "The worker prompt does not match the canonical representation.",
    )
    DISPATCH_REVIEW_READ_FAILED = (
        "DISPATCH_REVIEW_READ_FAILED",
        "The selected dispatch brief review could not be read or verified.",
    )
    DISPATCH_PROMPT_PUBLICATION_FAILED = (
        "DISPATCH_PROMPT_PUBLICATION_FAILED",
        "The worker prompt could not be published; inspect changed surfaces before retrying.",
    )
    DISPATCH_AUTHORITY_RECHECK_FAILED = (
        "DISPATCH_AUTHORITY_RECHECK_FAILED",
        "Dispatch authority could not be verified again before prompt publication.",
    )
    DISPATCH_BINDING_FAILED = (
        "DISPATCH_BINDING_FAILED",
        "The selected dispatch review binding could not be written.",
    )
    STALE_ACTION = ("STALE_ACTION", "The selected action receipt no longer matches the current subject revision.")


type DispatchFailureCode = DispatchErrorCode | DecisionFailureCode


@dataclass(frozen=True, slots=True)
class DispatchFailure:
    code: DispatchFailureCode
    message: str
    # Published details mark a failure after publication changed durable surfaces; plain details are unchanged.
    details: FailureDetails | PublishedFailureDetails | None

    @override
    def __str__(self) -> str:
        return f"{self.code.value}: {self.message}"


type DispatchResult[T] = T | DispatchFailure


@dataclass(frozen=True, slots=True)
class CorrectionReadDetails:
    observed: tuple[FailureFact, ...]
    mismatches: tuple[FailureMismatch, ...]
    retry: Literal[RetryDisposition.CORRECT_INPUT]


@dataclass(frozen=True, slots=True)
class CorrectionReadFailure:
    """A failed correction or returned-evidence read; each one asks the caller to correct its selection or binding.

    Dispatch paths that share these reads report the same facts as a ``DispatchFailure``.
    """

    code: DispatchErrorCode
    message: str
    details: CorrectionReadDetails | None

    def dispatch_failure(self) -> DispatchFailure:
        details = self.details
        return DispatchFailure(
            self.code,
            self.message,
            None
            if details is None
            else FailureDetails(
                observed=details.observed,
                mismatches=details.mismatches,
                retry=details.retry,
                effect=EffectDisposition.UNCHANGED,
                changed_surfaces=(),
                alternatives=(),
            ),
        )


def _correction_read_details(
    observed: tuple[FailureFact, ...], mismatches: tuple[FailureMismatch, ...]
) -> CorrectionReadDetails:
    return CorrectionReadDetails(observed, mismatches, RetryDisposition.CORRECT_INPUT)


@dataclass(frozen=True, slots=True)
class ReviewedDispatch:
    review: work_brief_models.WorkBriefReview
    review_id: ReviewId


@dataclass(frozen=True, slots=True)
class OrdinaryDispatch:
    pass


@dataclass(frozen=True, slots=True)
class ReturnedCorrectionStart:
    pass


@dataclass(frozen=True, slots=True)
class ReviewedCurrentCorrectionStart:
    binding: work_brief_models.CorrectionCandidateBinding


@dataclass(frozen=True, slots=True)
class ReturnedEvidence:
    receipt: stored_state.StoredTransitionReceipt
    input_schema: action_models.ReturnReceiptInputSchema
    identity: work_brief_models.PortableArtifactIdentity
    reference: stored_state.EvidenceArtifactReference
    snapshot: candidate_snapshots.CandidateSnapshot
    reason: str
    consolidation_decision: work_models.ReturnConsolidationDecision | None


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
    starting_candidate: work_brief_models.PortableArtifactIdentity
    starting_candidate_reference: stored_state.EvidenceArtifactReference
    starting_snapshot: candidate_snapshots.CandidateSnapshot
    correction_reason: str
    correction_history_id: HistoryId
    reuse_eligible: bool
    reuse_blockers: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class VerifiedReturnedCandidate:
    snapshot: candidate_snapshots.CandidateSnapshot
    consolidation_decision: work_models.ReturnConsolidationDecision | None


@dataclass(frozen=True, slots=True)
class UnverifiedCheckoutDrift:
    snapshot: candidate_snapshots.CandidateSnapshot
    consolidation_decision: work_models.ReturnConsolidationDecision | None
    mismatches: tuple[FailureMismatch, ...]


type CorrectionCheckoutWitness = VerifiedReturnedCandidate | UnverifiedCheckoutDrift


@dataclass(frozen=True, slots=True)
class CorrectionSources:
    brief: work_brief_models.WorkBrief
    removed_selectors: tuple[str, ...]
    base_failures: tuple[FailureFact, ...]
    mismatches: tuple[FailureMismatch, ...]

    @property
    def reviewed_authorities(self) -> tuple[work_brief_models.ReviewedAuthority, ...]:
        match self.brief.checkpoint:
            case work_brief_models.LocalCheckpoint():
                return ()
            case work_brief_models.CrossBoundaryCheckpoint(reviewed_authorities=authorities):
                return authorities
            case _ as unreachable:
                assert_never(unreachable)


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
            ChangedSurface.IMMUTABLE_ARTIFACT,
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
    failure: ArtifactAcceptanceFailure | ArtifactWriteFailure,
    changed_surfaces: tuple[PublicationSurface, ...],
    scope: AggregateViewScope,
    published_selectors: tuple[FailureFact, ...],
) -> ArtifactAcceptanceFailure | ArtifactWriteFailure:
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
    match failure:
        case ArtifactAcceptanceFailure():
            return ArtifactAcceptanceFailure(failure.selector, failure.cause, published)
        case ArtifactWriteFailure():
            return ArtifactWriteFailure(failure.selector, failure.cause, published)
        case _ as unreachable:
            assert_never(unreachable)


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


def _correction_review_binding_key(
    store: WorkStore,
    artifacts: DispatchArtifactPort,
    attempt: query_models.NonterminalAttemptContextFacts,
    brief: work_brief_models.WorkBrief,
    correction_subject: str,
    content: bytes,
) -> str | None:
    """Keep earlier coverage unless the current correction already selected a separate binding."""
    key = ready_review_key_sha256(brief)
    reference = store.read_evidence_reference(f"{attempt.attempt_id}-brief-review-{key}", 1)
    if reference is not None and artifacts.read(reference) != content:
        key = f"{correction_subject}-contract"
        reference = store.read_evidence_reference(f"{attempt.attempt_id}-brief-review-{key}", 1)
    binding = attempt.brief_review_binding
    if binding is None:
        return key
    subject_revision = int(attempt.subject_revision)
    if reference is not None and reference.accepted_revision >= subject_revision:
        return key
    review = store.read_artifact_reference_by_id(binding.review_artifact_ref_id)
    return None if review is not None and review.accepted_revision < subject_revision else key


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


class _ReviewBindingSource(Enum):
    BRIEF_REVIEW_STATUS = "brief-review-status"
    CORRECTION_CONTEXT = "correction-context"


@dataclass(frozen=True, slots=True)
class _CrossBoundaryReviewBinding:
    review: work_brief_models.WorkBriefReview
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
        case _ReviewBindingSource.BRIEF_REVIEW_STATUS:
            source_facts = (
                FailureFact("binding_source_tool", "pinboard_brief_review"),
                FailureFact("binding_source_operation", "status"),
            )
            source_hint = (
                "Read pinboard_brief_review with operation 'status' for the current accepted brief and copy its "
                "digest bindings before retrying."
            )
        case _ReviewBindingSource.CORRECTION_CONTEXT:
            source_facts = (
                FailureFact("binding_source_tool", "pinboard_correction_context"),
                FailureFact("alternate_binding_source_tool", "pinboard_return_context"),
                FailureFact("alternate_binding_source_selection", "current-candidate"),
                FailureFact("effective_brief_digest_field", "effective_brief_sha256"),
            )
            source_hint = (
                "Read pinboard_correction_context or pinboard_return_context (selection kind 'current-candidate') "
                "for this attempt and return round and copy its effective brief digest bindings "
                "(effective_brief_sha256 as accepted_brief_sha256, plus checkpoint_sha256 and "
                "reviewed_authority_set_sha256 when applicable) before retrying."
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


def _correction_diff_shape_lines(summary: diff_shape.DiffShapeSummary | None) -> str:
    if summary is None:
        return "- Diff shape: retouch history unavailable.\n"
    formatted = diff_shape.format_diff_shape_summary(summary)
    if formatted:
        return f"{formatted.lstrip('\n')}\n"
    history_note = (
        ", retouch history unavailable"
        if isinstance(summary.retouch_history, diff_shape.RetouchHistoryUnavailable)
        else ""
    )
    return (
        f"- Diff shape: {summary.changed_file_count} changed files, "
        f"{summary.total_hunks} hunks (+{summary.total_added_lines}/-{summary.total_deleted_lines} lines), "
        f"{summary.correction_return_count} correction returns{history_note}.\n"
    )


def _consolidation_mandate_lines(decision: work_models.ReturnConsolidationDecision | None) -> str:
    if decision is None:
        return ""
    match decision:
        case work_models.ConsolidateSeam(seam=seam, target_owner=target_owner):
            return (
                "- Consolidation decision (consolidate): "
                f"seam={msgspec.json.encode(seam).decode()}, "
                f"target_owner={msgspec.json.encode(target_owner).decode()}\n"
            )
        case work_models.PatchForwardJustified(reason=reason):
            return f"- Consolidation decision (patch-forward): reason={msgspec.json.encode(reason).decode()}\n"
        case _ as unreachable:
            assert_never(unreachable)


def _canonical_prompt(
    work_root: Path,
    attempt_path: Path,
    accepted_brief_bytes: bytes,
    brief: work_brief_models.WorkBrief,
    checkpoint_id: str,
    environment: DispatchEnvironment,
    choice: DispatchPreparationChoice,
    current_amendments: tuple[stored_state.StoredAttemptAmendment, ...],
    diff_shape_summary: diff_shape.DiffShapeSummary | None,
    consolidation_decision: work_models.ReturnConsolidationDecision | None,
) -> str:
    attempt_id = brief.attempt_id
    permissions = ", ".join(sorted(permission.value for permission in environment.permissions)) or "none"
    result_path = work_root / "attempts" / attempt_id / "result.md"
    blocker_path = work_root / "attempts" / attempt_id / "blocker.md"
    brief_sha256 = hashlib.sha256(accepted_brief_bytes).hexdigest()
    brief_text = accepted_brief_bytes.decode()
    correction_context = (
        "Correction context:\n"
        f"- Selected return history ID: {choice.correction_history_id}\n"
        f"- Canonical return reason (JSON string): {msgspec.json.encode(choice.review.correction_input.reason).decode()}\n"
        f"- Read current review evidence before editing: {work_root / 'attempts' / attempt_id / 'review.md'}\n"
        f"{_correction_diff_shape_lines(diff_shape_summary)}"
        f"{_consolidation_mandate_lines(consolidation_decision)}\n"
        if isinstance(choice, (CorrectionDispatch, CurrentCandidateCorrectionDispatch))
        else ""
    )
    if isinstance(choice, CurrentCandidateCorrectionDispatch):
        correction_context += (
            "Independently assessed current starting checkout:\n"
            f"- Canonical current candidate binding (JSON): {msgspec.json.encode(choice.binding, order='sorted').decode()}\n"
            "Begin from this assessed current checkout. The original returned snapshot remains historical evidence; "
            "omitted untracked content remains outside tracked candidate identity.\n\n"
        )
    return (
        "Use the verified launch envelope's one worker startup document for this repository attempt.\n\n"
        f"Attempt: {attempt_id}\n"
        f"Checkpoint: {checkpoint_id}\n"
        f"Canonical brief: {attempt_path}\n"
        f"Canonical brief SHA-256: {brief_sha256}\n"
        f"Canonical brief size: {len(accepted_brief_bytes)} bytes\n\n"
        "The complete accepted brief is included below as direct task content. Together with the attempt's "
        "recorded amendments, it is the semantic execution contract; the path and digest are provenance and "
        "read-back evidence, not another instruction source. Do not restate, narrow, defer, or add acceptance "
        "semantics beyond the accepted brief and its recorded amendments in this launch.\n\n"
        "----- BEGIN CANONICAL PINBOARD BRIEF -----\n"
        f"{brief_text}"
        "----- END CANONICAL PINBOARD BRIEF -----\n\n"
        f"{brief_limits(brief)}\n"
        f"{_amendments_context(current_amendments)}"
        f"{correction_context}"
        "Execution environment declaration:\n"
        f"- Checkout: {environment.checkout}\n"
        f"- Branch: {environment.branch}\n"
        f"- Starting revision: {environment.starting_revision}\n"
        "- Fresh context: required\n"
        f"- Runtime host: {environment.host_id}\n"
        f"- Declared permissions: {permissions}\n\n"
        "Pinboard validates the checkout and branch. The starting revision and permissions are task "
        "declarations for the worker; they neither grant authority nor enforce the environment.\n\n"
        "Worker startup after native launch:\n"
        "1. Worker task identity: use your own trusted post-launch identity from the current runtime adapter. "
        "Do not use a parent/session identity or a pre-launch value.\n"
        "2. Read the verified envelope's one native worker/runtime document before acquisition or implementation; load no additional Pinboard instruction file.\n"
        "3. Read the complete canonical brief, including its bootstrap, before choosing a startup route.\n"
        "4. Acquire your own attempt authority and follow its fresh leased continuation through the exact "
        "interface instructions in the verified native-launch envelope. An explicitly accepted source-development "
        "bootstrap remains available only under that canonical brief; never invent a disconnected-client fallback.\n\n"
        "Attempt evidence locations:\n"
        f"- Result: {result_path}\n"
        f"- Blocker: {blocker_path}\n"
    )


def _amendments_context(current: tuple[stored_state.StoredAttemptAmendment, ...]) -> str:
    """List the amendments current at dispatch and require a fresh read of them before submission."""

    listed = (
        "No amendment approvals are current at dispatch.\n"
        if not current
        else "".join(
            f"- Amendment {value.history_id} ({value.amendment.amendment_class.value}). Change (JSON string): "
            f"{msgspec.json.encode(value.amendment.change).decode()}. Reason (JSON string): "
            f"{msgspec.json.encode(value.amendment.reason).decode()}. Human's exact words (JSON string): "
            f"{msgspec.json.encode(value.amendment.human_decision).decode()}\n"
            for value in current
        )
    )
    return (
        "Recorded amendments current at dispatch:\n"
        f"{listed}"
        "Each recorded amendment is part of the contract within its class and stated change. An in-scope-behavioral "
        "amendment is bounded to the stated behavior change and observable verification check within the attempt's "
        "existing objective, obligations, exclusions, architecture boundary, and wire/persistence contracts; do not "
        "widen beyond them. Before submitting, read the attempt's current amendments from pinboard_attempt_inspect, "
        "because a coordinator may record one after this launch; a direction that is not recorded as an amendment is "
        "not one.\n\n"
    )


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
    if validate_original_authorities and isinstance(brief.checkpoint, work_brief_models.CrossBoundaryCheckpoint):
        failure = validate_reviewed_authority_digests(
            partial(select_base_brief_source, source_checkout_root, attempt_base_revision),
            brief.checkpoint.reviewed_authorities,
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


def _replacement_readiness_context(
    store: WorkStore,
    artifacts: DispatchArtifactPort,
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
    status = store.read_item_status(attempt.work_item_id)
    event = (
        None
        if status is None
        else next((value.review_event for value in status.attempts if value.attempt_id == attempt.attempt_id), None)
    )
    if (
        event is None
        or event.action_kind != decision_models.ActionKind.RETURN_FOR_CORRECTION
        or event.receipt.history_id != history_id
        or not event.rebound_since
    ):
        return DispatchFailure(
            DispatchErrorCode.DISPATCH_BRIEF_REVIEW_ARGUMENT_INVALID,
            "Replacement readiness requires the latest returned round made historical by replacement/rebind. "
            "Inspect the current attempt and select its replacement recovery; ordinary correction needs a current return.",
            _fresh_review_details((FailureFact("selected_return_history_id", history_id),), ()),
        )
    brief = decode_canonical_work_brief(artifacts.read(selected.brief_reference))
    if isinstance(brief, work_brief_models.WorkBriefFailure):
        return DispatchFailure(
            DispatchErrorCode.DISPATCH_BRIEF_INVALID, "Current canonical brief is unavailable.", None
        )
    if (failure := queries.validate_attempt_brief_identity(attempt, brief)) is not None:
        return DispatchFailure(DispatchErrorCode.DISPATCH_BRIEF_INVALID, failure.message, failure.details)
    checkpoint = brief.checkpoint
    if checkpoint.checkpoint_id != checkpoint_id or not isinstance(
        checkpoint, work_brief_models.CrossBoundaryCheckpoint
    ):
        return DispatchFailure(
            DispatchErrorCode.DISPATCH_BRIEF_REVIEW_ARGUMENT_INVALID,
            "Replacement readiness requires the exact current cross-boundary checkpoint.",
            None,
        )
    if (
        failure := validate_executable_work_brief(store, brief, root.classify_checkout(source_checkout_root))
    ) is not None:
        return DispatchFailure(DispatchErrorCode.DISPATCH_BRIEF_INVALID, failure.message, None)
    if (failure := validate_work_brief_review(review.contract_review, brief)) is not None:
        return _review_validation_failure(
            failure,
            _CrossBoundaryReviewBinding(review.contract_review, checkpoint),
            brief,
            _ReviewBindingSource.BRIEF_REVIEW_STATUS,
        )
    returned = _read_matching_returned_evidence(
        store, artifacts, brief, history_id, review.starting_candidate, review.correction_input.reason
    )
    if isinstance(returned, CorrectionReadFailure):
        return returned.dispatch_failure()
    snapshot = returned.snapshot
    if (
        failure := _validate_replacement_candidate(source_checkout_root, brief, snapshot, current_candidate)
    ) is not None:
        return failure
    if (
        failure := _validate_replacement_sources(
            source_checkout_root, brief.base_revision, checkpoint.reviewed_authorities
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
        "Review and bind the exact authorities at that base.",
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
) -> DispatchResult[ReplacementReadiness] | ArtifactAcceptanceFailure | ArtifactWriteFailure:
    """Publish candidate proof then plain readiness; never publish a prompt or change lifecycle/authority."""
    context = _replacement_readiness_context(
        store, artifacts, source_checkout_root, action, checkpoint_id, review, current_candidate, history_id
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
                store, artifacts, AttemptId(brief.attempt_id), key, content, review_id, datetime.now(UTC)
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
            if isinstance(publication, (ArtifactAcceptanceFailure, ArtifactWriteFailure)):
                if not surfaces:
                    return publication
                return _artifact_failure_after_publication(publication, surfaces, scope, selectors)
            surfaces = _merge_changed_surfaces(surfaces, publication.changed_surfaces)
            scope = _publication_scope(scope, publication.aggregate_scope)
            selectors += _published_selector(
                "published_readiness_selector", publication.reference.selector, publication.changed_surfaces
            )
            publications.append(publication.reference)
            if artifacts.read(publication.reference) != content:
                raise AssertionError("Accepted readiness bytes differ from their immutable publication.")
            rechecked = _replacement_readiness_context(
                store, artifacts, source_checkout_root, action, checkpoint_id, review, current_candidate, history_id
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
    store: WorkStore,
    attempt_id: AttemptId,
    subject_revision: str,
    correction_history_id: HistoryId,
) -> CorrectionReadFailure | None:
    facts = store.read_review_job_context(attempt_id, None, correction_history_id, None, None)
    receipt = None if facts is None else facts.correction_receipt
    if receipt is None or facts is None or not isinstance(facts.attempt, query_models.NonterminalAttemptContextFacts):
        return CorrectionReadFailure(
            DispatchErrorCode.DISPATCH_BRIEF_REVIEW_ARGUMENT_INVALID,
            "Selected correction history does not match this attempt's review return.",
            None,
        )
    if str(receipt.project_revision) != subject_revision:
        status = store.read_item_status(facts.attempt.work_item_id)
        current_event = (
            None
            if status is None
            else next((value.review_event for value in status.attempts if value.attempt_id == attempt_id), None)
        )
        if (
            current_event is None
            or current_event.action_kind != decision_models.ActionKind.RETURN_FOR_CORRECTION
            or current_event.receipt.history_id != correction_history_id
            or current_event.rebound_since
        ):
            return CorrectionReadFailure(
                DispatchErrorCode.DISPATCH_BRIEF_REVIEW_ARGUMENT_INVALID,
                "Selected correction history is not the attempt's current correction round.",
                CorrectionReadDetails(
                    observed=(
                        FailureFact("selected_correction_history_id", correction_history_id),
                        FailureFact("selected_correction_project_revision", receipt.project_revision),
                        FailureFact("current_attempt_subject_revision", subject_revision),
                        FailureFact(
                            "current_review_history_id",
                            None if current_event is None else current_event.receipt.history_id,
                        ),
                        FailureFact(
                            "rebound_since_return", None if current_event is None else current_event.rebound_since
                        ),
                    ),
                    mismatches=(
                        FailureMismatch(
                            "correction_project_revision",
                            subject_revision,
                            receipt.project_revision,
                        ),
                    ),
                    retry=RetryDisposition.CORRECT_INPUT,
                ),
            )
    outcome = checkpoint_packages.decode_correction_outcome(receipt, attempt_id)
    if isinstance(outcome, DecisionFailure):
        # The correction outcome decoder records no failure details.
        return CorrectionReadFailure(DispatchErrorCode.DISPATCH_BRIEF_REVIEW_ARGUMENT_INVALID, outcome.message, None)
    return None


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
    artifacts: DispatchArtifactPort,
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
            "Inspect the exact attempt and selected return identity before retrying.",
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
            context, outcome.candidate, artifacts.read(context.reference)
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
        reference,
        verified.snapshot,
        outcome.evidence,
        decoded.consolidation_decision,
    )


def _read_matching_returned_evidence(
    store: WorkStore,
    artifacts: DispatchArtifactPort,
    brief: work_brief_models.WorkBrief,
    correction_history_id: HistoryId,
    identity: work_brief_models.PortableArtifactIdentity,
    reason: str,
) -> ReturnedEvidence | CorrectionReadFailure:
    evidence = read_returned_evidence(store, artifacts, AttemptId(brief.attempt_id), correction_history_id)
    if isinstance(evidence, CorrectionReadFailure):
        return evidence
    if identity != evidence.identity:
        return CorrectionReadFailure(
            DispatchErrorCode.DISPATCH_BRIEF_REVIEW_STALE,
            "Returned snapshot does not match its exact accepted submission artifact identity.",
            _correction_read_details((), ()),
        )
    if reason != evidence.reason:
        if reason.replace(r"\r", "\r").replace(r"\n", "\n") == evidence.reason.replace(r"\r", "\r").replace(
            r"\n", "\n"
        ):
            return CorrectionReadFailure(
                DispatchErrorCode.DISPATCH_BRIEF_REVIEW_STALE,
                "Source review does not identify the canonical return reason: the supplied correction_input.reason "
                "and the canonical return reason differ only by literal '\\n' or '\\r' escape sequences versus "
                "actual line breaks. Copy correction_reason verbatim from pinboard_correction_context or "
                "pinboard_return_context.",
                _correction_read_details(
                    (
                        FailureFact("correction_reason_difference", "escaped-versus-actual-line-breaks"),
                        FailureFact("canonical_reason_source_tool", "pinboard_correction_context"),
                        FailureFact("alternate_canonical_reason_source_tool", "pinboard_return_context"),
                    ),
                    (FailureMismatch("correction_reason", evidence.reason, reason),),
                ),
            )
        return CorrectionReadFailure(
            DispatchErrorCode.DISPATCH_BRIEF_REVIEW_STALE,
            "Source review does not identify the canonical return reason.",
            _correction_read_details((), (FailureMismatch("correction_reason", evidence.reason, reason),)),
        )
    return evidence


def _validate_replacement_candidate(
    source_checkout_root: Path,
    brief: work_brief_models.WorkBrief,
    historical_snapshot: candidate_snapshots.CandidateSnapshot,
    current_candidate: str,
) -> DispatchFailure | None:
    """Recheck the assessed current candidate on the replacement binding without restoring historical code."""
    branch, _ = root.observe_checkout_identity(source_checkout_root)
    mismatches = [FailureMismatch("checkout_branch", brief.branch, branch)]
    if current_candidate.startswith("working-tree-state-sha256:"):
        current = root.read_working_tree_candidate(source_checkout_root)
        mismatches.append(FailureMismatch("current_candidate", current_candidate, current.identity))
        if (stale := _stale_replacement_candidate(mismatches)) is not None:
            return stale
        match working_tree_submission(brief.base_revision, current.preimage_revision, current.diff):
            case WorkingTreeSubmittable():
                return None
            case WorkingTreeCommitRequired() as required:
                return DispatchFailure(
                    DispatchErrorCode.DISPATCH_BRIEF_REVIEW_STALE,
                    f"Replacement readiness cannot certify working-tree candidate {current_candidate}: HEAD "
                    f"{required.head_revision} differs from the replacement brief base "
                    f"{required.accepted_base_revision}, so submit-review would refuse it. Commit the candidate on "
                    "the attempt branch so its HEAD is clean, then obtain a fresh independent assessment of that "
                    "clean HEAD commit identity before a new readiness request.",
                    _fresh_review_details(
                        (FailureFact("current_head_revision", required.head_revision),),
                        (
                            FailureMismatch(
                                "preimage_revision", required.accepted_base_revision, required.head_revision
                            ),
                        ),
                    ),
                )
            case _ as unreachable:
                assert_never(unreachable)
    committed = root.read_current_head_candidate(
        source_checkout_root,
        current_candidate,
        brief.base_revision,
        excluded_untracked_paths=candidate_snapshots.excluded_untracked_paths(historical_snapshot),
    )
    match committed:
        case root.CurrentHeadCandidate():
            pass
        case root.DifferentHeadCandidate():
            mismatches.append(FailureMismatch("current_candidate", current_candidate, committed.current_head))
        case root.DirtyHeadCandidate():
            mismatches.append(FailureMismatch("checkout_state", "clean", "dirty"))
        case _ as unreachable:
            assert_never(unreachable)
    return _stale_replacement_candidate(mismatches)


def _stale_replacement_candidate(mismatches: list[FailureMismatch]) -> DispatchFailure | None:
    """Name every observed binding that differs from the assessed replacement candidate; no effects."""
    changed = tuple(value for value in mismatches if value.expected != value.observed)
    if not changed:
        return None
    return DispatchFailure(
        DispatchErrorCode.DISPATCH_BRIEF_REVIEW_STALE,
        "Replacement review does not identify the exact current candidate on its accepted branch and base. "
        "Use pinboard_candidate_observe for this attempt and independently assess that identity before a fresh readiness request.",
        _fresh_review_details((), changed),
    )


def _read_correction_snapshot(
    store: WorkStore,
    artifacts: DispatchArtifactPort,
    source_checkout_root: Path,
    brief: work_brief_models.WorkBrief,
    correction_history_id: HistoryId,
    identity: work_brief_models.PortableArtifactIdentity,
    reason: str,
) -> DispatchResult[VerifiedReturnedCandidate]:
    """Verify selected historical bytes and require the exact current correction starting checkout; no effects."""
    returned = _read_matching_returned_evidence(store, artifacts, brief, correction_history_id, identity, reason)
    if isinstance(returned, CorrectionReadFailure):
        return returned.dispatch_failure()
    checkout = _verify_returned_checkout(
        source_checkout_root, brief, returned.snapshot, returned.consolidation_decision
    )
    if isinstance(checkout, UnverifiedCheckoutDrift):
        return DispatchFailure(
            DispatchErrorCode.DISPATCH_BRIEF_REVIEW_STALE,
            "Correction review does not identify the exact returned candidate, reason and starting checkout.",
            _fresh_review_details((), checkout.mismatches),
        )
    return checkout


def _verify_returned_checkout(
    source_checkout_root: Path,
    brief: work_brief_models.WorkBrief,
    snapshot: candidate_snapshots.CandidateSnapshot,
    consolidation_decision: work_models.ReturnConsolidationDecision | None,
) -> CorrectionCheckoutWitness:
    """Name every way the snapshot or current checkout differs from the exact returned candidate; no effects."""
    mismatches = tuple(
        value
        for value in (
            FailureMismatch("snapshot_branch", brief.branch, snapshot.branch),
            FailureMismatch("snapshot_base", brief.base_revision, snapshot.accepted_base_revision),
        )
        if value.expected != value.observed
    )
    branch, head = root.observe_checkout_identity(source_checkout_root)
    checkout_mismatches = [FailureMismatch("checkout_branch", snapshot.branch, branch)]
    match snapshot:
        case (
            candidate_snapshots.WorkingTreeCandidateSnapshot()
            | candidate_snapshots.DeclaredWorkingTreeCandidateSnapshot()
        ):
            current = root.read_working_tree_candidate(source_checkout_root)
            checkout_mismatches.extend(
                (
                    FailureMismatch("checkout_preimage", snapshot.preimage_revision, head),
                    FailureMismatch(
                        "checkout_candidate",
                        snapshot.candidate,
                        working_tree_identity(current.preimage_revision, snapshot.diff),
                    ),
                )
            )
            if not candidate_diffs_match(snapshot.diff, current.diff):
                checkout_mismatches.append(
                    FailureMismatch(
                        "checkout_diff",
                        hashlib.sha256(snapshot.diff).hexdigest(),
                        hashlib.sha256(current.diff).hexdigest(),
                    )
                )
        case candidate_snapshots.CommitCandidateSnapshot() | candidate_snapshots.DeclaredCommitCandidateSnapshot():
            committed = root.read_current_head_candidate(
                source_checkout_root,
                snapshot.candidate,
                snapshot.accepted_base_revision,
                excluded_untracked_paths=candidate_snapshots.excluded_untracked_paths(snapshot),
            )
            match committed:
                case root.CurrentHeadCandidate():
                    if not candidate_diffs_match(snapshot.diff, committed.diff):
                        checkout_mismatches.append(
                            FailureMismatch(
                                "checkout_diff",
                                hashlib.sha256(snapshot.diff).hexdigest(),
                                hashlib.sha256(committed.diff).hexdigest(),
                            )
                        )
                case root.DifferentHeadCandidate():
                    checkout_mismatches.append(
                        FailureMismatch("checkout_head", snapshot.candidate, committed.current_head)
                    )
                case root.DirtyHeadCandidate():
                    checkout_mismatches.append(FailureMismatch("checkout_state", "clean", "dirty"))
                case _ as unreachable:
                    assert_never(unreachable)
        case _ as unreachable:
            assert_never(unreachable)
    differences = (*mismatches, *(value for value in checkout_mismatches if value.expected != value.observed))
    if differences:
        return UnverifiedCheckoutDrift(snapshot, consolidation_decision, differences)
    return VerifiedReturnedCandidate(snapshot, consolidation_decision)


def _read_correction_start(
    store: WorkStore,
    artifacts: DispatchArtifactPort,
    source_checkout_root: Path,
    brief: work_brief_models.WorkBrief,
    choice: CorrectionPreparation,
) -> DispatchResult[CorrectionCheckoutWitness]:
    match choice:
        case CorrectionDispatch():
            return _read_correction_snapshot(
                store,
                artifacts,
                source_checkout_root,
                brief,
                choice.correction_history_id,
                choice.review.starting_candidate,
                choice.review.correction_input.reason,
            )
        case CurrentCandidateCorrectionDispatch(binding=binding):
            returned = _read_matching_returned_evidence(
                store,
                artifacts,
                brief,
                choice.correction_history_id,
                choice.review.starting_candidate,
                choice.review.correction_input.reason,
            )
            if isinstance(returned, CorrectionReadFailure):
                return returned.dispatch_failure()
            snapshot = returned.snapshot
            if (
                failure := _validate_current_correction_candidate(source_checkout_root, brief, snapshot, binding)
            ) is not None:
                return failure.dispatch_failure()
            return _verify_returned_checkout(source_checkout_root, brief, snapshot, returned.consolidation_decision)
        case _ as unreachable:
            assert_never(unreachable)


def _recheck_published_correction(
    store: WorkStore,
    artifacts: DispatchArtifactPort,
    source_checkout_root: Path,
    attempt: query_models.NonterminalAttemptContextFacts,
    brief: work_brief_models.WorkBrief,
    choice: CorrectionPreparation,
    surfaces: tuple[PublicationSurface, ...],
    scope: AggregateViewScope,
    selectors: tuple[FailureFact, ...],
) -> DispatchResult[CorrectionCheckoutWitness]:
    try:
        history = _validate_correction_history(
            store, attempt.attempt_id, attempt.subject_revision, choice.correction_history_id
        )
        checked = (
            _read_correction_start(store, artifacts, source_checkout_root, brief, choice)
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


def observe_correction_candidate(
    source_checkout_root: Path,
) -> work_brief_models.CorrectionCandidateBinding | CorrectionReadFailure:
    current = root.read_working_tree_candidate(source_checkout_root)
    omitted_paths = root.read_untracked_paths(source_checkout_root)
    try:
        return msgspec.convert(
            {"candidate": current.identity, "omitted_untracked_paths": omitted_paths},
            type=work_brief_models.CorrectionCandidateBinding,
            strict=True,
        )
    except (msgspec.ValidationError, ValueError) as error:
        return CorrectionReadFailure(
            DispatchErrorCode.DISPATCH_CHECKOUT_MISMATCH,
            f"Omitted checkout path names cannot form a canonical correction binding: {error}. "
            "Use pinboard_candidate_observe with this attempt and the same roots to inspect the exact omitted names before reassessment.",
            _correction_read_details(
                (FailureFact("omitted_untracked_paths", msgspec.json.encode(omitted_paths).decode()),), ()
            ),
        )


def _validate_current_correction_candidate(
    source_checkout_root: Path,
    brief: work_brief_models.WorkBrief,
    snapshot: candidate_snapshots.CandidateSnapshot,
    binding: work_brief_models.CorrectionCandidateBinding,
) -> CorrectionReadFailure | None:
    """Allow reviewed diff/path drift while retaining the returned branch, HEAD and accepted base."""
    branch, head = root.observe_checkout_identity(source_checkout_root)
    current = observe_correction_candidate(source_checkout_root)
    if isinstance(current, CorrectionReadFailure):
        return current
    match snapshot:
        case (
            candidate_snapshots.WorkingTreeCandidateSnapshot()
            | candidate_snapshots.DeclaredWorkingTreeCandidateSnapshot()
        ):
            expected_head = snapshot.preimage_revision
        case candidate_snapshots.CommitCandidateSnapshot() | candidate_snapshots.DeclaredCommitCandidateSnapshot():
            expected_head = snapshot.candidate
        case _ as unreachable:
            assert_never(unreachable)
    mismatches = tuple(
        value
        for value in (
            FailureMismatch("snapshot_branch", brief.branch, snapshot.branch),
            FailureMismatch("snapshot_base", brief.base_revision, snapshot.accepted_base_revision),
            FailureMismatch("checkout_branch", snapshot.branch, branch),
            FailureMismatch("checkout_head", expected_head, head),
            FailureMismatch("current_candidate", binding.candidate, current.candidate),
            FailureMismatch(
                "omitted_untracked_paths",
                msgspec.json.encode(binding.omitted_untracked_paths).decode(),
                msgspec.json.encode(current.omitted_untracked_paths).decode(),
            ),
        )
        if value.expected != value.observed
    )
    if mismatches:
        return CorrectionReadFailure(
            DispatchErrorCode.DISPATCH_BRIEF_REVIEW_STALE,
            "Current correction assessment no longer matches its candidate, omitted path names or returned Git lineage. "
            "Read pinboard_return_context with current-candidate selection and obtain a fresh independent assessment.",
            _correction_read_details((), mismatches),
        )
    return None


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


def read_correction_context(  # noqa: C901, PLR0912 - one read binds current return, brief and accepted snapshot
    store: WorkStore,
    artifacts: DispatchArtifactPort,
    source_checkout_root: Path,
    attempt_id: AttemptId,
    correction_history_id: HistoryId,
    start: ReturnedCorrectionStart | ReviewedCurrentCorrectionStart,
) -> CorrectionContext | CorrectionReadFailure:
    """Read the exact effective source and returned candidate before independent review."""
    facts = store.read_review_job_context(attempt_id, None, correction_history_id, None, None)
    if facts is None or not isinstance(facts.attempt, query_models.NonterminalAttemptContextFacts):
        return CorrectionReadFailure(
            DispatchErrorCode.DISPATCH_ATTEMPT_NOT_ACTIVE, "Attempt is unavailable for correction.", None
        )
    attempt = facts.attempt
    if attempt.state != work_models.AttemptState.ACTIVE:
        return CorrectionReadFailure(
            DispatchErrorCode.DISPATCH_ATTEMPT_NOT_ACTIVE, "Attempt is not active for correction.", None
        )
    if (
        failure := _validate_correction_history(store, attempt_id, attempt.subject_revision, correction_history_id)
    ) is not None:
        return failure
    if facts.returned_candidate_snapshot is None or facts.correction_receipt is None:
        return CorrectionReadFailure(
            DispatchErrorCode.DISPATCH_BRIEF_REVIEW_STALE, "Accepted correction snapshot is unavailable.", None
        )
    outcome = checkpoint_packages.decode_correction_outcome(facts.correction_receipt, attempt_id)
    if isinstance(outcome, DecisionFailure):
        # The correction outcome decoder records no failure details.
        return CorrectionReadFailure(DispatchErrorCode.DISPATCH_BRIEF_REVIEW_ARGUMENT_INVALID, outcome.message, None)
    if outcome.evidence is None:
        return CorrectionReadFailure(
            DispatchErrorCode.DISPATCH_BRIEF_REVIEW_ARGUMENT_INVALID, "Correction reason is unavailable.", None
        )
    try:
        brief = decode_canonical_accepted_brief(artifacts.read(attempt.brief_reference))
    except ArtifactError as error:
        return CorrectionReadFailure(DispatchErrorCode.DISPATCH_BRIEF_INVALID, str(error), None)
    if isinstance(brief, work_brief_models.CompatibilityWorkBriefV4):
        return CorrectionReadFailure(DispatchErrorCode.DISPATCH_BRIEF_INVALID, V4_RECOVERY, None)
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
        failure := validate_executable_work_brief(store, brief, root.classify_checkout(source_checkout_root))
    ) is not None:
        return CorrectionReadFailure(DispatchErrorCode.DISPATCH_BRIEF_INVALID, failure.message, None)
    identity = _starting_candidate_identity(facts.returned_candidate_snapshot.reference)
    returned = _read_matching_returned_evidence(
        store, artifacts, brief, correction_history_id, identity, outcome.evidence
    )
    if isinstance(returned, CorrectionReadFailure):
        return returned
    reference = returned.reference
    snapshot = returned.snapshot
    # Source refresh and snapshot checks read only identity, branch and base, which refresh never changes.
    checkout = _verify_returned_checkout(source_checkout_root, brief, snapshot, returned.consolidation_decision)
    match start:
        case ReturnedCorrectionStart():
            if isinstance(checkout, UnverifiedCheckoutDrift):
                return CorrectionReadFailure(
                    DispatchErrorCode.DISPATCH_BRIEF_REVIEW_STALE,
                    "Correction review does not identify the exact returned candidate, reason and starting checkout.",
                    _correction_read_details((), checkout.mismatches),
                )
        case ReviewedCurrentCorrectionStart(binding=binding):
            if (
                failure := _validate_current_correction_candidate(source_checkout_root, brief, snapshot, binding)
            ) is not None:
                return failure
        case _ as unreachable:
            assert_never(unreachable)
    sources = _observe_correction_sources(source_checkout_root, brief, checkout)
    if isinstance(sources, CorrectionReadFailure):
        return sources
    effective_brief = sources.brief
    if isinstance(brief.checkpoint, work_brief_models.CrossBoundaryCheckpoint):
        ready = _read_reusable_ready_review(store, artifacts, attempt, brief, sources)
        reuse_blockers = (ready.message,) if isinstance(ready, DispatchFailure) else ()
    else:
        reuse_blockers = ("Local checkpoints use the local correction review.",)
    return CorrectionContext(
        effective_brief,
        identity,
        reference,
        snapshot,
        outcome.evidence,
        correction_history_id,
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
    checkpoint = brief.checkpoint
    if isinstance(checkpoint, work_brief_models.LocalCheckpoint):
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
    store: WorkStore,
    artifacts: DispatchArtifactPort,
    attempt: query_models.NonterminalAttemptContextFacts,
    accepted_brief: work_brief_models.WorkBrief,
) -> DispatchResult[tuple[bytes, work_brief_models.WorkBrief | work_brief_models.CompatibilityWorkBriefV4]]:
    binding = attempt.brief_review_binding
    if binding is None:
        return DispatchFailure(
            DispatchErrorCode.DISPATCH_BRIEF_REVIEW_MISSING,
            "The exact ready brief review is absent.",
            None,
        )
    reference = store.read_artifact_reference_by_id(binding.review_artifact_ref_id)
    if reference is None or reference.kind != work_models.ArtifactKind.EVIDENCE:
        return DispatchFailure(
            DispatchErrorCode.DISPATCH_BRIEF_REVIEW_MISSING,
            "The bound ready brief review artifact is absent.",
            None,
        )
    if binding.reviewed_brief_artifact_ref_id == attempt.brief_artifact_ref_id:
        reviewed_brief: work_brief_models.WorkBrief | work_brief_models.CompatibilityWorkBriefV4 = accepted_brief
    else:
        reviewed_brief_ref = store.read_artifact_reference_by_id(binding.reviewed_brief_artifact_ref_id)
        if reviewed_brief_ref is None or reviewed_brief_ref.kind != work_models.ArtifactKind.BRIEF:
            return DispatchFailure(
                DispatchErrorCode.DISPATCH_BRIEF_REVIEW_MISSING,
                "The reviewed ancestor brief for this carried brief review is absent.",
                None,
            )
        decoded_ancestor = decode_canonical_accepted_brief(artifacts.read(reviewed_brief_ref))
        if isinstance(decoded_ancestor, (work_brief_models.WorkBriefFailure, work_brief_models.SmallWorkBrief)):
            return DispatchFailure(
                DispatchErrorCode.DISPATCH_BRIEF_INVALID,
                "The reviewed ancestor brief for this carried brief review is invalid.",
                None,
            )
        reviewed_brief = decoded_ancestor
    raw_bytes = artifacts.read(reference)
    decoded_review = decode_bound_work_brief_review(raw_bytes, binding.binding_kind)
    if isinstance(decoded_review, work_brief_models.WorkBriefFailure):
        return review_failure(decoded_review)
    return canonical_work_brief_review_bytes(decoded_review), reviewed_brief


def _read_reusable_ready_review(
    store: WorkStore,
    artifacts: DispatchArtifactPort,
    attempt: query_models.NonterminalAttemptContextFacts,
    accepted_brief: work_brief_models.WorkBrief,
    sources: CorrectionSources,
) -> DispatchResult[tuple[bytes, work_brief_models.WorkBrief | work_brief_models.CompatibilityWorkBriefV4]]:
    if sources.removed_selectors:
        removed = ", ".join(sources.removed_selectors)
        return DispatchFailure(
            DispatchErrorCode.DISPATCH_BRIEF_REVIEW_STALE,
            f"Candidate removed reviewed sources ({removed}). Their accepted-base bytes were verified. "
            "Use the full cross-boundary correction review to assess the removals against this candidate.",
            _fresh_review_details(
                (FailureFact("removed_authority_selectors", removed), *sources.base_failures), sources.mismatches
            ),
        )
    effective_brief = sources.brief
    if sources.base_failures or sources.mismatches:
        return DispatchFailure(
            DispatchErrorCode.DISPATCH_BRIEF_REVIEW_STALE,
            "Cannot confirm reviewed source pins. Use the full cross-boundary correction review.",
            _fresh_review_details(sources.base_failures, sources.mismatches),
        )
    try:
        bound = _read_bound_ready_review(store, artifacts, attempt, accepted_brief)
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
            f"{bound.message} Use the full cross-boundary correction review.",
            _fresh_review_details((), ()) if bound.details is None else bound.details,
        )
    ready_bytes, reviewed_brief = bound
    if (
        failure := _validate_accepted_review(
            effective_brief, reviewed_brief, ready_bytes, _ReviewBindingSource.CORRECTION_CONTEXT, True
        )
    ) is not None:
        return DispatchFailure(
            failure.code,
            f"Accepted ready coverage is invalid: {failure.message} Use the full cross-boundary correction review.",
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


def _select_supplied_dispatch_review(  # noqa: PLR0912 - exact checkpoint and dispatch-family choices
    brief: work_brief_models.WorkBrief,
    choice: ReviewedDispatch | CorrectionDispatch | CurrentCandidateCorrectionDispatch,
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
                        return _review_validation_failure(
                            failure, review, brief, _ReviewBindingSource.CORRECTION_CONTEXT
                        )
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
                        return _review_validation_failure(
                            failure, reused, brief, _ReviewBindingSource.CORRECTION_CONTEXT
                        )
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
            binding_source = (
                _ReviewBindingSource.CORRECTION_CONTEXT
                if isinstance(choice, (CorrectionDispatch, CurrentCandidateCorrectionDispatch))
                else _ReviewBindingSource.BRIEF_REVIEW_STATUS
            )
            if (failure := validate_work_brief_review(review, brief)) is not None:
                return _review_validation_failure(
                    failure, _CrossBoundaryReviewBinding(review, checkpoint), brief, binding_source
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
    reviewed_brief: work_brief_models.WorkBrief | work_brief_models.CompatibilityWorkBriefV4,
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
            if (failure := validate_bound_work_brief_review(review, brief, reviewed_brief)) is not None:
                return _review_validation_failure(
                    failure, _CrossBoundaryReviewBinding(review, checkpoint), brief, binding_source
                )
        case _ as unreachable:
            assert_never(unreachable)
    return None


def _render_dispatch_prompt(
    brief: work_brief_models.WorkBrief,
    reviewed_brief: work_brief_models.WorkBrief | work_brief_models.CompatibilityWorkBriefV4,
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
    consolidation_decision: work_models.ReturnConsolidationDecision | None,
) -> DispatchResult[str]:
    binding_source = (
        _ReviewBindingSource.CORRECTION_CONTEXT
        if isinstance(choice, (CorrectionDispatch, CurrentCandidateCorrectionDispatch))
        else _ReviewBindingSource.BRIEF_REVIEW_STATUS
    )
    if (
        failure := _validate_accepted_review(
            brief, reviewed_brief, accepted_review, binding_source, requires_brief_review
        )
    ) is not None:
        return failure
    prompt = _canonical_prompt(
        work_root,
        attempt_path,
        accepted_brief_bytes,
        brief,
        checkpoint,
        environment,
        choice,
        current_amendments,
        diff_shape_summary,
        consolidation_decision,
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
) -> DispatchResult[PublishedAgentPrompt] | ArtifactAcceptanceFailure | ArtifactWriteFailure:
    selected_dispatch = select_dispatch(store, action, datetime.now(UTC))
    if isinstance(selected_dispatch, ApplicationDispatchFailure):
        return _dispatch_failure(selected_dispatch)
    attempt = selected_dispatch.attempt
    route = attempt.work_item.route_facts
    if route is None:
        return DispatchFailure(
            DispatchErrorCode.DISPATCH_BRIEF_INVALID,
            "The current item has no recorded route facts. Read its current definition and submit the complete explicit classification through revise-item before dispatch; then rebind the stale accepted brief.",
            None,
        )
    requires_brief_review = route.size_class.requires_cross_boundary_brief_review
    accepted_brief_reference = selected_dispatch.brief_reference
    accepted_brief_bytes = artifacts.read(accepted_brief_reference)
    if isinstance(decode_canonical_accepted_brief(accepted_brief_bytes), work_brief_models.SmallWorkBrief):
        return DispatchFailure(
            DispatchErrorCode.DISPATCH_BRIEF_INVALID,
            f"Attempt '{attempt.attempt_id}' has an accepted small brief, which is delivered inline by its owning "
            "coordinator rather than dispatched. Acquire attempt authority with your own identity, make the edit, "
            "run the brief's check, write result.md, submit for review and release; then commission one independent "
            "candidate review. Corrections are made inline the same way.",
            None,
        )
    accepted_brief_path = artifacts.work_root / accepted_brief_reference.selector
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
        validate_original_authorities=not isinstance(choice, (CorrectionDispatch, CurrentCandidateCorrectionDispatch)),
    )
    if isinstance(validated_brief, DispatchFailure):
        return validated_brief
    if (
        failure := validate_executable_work_brief(
            store,
            validated_brief,
            root.classify_checkout(source_checkout_root),
        )
    ) is not None:
        return DispatchFailure(DispatchErrorCode.DISPATCH_BRIEF_INVALID, failure.message, None)
    reusable_ready_bytes: bytes | None = None
    accepted_source_brief = validated_brief
    correction_sources: CorrectionSources | None = None
    correction_subject: str | None = None
    if isinstance(choice, (CorrectionDispatch, CurrentCandidateCorrectionDispatch)):
        if (
            failure := _validate_correction_history(
                store,
                selected_dispatch.attempt.attempt_id,
                selected_dispatch.attempt.subject_revision,
                choice.correction_history_id,
            )
        ) is not None:
            return failure.dispatch_failure()
        starting_checkout = _read_correction_start(
            store, artifacts, source_checkout_root, accepted_source_brief, choice
        )
        if isinstance(starting_checkout, DispatchFailure):
            return starting_checkout
        observed = _observe_correction_sources(source_checkout_root, accepted_source_brief, starting_checkout)
        if isinstance(observed, CorrectionReadFailure):
            return observed.dispatch_failure()
        correction_sources = observed
        validated_brief = observed.brief
        reusable_reviewed_brief: work_brief_models.WorkBrief | work_brief_models.CompatibilityWorkBriefV4 = (
            validated_brief
        )
        if isinstance(choice.review, work_brief_models.ReusedCoverageCorrectionReview):
            reusable = _read_reusable_ready_review(store, artifacts, attempt, accepted_source_brief, observed)
            if isinstance(reusable, DispatchFailure):
                return reusable
            reusable_ready_bytes, reusable_reviewed_brief = reusable
        correction_subject = _correction_review_subject(choice.review, starting_checkout.snapshot)
        if isinstance(choice, CurrentCandidateCorrectionDispatch):
            correction_subject = hashlib.sha256(msgspec.json.encode((correction_subject, choice.binding))).hexdigest()
    else:
        reusable_reviewed_brief = validated_brief
    review_choice: DispatchReviewChoice | None
    if isinstance(choice, OrdinaryDispatch):
        review_choice = (
            ReuseAcceptedDispatchReview(attempt.brief_artifact_ref_id)
            if requires_brief_review
            and isinstance(validated_brief.checkpoint, work_brief_models.CrossBoundaryCheckpoint)
            else None
        )
    else:
        supplied = _select_supplied_dispatch_review(validated_brief, choice)
        if isinstance(supplied, DispatchFailure):
            return supplied
        if isinstance(choice, (CorrectionDispatch, CurrentCandidateCorrectionDispatch)):
            assert correction_subject is not None
            supplied = dataclass_replace(
                supplied, review_key_sha256=correction_subject, candidate=_correction_review_bytes(choice)
            )
        review_choice = supplied
    accepted_review_bytes: bytes | None = None
    reviewed_brief_for_validation: work_brief_models.WorkBrief | work_brief_models.CompatibilityWorkBriefV4 = (
        reusable_reviewed_brief
    )
    review_selector_facts: tuple[FailureFact, ...] = ()
    review_publication_surfaces: tuple[PublicationSurface, ...] = ()
    review_scope = AggregateViewScope.BOARD_ONLY
    match review_choice:
        case None:
            pass
        case ReuseAcceptedDispatchReview():
            bound = _read_bound_ready_review(store, artifacts, attempt, accepted_source_brief)
            if isinstance(bound, DispatchFailure):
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
                attempt.attempt_id,
                review_key_sha256,
                candidate,
                review_id,
                datetime.now(UTC),
            )
            if isinstance(accepted_review, ApplicationDispatchFailure):
                return _dispatch_failure(accepted_review)
            if isinstance(accepted_review, (ArtifactAcceptanceFailure, ArtifactWriteFailure)):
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
                    plain_key = _correction_review_binding_key(
                        store, artifacts, attempt, validated_brief, correction_subject, plain_bytes
                    )
                    plain_publication = (
                        None
                        if plain_key is None
                        else publish_dispatch_review(
                            store, artifacts, attempt.attempt_id, plain_key, plain_bytes, review_id, datetime.now(UTC)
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
                if isinstance(plain_publication, (ArtifactAcceptanceFailure, ArtifactWriteFailure)):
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
            try:
                accepted_review_bytes = artifacts.read(accepted_review_reference)
            except ArtifactError as error:
                if error.code == ArtifactErrorCode.STORAGE_INVARIANT_VIOLATION or not review_publication_surfaces:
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
        checked_start = _recheck_published_correction(
            store,
            artifacts,
            source_checkout_root,
            attempt,
            validated_brief,
            choice,
            review_publication_surfaces,
            review_scope,
            review_selector_facts,
        )
        if isinstance(checked_start, DispatchFailure):
            return checked_start
        correction_consolidation = checked_start.consolidation_decision
        assert accepted_review_bytes == _correction_review_bytes(choice)
        if isinstance(choice.review, work_brief_models.LocalCorrectionSourceReview):
            if (failure := validate_local_correction_source_review(choice.review, validated_brief)) is not None:
                mapped = (
                    _stale_review_failure(choice.review, validated_brief, _ReviewBindingSource.CORRECTION_CONTEXT)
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
            diff_shape_context = store.read_diff_shape_context(
                selected_dispatch.attempt.attempt_id, choice.correction_history_id
            )
            if diff_shape_context is not None:
                correction_diff_shape = review_operations.analyze_diff_shape_context(
                    source_checkout_root,
                    artifacts.work_root,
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
        correction_consolidation,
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
    try:
        published_prompt = publish_agent_prompt(
            store,
            artifacts,
            subject=WorkerPromptSubject(str(attempt.attempt_id)),
            prompt=rendered_prompt,
            accepted_at=datetime.now(UTC),
        )
    except (ArtifactError, WorkStoreError) as error:
        if (isinstance(error, ArtifactError) and error.code == ArtifactErrorCode.STORAGE_INVARIANT_VIOLATION) or (
            isinstance(error, WorkStoreError) and error.invariant_violation
        ):
            raise
        if not review_publication_surfaces:
            raise
        return _after_infrastructure_failure(
            DispatchErrorCode.DISPATCH_PROMPT_PUBLICATION_FAILED,
            error,
            review_publication_surfaces,
            review_scope,
            review_selector_facts,
        )
    if isinstance(published_prompt, (DecisionFailure, PublishedArtifactRejected)):
        return _after_publication_failure(
            DispatchErrorCode.STALE_ACTION,
            published_prompt.message,
            _merge_changed_surfaces(review_publication_surfaces, _published_surfaces(published_prompt.details)),
            review_scope,
            published_prompt.details,
            review_selector_facts,
        )
    if isinstance(published_prompt, (ArtifactAcceptanceFailure, ArtifactWriteFailure)):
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
    try:
        failure = recheck_dispatch_authority(
            store,
            selected_dispatch.action,
            invocation_surfaces,
            invocation_scope,
            datetime.now(UTC),
        )
    except WorkStoreError as error:
        if error.invariant_violation:
            raise
        if not invocation_surfaces:
            raise
        return _after_infrastructure_failure(
            DispatchErrorCode.DISPATCH_AUTHORITY_RECHECK_FAILED,
            error,
            invocation_surfaces,
            invocation_scope,
            invocation_selector_facts,
        )
    if failure is not None:
        selected_failure = _dispatch_failure(failure)
        return _after_publication_failure(
            selected_failure.code,
            selected_failure.message,
            invocation_surfaces,
            invocation_scope,
            selected_failure.details,
            invocation_selector_facts,
        )
    if isinstance(choice, (CorrectionDispatch, CurrentCandidateCorrectionDispatch)):
        try:
            current_brief_bytes = artifacts.read(accepted_brief_reference)
        except ArtifactError as error:
            return _after_publication_failure(
                DispatchErrorCode.DISPATCH_REVIEW_READ_FAILED,
                str(error),
                invocation_surfaces,
                invocation_scope,
                _fresh_review_details((), ()),
                invocation_selector_facts,
            )
        if current_brief_bytes != accepted_brief_bytes:
            return _after_publication_failure(
                DispatchErrorCode.DISPATCH_AUTHORITY_STALE,
                "Correction brief changed during prompt publication. Inspect the committed evidence before continuing.",
                invocation_surfaces,
                invocation_scope,
                _fresh_review_details((), ()),
                invocation_selector_facts,
            )
        checked_start = _recheck_published_correction(
            store,
            artifacts,
            source_checkout_root,
            attempt,
            validated_brief,
            choice,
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
    return PublishedAgentPrompt(
        str(published_prompt), published_prompt.reference, invocation_surfaces, invocation_scope
    )
