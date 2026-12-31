from dataclasses import dataclass
from datetime import datetime

from pinboard.application import artifact_identity, query_models, stored_state
from pinboard.application.actions import discover_current_actions
from pinboard.application.artifact_publication import (
    ArtifactAcceptanceFailure,
    PublicationSurface,
    PublishedFailureDetails,
    accepted_publication_surfaces,
    publish_accepted_evidence,
)
from pinboard.application.artifacts import BriefArtifactRef
from pinboard.application.dispatch_models import (
    DispatchArtifactPort,
    DispatchFailure,
    DispatchRejectionCode,
    DispatchResult,
)
from pinboard.application.hotspot_map import AggregateViewScope
from pinboard.application.ports import EvidenceSelectionFacts, EvidenceSelectionSnapshot, WorkStore
from pinboard.domain import decision_models, work_models
from pinboard.domain.errors import (
    DecisionFailure,
    EffectDisposition,
    FailureDetails,
    FailureFact,
    FailureMismatch,
    RetryDisposition,
)
from pinboard.domain.identifiers import AttemptId, ReviewId, WorkItemId


@dataclass(frozen=True, slots=True)
class SelectedDispatch:
    action: decision_models.DispatchAction
    attempt: query_models.NonterminalAttemptContextFacts
    brief_reference: BriefArtifactRef


@dataclass(frozen=True, slots=True)
class AcceptedDispatchReview:
    reference: stored_state.EvidenceArtifactReference
    changed_surfaces: tuple[PublicationSurface, ...]
    aggregate_scope: AggregateViewScope


def _rediscover_dispatch_action(
    store: EvidenceSelectionFacts,
    supplied: decision_models.DispatchAction,
    now: datetime,
) -> DispatchResult[decision_models.Action | None]:
    actions = discover_current_actions(
        store.read_decision_facts(
            query_models.DecisionScope(
                work_item_ids=(),
                related_work_item_ids=(),
                dependency_closure_roots=(),
                live_dependent_roots=(),
                live_dependent_attempt_ids=(),
                attempt_ids=(supplied.capability.subject,),
                proposal_ids=(),
                artifact_ref_ids=(),
                completion_history_attempt_ids=(),
                read_current_amendments=False,
            ),
            now,
        ).snapshot,
        decision_models.Role.PROJECT,
    )
    if isinstance(actions, DecisionFailure):
        return DispatchFailure(actions.code, actions.message, actions.details)
    return next(
        (value for value in actions if decision_models.action_id(value) == decision_models.action_id(supplied)), None
    )


def _current_dispatch_action(
    store: EvidenceSelectionFacts,
    supplied: decision_models.DispatchAction,
    now: datetime,
) -> DispatchResult[decision_models.DispatchAction]:
    current = _rediscover_dispatch_action(store, supplied, now)
    if isinstance(current, DispatchFailure):
        return current
    if not isinstance(current, decision_models.DispatchAction):
        return DispatchFailure(
            DispatchRejectionCode.ACTION_UNAVAILABLE,
            f"Action '{decision_models.action_id(supplied)}' is not available.",
            None,
        )
    if current != supplied:
        if current.capability.subject_revision != supplied.capability.subject_revision:
            return DispatchFailure(
                DispatchRejectionCode.STALE_ACTION,
                "The attempt changed after this dispatch action was selected.",
                FailureDetails(
                    observed=(),
                    mismatches=(
                        FailureMismatch(
                            "subject_revision",
                            current.capability.subject_revision,
                            supplied.capability.subject_revision,
                        ),
                    ),
                    retry=RetryDisposition.REFRESH_ACTION,
                    effect=EffectDisposition.UNCHANGED,
                    changed_surfaces=(),
                    alternatives=(),
                ),
            )
        return DispatchFailure(
            DispatchRejectionCode.ACTION_INVALID,
            "The dispatch action does not carry exact current authority.",
            None,
        )
    return current


def select_dispatch(
    store: EvidenceSelectionFacts,
    action: decision_models.Action,
    now: datetime,
) -> DispatchResult[SelectedDispatch]:
    if not isinstance(action, decision_models.DispatchAction):
        return DispatchFailure(
            DispatchRejectionCode.ACTION_UNAVAILABLE,
            f"Action '{decision_models.action_id(action)}' is not a dispatch action.",
            None,
        )
    current = _current_dispatch_action(store, action, now)
    if isinstance(current, DispatchFailure):
        return current
    attempt_id = current.capability.subject
    attempt = store.read_attempt_context(attempt_id)
    if (
        not isinstance(attempt, query_models.NonterminalAttemptContextFacts)
        or attempt.state != work_models.AttemptState.ACTIVE
    ):
        return DispatchFailure(DispatchRejectionCode.ATTEMPT_NOT_ACTIVE, f"Attempt '{attempt_id}' is not active.", None)
    return SelectedDispatch(current, attempt, attempt.brief_reference)


def _find_ready_review_reference(
    store: EvidenceSelectionFacts,
    attempt_id: AttemptId,
    review_key_sha256: str,
) -> stored_state.EvidenceArtifactReference | None:
    key = f"{attempt_id}-brief-review-{review_key_sha256}"
    return store.read_evidence_reference(key, 1)


def select_correction_review_binding_key(
    selected: EvidenceSelectionSnapshot,
    previous_attempt: query_models.NonterminalAttemptContextFacts,
    key: str,
    correction_subject: str,
    content: bytes,
) -> DispatchResult[str | None]:
    """Keep earlier coverage unless the current correction selected its own review binding."""

    attempt = selected.read_attempt_context(previous_attempt.attempt_id)
    if (
        not isinstance(attempt, query_models.NonterminalAttemptContextFacts)
        or attempt.subject_revision != previous_attempt.subject_revision
        or attempt.brief_artifact_ref_id != previous_attempt.brief_artifact_ref_id
    ):
        return DispatchFailure(
            DispatchRejectionCode.STALE_ACTION,
            "The attempt or its accepted brief changed before correction review binding.",
            None,
        )
    reference = _find_ready_review_reference(selected, attempt.attempt_id, key)
    if reference is not None and selected.read(reference) != content:
        key = f"{correction_subject}-contract"
        reference = _find_ready_review_reference(selected, attempt.attempt_id, key)
    binding = attempt.brief_review_binding
    if binding is None:
        return key
    subject_revision = int(attempt.subject_revision)
    if reference is not None and reference.accepted_revision >= subject_revision:
        return key
    review = selected.read_artifact_reference_by_id(binding.review_artifact_ref_id)
    return None if review is not None and review.accepted_revision < subject_revision else key


def publish_dispatch_review(
    store: WorkStore,
    artifacts: DispatchArtifactPort,
    item_id: WorkItemId,
    attempt_id: AttemptId,
    review_key_sha256: str,
    candidate: bytes,
    review_id: ReviewId,
    accepted_at: datetime,
) -> DispatchResult[AcceptedDispatchReview] | ArtifactAcceptanceFailure:
    key = f"{attempt_id}-brief-review-{review_key_sha256}"
    with store.evidence_snapshot() as snapshot:
        existing = _find_ready_review_reference(snapshot, attempt_id, review_key_sha256)
        if existing is not None and snapshot.read(existing) == candidate:
            return AcceptedDispatchReview(existing, (), AggregateViewScope.BOARD_ONLY)
    if existing is not None:
        rejected_acceptance = publish_accepted_evidence(
            store,
            artifacts,
            f"{key}-rejected-{review_id}",
            1,
            ".json",
            candidate,
            accepted_at,
            artifact_identity.source_artifact_owner(item_id, attempt_id),
        )
        if isinstance(rejected_acceptance, ArtifactAcceptanceFailure):
            return rejected_acceptance
        if isinstance(rejected_acceptance, DecisionFailure):
            return DispatchFailure(
                DispatchRejectionCode.STALE_ACTION,
                rejected_acceptance.message,
                rejected_acceptance.details,
            )
        rejected = rejected_acceptance.reference
        changed_surfaces = accepted_publication_surfaces(rejected_acceptance)
        observed = (
            FailureFact("published_artifact_selector", rejected.selector),
            FailureFact("accepted_revision", rejected.accepted_revision),
        )
        return DispatchFailure(
            DispatchRejectionCode.REVIEW_COLLISION,
            f"Ready review already differs; later evidence is preserved at '{rejected.selector}'.",
            PublishedFailureDetails(
                observed, (), changed_surfaces, (), rejected_acceptance.aggregate_scope, RetryDisposition.DO_NOT_RETRY
            )
            if changed_surfaces
            else FailureDetails(
                observed=observed,
                mismatches=(),
                retry=RetryDisposition.DO_NOT_RETRY,
                effect=EffectDisposition.UNCHANGED,
                changed_surfaces=(),
                alternatives=(),
            ),
        )
    accepted_publication = publish_accepted_evidence(
        store,
        artifacts,
        key,
        1,
        ".json",
        candidate,
        accepted_at,
        artifact_identity.source_artifact_owner(item_id, attempt_id),
    )
    if isinstance(accepted_publication, ArtifactAcceptanceFailure):
        return accepted_publication
    if isinstance(accepted_publication, DecisionFailure):
        return DispatchFailure(
            DispatchRejectionCode.STALE_ACTION,
            accepted_publication.message,
            accepted_publication.details,
        )
    return AcceptedDispatchReview(
        accepted_publication.reference,
        accepted_publication_surfaces(accepted_publication),
        accepted_publication.aggregate_scope,
    )


def recheck_dispatch_authority(
    store: EvidenceSelectionFacts,
    supplied: decision_models.DispatchAction,
    publication_surfaces: tuple[PublicationSurface, ...],
    scope: AggregateViewScope,
    now: datetime,
) -> DispatchFailure | None:
    capability = supplied.capability
    rediscovered = _rediscover_dispatch_action(store, supplied, now)
    if isinstance(rediscovered, DispatchFailure):
        return rediscovered
    current = rediscovered if isinstance(rediscovered, decision_models.DispatchAction) else None
    if current == supplied:
        return None
    mismatches = (
        FailureMismatch(
            "subject_revision",
            None if current is None else current.capability.subject_revision,
            capability.subject_revision,
        ),
    )
    return DispatchFailure(
        DispatchRejectionCode.ACTION_UNAVAILABLE,
        "Dispatch authority changed during prompt preparation.",
        PublishedFailureDetails((), mismatches, publication_surfaces, (), scope, RetryDisposition.DO_NOT_RETRY)
        if publication_surfaces
        else FailureDetails(
            observed=(),
            mismatches=mismatches,
            retry=RetryDisposition.REFRESH_ACTION,
            effect=EffectDisposition.UNCHANGED,
            changed_surfaces=(),
            alternatives=(),
        ),
    )
