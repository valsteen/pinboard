"""Artifact-sensitive lifecycle execution shared by command boundaries.

Its declared exceptions sit at the artifact and SQLite effect boundaries: an artifact or SQLite invariant violation
is corrupt storage and propagates, and an infrastructure error before any new publication changed nothing and
propagates; after a publication the error becomes a typed failure that names it.
"""

import hashlib
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Literal, assert_never

import msgspec

from pinboard.adapters import candidate_evidence, review_operations
from pinboard.adapters.files.artifacts import ArtifactRepository
from pinboard.adapters.files.brief_sources import select_base_brief_source
from pinboard.adapters.files.errors import ArtifactError, ArtifactErrorCode, RootError
from pinboard.adapters.files.root import (
    CurrentHeadCandidate,
    DifferentHeadCandidate,
    DirtyHeadCandidate,
    WorkingTreeCandidate,
    is_ancestor,
    observe_checkout_identity,
    read_current_head_candidate,
    read_untracked_paths,
    read_working_tree_candidate,
    resolve_local_ref_revision,
)
from pinboard.adapters.lifecycle_operations import SelectedArtifactTransition
from pinboard.adapters.sqlite.errors import StorageError
from pinboard.application import (
    action_models,
    artifact_identity,
    candidate_snapshots,
    checkpoint_packages,
    ports,
    query_models,
    service,
    stored_state,
    work_brief_models,
)
from pinboard.application.artifact_publication import ArtifactWriteFailure
from pinboard.application.artifacts import (
    ArtifactPublication,
    ArtifactRef,
    BriefArtifactRef,
    CheckpointArtifacts,
    CompletionArtifacts,
    CurrentAttemptWorkBriefIdentity,
    EvidenceArtifactRef,
    NewArtifact,
    ResultArtifactRef,
    VerifiedCompletionArtifact,
)
from pinboard.application.candidate_identity import (
    WorkingTreeCommitRequired,
    WorkingTreeSubmittable,
    commit_required_message,
    working_tree_submission,
)
from pinboard.application.mutation_models import CommittedEffect
from pinboard.application.service import TransitionFailureCode
from pinboard.application.work_briefs import (
    V4_RECOVERY,
    accepted_brief_disposition,
    canonical_checkpoint_bytes,
    canonical_checkpoint_review_package_bytes,
    canonical_completion_review_package_bytes,
    canonical_reviewed_authority_set_bytes,
    canonical_work_brief_bytes,
    current_attempt_work_brief_identity,
    decode_bound_work_brief_review,
    decode_canonical_accepted_brief,
    validate_bound_work_brief_review,
    validate_current_brief_definition,
    validate_reviewed_authority_digests,
)
from pinboard.domain import decision_models, history, work_models
from pinboard.domain.errors import (
    ChangedSurface,
    DecisionFailure,
    DecisionFailureCode,
    DecisionResult,
    EffectDisposition,
    FailureDetails,
    FailureFact,
    FailureMismatch,
    RetryDisposition,
)
from pinboard.domain.identifiers import ArtifactRefId, AttemptId, CheckpointId

type ArtifactTransitionFailureCode = TransitionFailureCode | Literal[DecisionFailureCode.CANDIDATE_REVIEW_REQUIRED]


@dataclass(frozen=True, slots=True)
class PublishedTransitionFailure:
    code: str
    message: str
    details: FailureDetails
    storage_error: StorageError | None


@dataclass(frozen=True, slots=True)
class LocalCleanupPlan:
    branch: str
    retain_local_resources: bool


@dataclass(frozen=True, slots=True)
class LandingRejection:
    failure: DecisionFailure[Literal[DecisionFailureCode.TRANSITION_INPUT_INVALID]]
    continuation: str


@dataclass(frozen=True, slots=True)
class ArtifactTransitionSuccess:
    effect: CommittedEffect
    published_selectors: tuple[str, ...]
    local_cleanup: LocalCleanupPlan | None


type ArtifactTransitionResult = (
    DecisionResult[ArtifactTransitionSuccess, ArtifactTransitionFailureCode]
    | PublishedTransitionFailure
    | LandingRejection
)


def _unchanged(
    message: str, *, candidate: str | None
) -> DecisionFailure[Literal[DecisionFailureCode.TRANSITION_INPUT_INVALID]]:
    return DecisionFailure(
        DecisionFailureCode.TRANSITION_INPUT_INVALID,
        message,
        FailureDetails(
            observed=() if candidate is None else (FailureFact("candidate_revision", candidate),),
            mismatches=(),
            retry=RetryDisposition.CORRECT_INPUT,
            effect=EffectDisposition.UNCHANGED,
            changed_surfaces=(),
            alternatives=(),
        ),
    )


def _published_failure(
    code: str,
    message: str,
    selectors: tuple[str, ...],
    *,
    storage_error: StorageError | None,
) -> PublishedTransitionFailure:
    retry = (
        RetryDisposition.RETRY_SAME_INPUT
        if storage_error is not None and storage_error.retryable
        else RetryDisposition.DO_NOT_RETRY
    )
    return PublishedTransitionFailure(
        code,
        message,
        FailureDetails(
            observed=tuple(FailureFact("published_artifact_selector", value) for value in selectors),
            mismatches=(),
            retry=retry,
            effect=EffectDisposition.COMMITTED if selectors else EffectDisposition.UNCHANGED,
            changed_surfaces=(ChangedSurface.IMMUTABLE_ARTIFACT,) if selectors else (),
            alternatives=(),
        ),
        storage_error,
    )


def _committed_decision_failure[Code: DecisionFailureCode](
    failure: DecisionFailure[Code],
    selectors: tuple[str, ...],
) -> DecisionFailure[Code]:
    details = failure.details
    return DecisionFailure(
        failure.code,
        f"{failure.message} Preserve the published artifacts and do not replay this transition. "
        "Inspect current item, attempt, action, and artifact identities before selecting a fresh capability.",
        FailureDetails(
            observed=(
                *tuple(FailureFact("published_artifact_selector", value) for value in selectors),
                *(() if details is None else details.observed),
            ),
            mismatches=() if details is None else details.mismatches,
            retry=RetryDisposition.DO_NOT_RETRY,
            effect=EffectDisposition.COMMITTED,
            changed_surfaces=(ChangedSurface.IMMUTABLE_ARTIFACT,),
            alternatives=(),
        ),
    )


def _publication_failure(
    error: ArtifactError,
    created: tuple[str, ...],
) -> PublishedTransitionFailure:
    """Account for only new publication; rethrow infrastructure failure before effects."""

    if error.code == ArtifactErrorCode.STORAGE_INVARIANT_VIOLATION or not created:
        raise error
    return _published_failure(error.code.value, str(error), created, storage_error=None)


def _publish_artifact(
    artifacts: ArtifactRepository,
    artifact: NewArtifact,
    created: list[str],
) -> ArtifactPublication | PublishedTransitionFailure:
    try:
        publication = artifacts.publish(artifact)
    except ArtifactError as error:
        return _publication_failure(error, tuple(created))
    if isinstance(publication, ArtifactWriteFailure):
        return _published_failure(
            publication.cause.code.value,
            str(publication.cause),
            (*created, publication.selector),
            storage_error=None,
        )
    if publication.created:
        created.append(publication.reference.selector)
    return publication


def _publication_terminal_result(
    result: DecisionResult[CommittedEffect, TransitionFailureCode] | StorageError,
    created: tuple[str, ...],
    local_cleanup: LocalCleanupPlan | None,
) -> ArtifactTransitionResult:
    """Classify the terminal commit against this invocation's exact new selectors."""

    if isinstance(result, StorageError):
        if not created and not result.retryable and not result.write_unconfirmed:
            raise result
        return _published_failure(result.code.value, str(result), created, storage_error=result)
    if isinstance(result, DecisionFailure):
        return _committed_decision_failure(result, created) if created else result
    return ArtifactTransitionSuccess(result, created, local_cleanup)


def _verify_review_exclusions(
    source_checkout: Path,
    value: work_models.SubmitReviewInput | work_models.DeclaredSubmitReviewInput,
) -> DecisionResult[tuple[str, ...], Literal[DecisionFailureCode.TRANSITION_INPUT_INVALID]]:
    match value:
        case work_models.SubmitReviewInput():
            return ()
        case work_models.DeclaredSubmitReviewInput():
            try:
                missing = set(value.excluded_untracked_paths) - set(read_untracked_paths(source_checkout))
            except RootError as error:
                return _unchanged(f"Cannot verify declared untracked paths: {error}", candidate=str(value.candidate))
            if missing:
                return _unchanged(
                    f"Declared exclusions are not current untracked files: {', '.join(sorted(missing))}.",
                    candidate=str(value.candidate),
                )
            return value.excluded_untracked_paths
        case _ as unreachable:
            assert_never(unreachable)


def _review_snapshot(
    context: query_models.NonterminalAttemptContextFacts,
    value: work_models.SubmitReviewInput | work_models.DeclaredSubmitReviewInput,
    branch: str,
    recorded_at: datetime,
    observed: WorkingTreeCandidate | CurrentHeadCandidate,
) -> candidate_snapshots.CandidateSnapshot:
    """Convert qualified Git facts and the selected input to their exact snapshot form."""

    fields = (
        str(context.attempt_id),
        str(context.work_item_id),
        str(value.candidate),
        branch,
        observed.preimage_revision if isinstance(observed, WorkingTreeCandidate) else context.base_revision,
        context.base_revision,
        recorded_at.isoformat(),
        observed.diff,
    )
    match observed:
        case WorkingTreeCandidate():
            match value:
                case work_models.DeclaredSubmitReviewInput():
                    return candidate_snapshots.DeclaredWorkingTreeCandidateSnapshot(
                        "pinboard-candidate-snapshot/v3", *fields, value.excluded_untracked_paths
                    )
                case work_models.SubmitReviewInput():
                    return candidate_snapshots.WorkingTreeCandidateSnapshot("pinboard-candidate-snapshot/v2", *fields)
                case _ as unreachable:
                    assert_never(unreachable)
        case CurrentHeadCandidate():
            match value:
                case work_models.DeclaredSubmitReviewInput():
                    return candidate_snapshots.DeclaredCommitCandidateSnapshot(
                        "pinboard-candidate-snapshot/v3", *fields, value.excluded_untracked_paths
                    )
                case work_models.SubmitReviewInput():
                    return candidate_snapshots.CommitCandidateSnapshot("pinboard-candidate-snapshot/v1", *fields)
                case _ as unreachable:
                    assert_never(unreachable)
        case _ as unreachable:
            assert_never(unreachable)


def _observe_working_tree_review_candidate(
    source_checkout: Path,
    context: query_models.NonterminalAttemptContextFacts,
    value: work_models.SubmitReviewInput | work_models.DeclaredSubmitReviewInput,
    branch: str,
    recorded_at: datetime,
) -> DecisionResult[candidate_snapshots.CandidateSnapshot, Literal[DecisionFailureCode.TRANSITION_INPUT_INVALID]]:
    """Accept a current working-tree identity only on the accepted base, naming the commit to submit otherwise."""

    candidate = str(value.candidate)
    try:
        observed = read_working_tree_candidate(source_checkout)
    except RootError as error:
        return _unchanged(f"Cannot read the working-tree candidate: {error}", candidate=candidate)
    if observed.identity != candidate:
        return DecisionFailure(
            DecisionFailureCode.TRANSITION_INPUT_INVALID,
            "Supplied candidate identity differs from the current working-tree HEAD and binary diff. "
            "Call pinboard_candidate_observe for this attempt and exact roots, then copy its complete candidate "
            "into a fresh submit-review action.",
            FailureDetails(
                observed=(
                    FailureFact("candidate_revision", candidate),
                    FailureFact("current_candidate_revision", observed.identity),
                ),
                mismatches=(FailureMismatch("candidate_revision", observed.identity, candidate),),
                retry=RetryDisposition.CORRECT_INPUT,
                effect=EffectDisposition.UNCHANGED,
                changed_surfaces=(),
                alternatives=(),
            ),
        )
    submission = working_tree_submission(context.base_revision, observed.preimage_revision, observed.diff)
    match submission:
        case WorkingTreeSubmittable():
            return _review_snapshot(context, value, branch, recorded_at, observed)
        case WorkingTreeCommitRequired():
            return DecisionFailure(
                DecisionFailureCode.TRANSITION_INPUT_INVALID,
                commit_required_message(submission),
                FailureDetails(
                    observed=(
                        FailureFact("candidate_revision", candidate),
                        FailureFact("current_head_revision", submission.head_revision),
                    ),
                    mismatches=(FailureMismatch("preimage_revision", context.base_revision, submission.head_revision),),
                    retry=RetryDisposition.CORRECT_INPUT,
                    effect=EffectDisposition.UNCHANGED,
                    changed_surfaces=(),
                    alternatives=(),
                ),
            )
        case _ as unreachable:
            assert_never(unreachable)


def _observe_review_candidate(
    source_checkout: Path,
    store: ports.WorkStore,
    command: decision_models.SubmitReviewCommand,
    recorded_at: datetime,
) -> DecisionResult[candidate_snapshots.CandidateSnapshot, Literal[DecisionFailureCode.TRANSITION_INPUT_INVALID]]:
    context = store.read_attempt_context(command.action.capability.subject)
    candidate = str(command.value.candidate)
    if not isinstance(context, query_models.NonterminalAttemptContextFacts):
        return _unchanged("Review submission requires one current nonterminal attempt.", candidate=candidate)
    try:
        branch, _ = observe_checkout_identity(source_checkout)
    except RootError as error:
        return _unchanged(f"Cannot observe the review candidate checkout: {error}", candidate=candidate)
    if branch != context.branch:
        return _unchanged("Review submission requires the attempt's exact branch.", candidate=candidate)
    excluded = _verify_review_exclusions(source_checkout, command.value)
    if isinstance(excluded, DecisionFailure):
        return excluded
    if candidate.startswith("working-tree-state-sha256:"):
        return _observe_working_tree_review_candidate(source_checkout, context, command.value, branch, recorded_at)
    try:
        observed_commit = read_current_head_candidate(
            source_checkout, candidate, context.base_revision, excluded_untracked_paths=excluded
        )
    except RootError as error:
        return _unchanged(f"Cannot read the commit candidate: {error}", candidate=candidate)
    match observed_commit:
        case CurrentHeadCandidate():
            return _review_snapshot(context, command.value, branch, recorded_at, observed_commit)
        case DifferentHeadCandidate():
            return _unchanged(
                "Review submission requires a commit candidate to match the exact current HEAD.", candidate=None
            )
        case DirtyHeadCandidate():
            return _unchanged("Review submission requires a clean working tree for a commit candidate.", candidate=None)
        case _ as unreachable:
            assert_never(unreachable)


def _submit_review(
    source_checkout: Path,
    store: ports.WorkStore,
    artifacts: ArtifactRepository,
    command: decision_models.SubmitReviewCommand,
    operation_time: datetime,
    read_authorization_time: Callable[[], datetime],
) -> ArtifactTransitionResult:
    context = store.read_attempt_context(command.action.capability.subject)
    if not isinstance(context, query_models.NonterminalAttemptContextFacts):
        return _unchanged("Review submission requires one current nonterminal attempt.", candidate=None)
    brief = _read_current_attempt_brief(artifacts, context)
    if isinstance(brief, DecisionFailure):
        return brief
    snapshot = _observe_review_candidate(source_checkout, store, command, operation_time)
    if isinstance(snapshot, DecisionFailure):
        return snapshot
    artifact = NewArtifact(
        work_models.ArtifactKind.EVIDENCE,
        candidate_snapshots.candidate_snapshot_key(snapshot),
        1,
        ".json",
        candidate_snapshots.canonical_candidate_snapshot_bytes(snapshot),
    )
    publication = _publish_artifact(artifacts, artifact, [])
    if isinstance(publication, PublishedTransitionFailure):
        return publication
    reference = EvidenceArtifactRef(
        publication.reference.key,
        publication.reference.revision,
        publication.reference.selector,
        publication.reference.content_sha256,
        publication.reference.size_bytes,
    )
    try:
        result = service.decide_and_commit_review_submission(
            store,
            command,
            operation_time,
            reference,
            snapshot.schema,
            transition_brief_identity=current_attempt_work_brief_identity(brief, context.brief_artifact_ref_id),
            read_authorization_time=read_authorization_time,
        )
    except StorageError as error:
        if error.invariant_violation:
            raise
        return _publication_terminal_result(error, (reference.selector,) if publication.created else (), None)
    return _publication_terminal_result(result, (reference.selector,) if publication.created else (), None)


def _evidence_reference(reference: stored_state.ArtifactReference | ArtifactRef) -> EvidenceArtifactRef:
    return EvidenceArtifactRef(
        reference.key,
        reference.revision,
        reference.selector,
        reference.content_sha256,
        reference.size_bytes,
    )


def _portable(
    role: Literal["accepted-brief", "candidate", "result", "implementation-review", "brief-review"],
    reference: BriefArtifactRef | ResultArtifactRef | EvidenceArtifactRef,
) -> work_brief_models.PortableArtifactIdentity:
    return msgspec.convert(
        {
            "role": role,
            "kind": reference.kind.value,
            "key": reference.key,
            "revision": reference.revision,
            "selector": reference.selector,
            "content_sha256": reference.content_sha256,
            "size_bytes": reference.size_bytes,
        },
        type=work_brief_models.PortableArtifactIdentity,
        strict=True,
    )


@dataclass(frozen=True, slots=True)
class _CheckpointContext:
    attempt: query_models.NonterminalAttemptContextFacts
    brief: work_brief_models.WorkBrief
    review_basis: work_brief_models.ReviewBasis
    identity: CurrentAttemptWorkBriefIdentity


def _read_current_attempt_brief(
    artifacts: ArtifactRepository,
    context: query_models.NonterminalAttemptContextFacts,
) -> DecisionResult[work_brief_models.CurrentBrief, Literal[DecisionFailureCode.TRANSITION_INPUT_INVALID]]:
    """Read verified accepted bytes and compare the brief with current attempt facts."""

    brief = decode_canonical_accepted_brief(artifacts.read(context.brief_reference))
    if isinstance(brief, work_brief_models.WorkBriefFailure):
        return _unchanged(f"The accepted brief is invalid: {brief.message}", candidate=None)
    if isinstance(brief, work_brief_models.CompatibilityWorkBriefV4):
        return _unchanged(V4_RECOVERY, candidate=None)
    if (
        brief.attempt_id,
        brief.item_id,
        brief.branch,
        brief.base_revision,
        brief.accepted_scope.revision,
        brief.accepted_scope.digest,
    ) != (
        str(context.attempt_id),
        str(context.work_item_id),
        context.branch,
        context.base_revision,
        context.accepted_scope_revision,
        context.accepted_scope_digest,
    ):
        return _unchanged("The accepted brief identity does not match the current attempt.", candidate=None)
    return brief


def _read_checkpoint_brief(
    artifacts: ArtifactRepository,
    context: query_models.NonterminalAttemptContextFacts,
) -> DecisionResult[work_brief_models.WorkBrief, Literal[DecisionFailureCode.TRANSITION_INPUT_INVALID]]:
    """Read the current brief of a checkpoint acceptance, which a small brief never has."""

    brief = _read_current_attempt_brief(artifacts, context)
    if isinstance(brief, work_brief_models.SmallWorkBrief):
        return _unchanged(
            "A small brief declares no checkpoint to accept: its one implicit terminal checkpoint completes "
            "through one commissioned ready candidate review and the human's completion words.",
            candidate=None,
        )
    return brief


def _small_work_review_basis(
    current: stored_state.ItemDefinitionRevision | None,
    scope: work_brief_models.AcceptedScope,
) -> DecisionResult[work_brief_models.SmallWorkReviewBasis, Literal[DecisionFailureCode.TRANSITION_INPUT_INVALID]]:
    if (
        current is None
        or current.revision != scope.revision
        or current.digest != scope.digest
        or not isinstance(current.definition, work_models.WorkItemDefinition)
    ):
        return _unchanged("Small checkpoint acceptance requires its exact accepted definition.", candidate=None)
    definition = history.accepted_definition_payload(current.definition)
    if not isinstance(
        definition, (history.ClassifiedWorkItemDefinitionPayload, history.ClassifiedOriginWorkItemDefinitionPayload)
    ):
        return _unchanged("Small checkpoint acceptance requires a classified definition.", candidate=None)
    return work_brief_models.SmallWorkReviewBasis(definition)


def _verify_bound_cross_boundary_review(
    store: ports.WorkStore,
    artifacts: ArtifactRepository,
    context: query_models.NonterminalAttemptContextFacts,
    brief: work_brief_models.WorkBrief | work_brief_models.CompatibilityWorkBriefV4,
    *,
    candidate: str | None,
    missing_message: str,
    invalid_prefix: str,
) -> DecisionResult[stored_state.ArtifactReference, Literal[DecisionFailureCode.TRANSITION_INPUT_INVALID]]:
    binding = context.brief_review_binding
    if binding is None:
        return _unchanged(missing_message, candidate=candidate)
    stored_review = store.read_artifact_reference_by_id(binding.review_artifact_ref_id)
    if stored_review is None or stored_review.kind != work_models.ArtifactKind.EVIDENCE:
        return _unchanged(missing_message, candidate=candidate)
    if binding.reviewed_brief_artifact_ref_id == context.brief_artifact_ref_id:
        reviewed_brief: work_brief_models.WorkBrief | work_brief_models.CompatibilityWorkBriefV4 = brief
    else:
        reviewed_brief_ref = store.read_artifact_reference_by_id(binding.reviewed_brief_artifact_ref_id)
        if reviewed_brief_ref is None or reviewed_brief_ref.kind != work_models.ArtifactKind.BRIEF:
            return _unchanged(
                "The reviewed ancestor brief for this carried brief review is missing.", candidate=candidate
            )
        decoded_ancestor = decode_canonical_accepted_brief(artifacts.read(reviewed_brief_ref))
        if isinstance(decoded_ancestor, (work_brief_models.WorkBriefFailure, work_brief_models.SmallWorkBrief)):
            return _unchanged(
                "The reviewed ancestor brief for this carried brief review is invalid.", candidate=candidate
            )
        reviewed_brief = decoded_ancestor
    review = decode_bound_work_brief_review(artifacts.read(stored_review), binding.binding_kind)
    if isinstance(review, work_brief_models.WorkBriefFailure):
        return _unchanged(f"{invalid_prefix}: {review.message}", candidate=candidate)
    if (failure := validate_bound_work_brief_review(review, brief, reviewed_brief)) is not None:
        return _unchanged(f"{invalid_prefix}: {failure.message}", candidate=candidate)
    return stored_review


def _checkpoint_context(
    store: ports.WorkStore,
    artifacts: ArtifactRepository,
    command: decision_models.AcceptCheckpointCommand,
) -> DecisionResult[_CheckpointContext, Literal[DecisionFailureCode.TRANSITION_INPUT_INVALID]]:
    context = store.read_attempt_context(command.action.capability.subject)
    if not isinstance(context, query_models.NonterminalAttemptContextFacts):
        return _unchanged("Checkpoint acceptance requires a current accepted brief.", candidate=None)
    brief = _read_checkpoint_brief(artifacts, context)
    if isinstance(brief, DecisionFailure):
        return brief
    if brief.checkpoint.checkpoint_id != command.value.checkpoint:
        return _unchanged("Checkpoint acceptance requires the accepted brief checkpoint.", candidate=None)
    if not isinstance(brief.checkpoint.disposition, work_brief_models.ContinueCheckpointDisposition):
        return _unchanged("Checkpoint acceptance requires a continue checkpoint disposition.", candidate=None)
    match brief.checkpoint:
        case work_brief_models.LocalCheckpoint():
            review_basis = work_brief_models.LocalReviewBasis()
        case work_brief_models.CrossBoundaryCheckpoint():
            if (
                context.work_item.route_facts is not None
                and not context.work_item.route_facts.size_class.requires_cross_boundary_brief_review
            ):
                review_basis = _small_work_review_basis(
                    store.read_item_definition(context.work_item_id).definition, brief.accepted_scope
                )
                if isinstance(review_basis, DecisionFailure):
                    return review_basis
            else:
                stored_review = _verify_bound_cross_boundary_review(
                    store,
                    artifacts,
                    context,
                    brief,
                    candidate=None,
                    missing_message="Checkpoint acceptance requires the exact ready brief review.",
                    invalid_prefix="The accepted ready brief review is invalid",
                )
                if isinstance(stored_review, DecisionFailure):
                    return stored_review
                review_basis = work_brief_models.CrossBoundaryReviewBasis(
                    _portable("brief-review", _evidence_reference(stored_review)),
                    hashlib.sha256(canonical_checkpoint_bytes(brief.checkpoint)).hexdigest(),
                    hashlib.sha256(
                        canonical_reviewed_authority_set_bytes(brief.checkpoint.reviewed_authorities)
                    ).hexdigest(),
                )
        case _ as unreachable:
            assert_never(unreachable)
    return _CheckpointContext(
        context,
        brief,
        review_basis,
        current_attempt_work_brief_identity(brief, context.brief_artifact_ref_id),
    )


def _publish_checkpoint(
    work_root: Path,
    store: ports.WorkStore,
    artifacts: ArtifactRepository,
    command: decision_models.AcceptCheckpointCommand,
    context: _CheckpointContext,
) -> (
    tuple[CheckpointArtifacts, tuple[str, ...]]
    | DecisionFailure[
        Literal[DecisionFailureCode.TRANSITION_INPUT_INVALID, DecisionFailureCode.CANDIDATE_REVIEW_REQUIRED]
    ]
    | PublishedTransitionFailure
):
    attempt_id = str(command.action.capability.subject)
    checkpoint_id = str(command.value.checkpoint)
    selected = candidate_evidence.read_candidate_evidence(
        work_root,
        store,
        command.action.capability.subject,
        str(command.value.candidate),
    )
    if isinstance(selected, DecisionFailure):
        return selected
    attempt_root = work_root / "attempts" / attempt_id
    try:
        result_bytes = (attempt_root / "result.md").read_bytes()
        review_bytes = (attempt_root / "review.md").read_bytes()
    except OSError as error:
        return _unchanged(f"Cannot read current checkpoint result.md and review.md: {error}", candidate=None)
    result_digest = hashlib.sha256(result_bytes).hexdigest()
    review_digest = hashlib.sha256(review_bytes).hexdigest()
    subject = review_operations.ReadyRecordSubject(
        context.brief,
        str(command.value.candidate),
        selected.reference,
        context.attempt.brief_reference,
        result_digest,
        review_digest,
    )
    try:
        ready = review_operations.read_ready_record(store, artifacts, subject)
        if ready is not None:
            verified = review_operations.verify_review_prompt(store, artifacts, context.attempt, ready)
            if isinstance(verified, DecisionFailure):
                return verified
    except ArtifactError as error:
        return _unchanged(
            f"Cannot verify checkpoint review for {attempt_id}: {error}. Inspect the accepted review and commission.",
            candidate=None,
        )
    if ready is None:
        return review_operations.candidate_review_required(
            context.attempt,
            f"Checkpoint {checkpoint_id} requires a commissioned ready review. Inspect {attempt_id}, commission "
            "the exact protected candidate through pinboard_review_job and record its independent ready verdict "
            "for the current brief, snapshot, result.md and review.md before selecting accept-checkpoint again.",
            result_digest,
            review_digest,
            None,
            (),
        )
    publications = (
        NewArtifact(
            work_models.ArtifactKind.EVIDENCE,
            artifact_identity.artifact_key(
                artifact_identity.CheckpointAddress(
                    AttemptId(attempt_id), CheckpointId(checkpoint_id), artifact_identity.CheckpointRole.CANDIDATE, 1
                )
            ),
            1,
            ".json",
            candidate_snapshots.canonical_candidate_snapshot_bytes(selected.snapshot),
        ),
        NewArtifact(
            work_models.ArtifactKind.RESULT,
            artifact_identity.artifact_key(
                artifact_identity.CheckpointAddress(
                    AttemptId(attempt_id), CheckpointId(checkpoint_id), artifact_identity.CheckpointRole.RESULT, 1
                )
            ),
            1,
            ".md",
            result_bytes,
        ),
        NewArtifact(
            work_models.ArtifactKind.EVIDENCE,
            artifact_identity.artifact_key(
                artifact_identity.CheckpointAddress(
                    AttemptId(attempt_id), CheckpointId(checkpoint_id), artifact_identity.CheckpointRole.REVIEW, 1
                )
            ),
            1,
            ".md",
            review_bytes,
        ),
    )
    created: list[str] = []
    try:
        candidate_publication = _publish_artifact(artifacts, publications[0], created)
        if isinstance(candidate_publication, PublishedTransitionFailure):
            return candidate_publication
        result_publication = _publish_artifact(artifacts, publications[1], created)
        if isinstance(result_publication, PublishedTransitionFailure):
            return result_publication
        review_publication = _publish_artifact(artifacts, publications[2], created)
        if isinstance(review_publication, PublishedTransitionFailure):
            return review_publication
        candidate = _evidence_reference(candidate_publication.reference)
        result = ResultArtifactRef(
            result_publication.reference.key,
            result_publication.reference.revision,
            result_publication.reference.selector,
            result_publication.reference.content_sha256,
            result_publication.reference.size_bytes,
        )
        implementation_review = _evidence_reference(review_publication.reference)
        checkpoint = context.brief.checkpoint
        checkpoint_sha256 = hashlib.sha256(canonical_checkpoint_bytes(checkpoint)).hexdigest()
        package = msgspec.convert(
            {
                "schema": "pinboard-checkpoint-review-package/v3",
                "attempt_id": context.brief.attempt_id,
                "item_id": context.brief.item_id,
                "candidate": str(command.value.candidate),
                "acceptance_evidence": command.value.evidence,
                "accepted_scope": msgspec.to_builtins(context.brief.accepted_scope),
                "checkpoint": {"id": checkpoint.checkpoint_id, "sha256": checkpoint_sha256},
                "candidate_snapshot": msgspec.to_builtins(_portable("candidate", candidate)),
                "accepted_brief": msgspec.to_builtins(_portable("accepted-brief", context.attempt.brief_reference)),
                "result": msgspec.to_builtins(_portable("result", result)),
                "implementation_review": msgspec.to_builtins(_portable("implementation-review", implementation_review)),
                "verdict": "ready",
                "review_basis": msgspec.to_builtins(context.review_basis),
            },
            type=work_brief_models.CheckpointReviewPackageV3,
            strict=True,
        )
        package_publication = _publish_artifact(
            artifacts,
            NewArtifact(
                work_models.ArtifactKind.EVIDENCE,
                artifact_identity.artifact_key(
                    artifact_identity.CheckpointAddress(
                        AttemptId(attempt_id), CheckpointId(checkpoint_id), artifact_identity.CheckpointRole.PACKAGE, 1
                    )
                ),
                1,
                ".json",
                canonical_checkpoint_review_package_bytes(package),
            ),
            created,
        )
        if isinstance(package_publication, PublishedTransitionFailure):
            return package_publication
    except ArtifactError as error:
        return _publication_failure(error, tuple(created))
    return (
        CheckpointArtifacts(
            candidate,
            result,
            implementation_review,
            _evidence_reference(package_publication.reference),
        ),
        tuple(created),
    )


def _accept_checkpoint(
    work_root: Path,
    store: ports.WorkStore,
    artifacts: ArtifactRepository,
    selected: SelectedArtifactTransition,
    command: decision_models.AcceptCheckpointCommand,
    operation_time: datetime,
    read_authorization_time: Callable[[], datetime],
) -> ArtifactTransitionResult:
    context = _checkpoint_context(store, artifacts, command)
    if isinstance(context, DecisionFailure):
        return context
    if (
        failure := service.preflight_checkpoint_candidate(store, command, operation_time, context.identity)
    ) is not None:
        return failure
    published = _publish_checkpoint(work_root, store, artifacts, command, context)
    if isinstance(published, (DecisionFailure, PublishedTransitionFailure)):
        return published
    checkpoint_artifacts, created = published
    try:
        result = service.decide_and_commit_checkpoint_acceptance(
            store,
            command,
            operation_time,
            checkpoint_artifacts,
            read_authorization_time=read_authorization_time,
            actor_task_id=selected.actor_task_id,
            actor_host_id=selected.actor_host_id,
            transition_brief_identity=context.identity,
        )
    except StorageError as error:
        if error.invariant_violation:
            raise
        return _publication_terminal_result(error, created, None)
    return _publication_terminal_result(result, created, None)


@dataclass(frozen=True, slots=True)
class _CompletionContext:
    brief: work_brief_models.AcceptedBrief
    attempt: query_models.NonterminalAttemptContextFacts
    checkpoint_coverage: tuple[work_brief_models.CompletionCheckpointCoverage, ...]
    identity: CurrentAttemptWorkBriefIdentity
    review: review_operations.CompletionReviewEvidence


def _completion_step_problem(
    disposition: work_brief_models.CheckpointDisposition,
    accounting: work_models.CompletionAccounting | None,
) -> str | None:
    match disposition:
        case work_brief_models.TerminalCheckpointDisposition():
            if accounting is not None:
                return "The terminal brief has no final human or continuing steps to account for."
        case work_brief_models.FinalHumanStepsDisposition(steps=steps):
            expected = {step.step_id for step in steps}
            claimed = (
                tuple(str(step.step_id) for step in accounting.steps)
                if isinstance(accounting, work_models.FinalHumanStepsAccounting)
                else ()
            )
            if set(claimed) != expected or len(set(claimed)) != len(claimed):
                return (
                    "Record exactly one done evidence row for every final human step. "
                    f"Missing: {', '.join(sorted(expected - set(claimed))) or 'none'}. "
                    f"Unknown: {', '.join(sorted(set(claimed) - expected)) or 'none'}."
                )
        case work_brief_models.ContinueCheckpointDisposition(remaining_work=remaining_work):
            if not isinstance(accounting, work_models.ContinuingWorkAccounting):
                return "The current brief marks this checkpoint as continuing. Supply the human's accounting."
            if accounting.remaining_work != remaining_work:
                return "The supplied continuing work differs from the complete remaining-work text in the brief."
            required = set(accounting.required_step_ids)
            accounted = {step.step_id for step in accounting.steps}
            if len(required) != len(accounting.required_step_ids) or required != accounted:
                return (
                    "The human-approved continuing steps need unique identities and one disposition each. "
                    f"Missing: {', '.join(sorted(required - accounted)) or 'none'}. "
                    f"Unknown: {', '.join(sorted(accounted - required)) or 'none'}."
                )
        case _ as unreachable:
            assert_never(unreachable)
    return None


def _check_completion_accounting(
    command: decision_models.CoveredCompleteCommand,
    reference: BriefArtifactRef,
    brief: work_brief_models.AcceptedBrief,
) -> DecisionFailure[Literal[DecisionFailureCode.TRANSITION_INPUT_INVALID]] | None:
    accounting = command.value.accounting
    invalid = _completion_step_problem(accepted_brief_disposition(brief), accounting)
    if invalid is not None:
        return _unchanged(
            f"{invalid} Read the current completion contract through pinboard_actions for "
            f"'{brief.attempt_id}' using the same roots.",
            candidate=None,
        )
    if accounting is None:
        return None
    if accounting.brief_sha256 != reference.content_sha256:
        return _unchanged(
            f"Completion accounting must bind the accepted brief SHA-256 {reference.content_sha256}. "
            f"Rediscover complete for '{brief.attempt_id}' through pinboard_actions using the same roots.",
            candidate=None,
        )
    step_counts = Counter(step.step_id for step in accounting.steps)
    repeated = {identity for identity, count in step_counts.items() if count > 1}
    if repeated:
        return _unchanged(
            f"Repeated completion steps: {', '.join(sorted(repeated))}. Supply one disposition per step.",
            candidate=None,
        )
    if isinstance(brief, work_brief_models.WorkBrief):
        deferred = {
            row.obligation_id
            for row in brief.obligation_correspondence
            if isinstance(row.target, work_brief_models.DeferralObligationTarget)
        }
        for row in accounting.obligations:
            if isinstance(row, work_models.ReviewedObligation) and row.obligation_id in deferred:
                return _unchanged(
                    f"Obligation '{row.obligation_id}' was deferred by the reviewed brief. "
                    "Supply evidence it was done or identify the exact live obligation authorized to carry it.",
                    candidate=None,
                )
    return None


def _completion_context(  # noqa: C901, PLR0912 - one exact completion-closure validation boundary
    store: ports.WorkStore,
    artifacts: ArtifactRepository,
    command: decision_models.CoveredCompleteCommand,
) -> DecisionResult[
    _CompletionContext,
    Literal[DecisionFailureCode.CANDIDATE_REVIEW_REQUIRED, DecisionFailureCode.TRANSITION_INPUT_INVALID],
]:
    selected = store.read_completion_context(command.action.capability.subject)
    if selected is None or not isinstance(selected.attempt, query_models.NonterminalAttemptContextFacts):
        return _unchanged("Covered completion requires one current nonterminal attempt.", candidate=None)
    attempt = selected.attempt
    brief = _read_current_attempt_brief(artifacts, attempt)
    if isinstance(brief, DecisionFailure):
        return brief
    if (failure := _check_completion_accounting(command, attempt.brief_reference, brief)) is not None:
        return failure
    if str(command.value.reviewer_task_id) == brief.owner_task_id:
        return _unchanged("The completion reviewer must be independent from the attempt owner.", candidate=None)
    if len(selected.checkpoints) != len(command.value.packages):
        return _unchanged("Covered completion must name the complete authoritative checkpoint set.", candidate=None)
    brief_derivations, brief_review_bindings = store.read_brief_lineage_for_attempt(attempt.attempt_id)
    bindings_by_brief = {value.brief_artifact_ref_id: value for value in brief_review_bindings}
    coverage: list[work_brief_models.CompletionCheckpointCoverage] = []
    for facts, supplied in zip(selected.checkpoints, command.value.packages, strict=True):
        reference = facts.package_reference
        if (
            int(facts.receipt.history_id) != int(supplied.history_id)
            or reference is None
            or reference.content_sha256 != supplied.package_sha256
        ):
            return _unchanged("Covered completion checkpoint identities do not match current history.", candidate=None)
        package = checkpoint_packages.validate_selected_checkpoint_review_package(
            facts.receipt,
            reference,
            artifacts.read(reference),
            attempt_id=str(attempt.attempt_id),
            item_id=str(attempt.work_item_id),
        )
        if isinstance(package, work_brief_models.ReviewEvidenceFailure):
            return _unchanged(package.message, candidate=None)
        identities = [package.accepted_brief, package.result, package.implementation_review]
        identities.append(package.candidate_snapshot)
        if isinstance(package.review_basis, work_brief_models.CrossBoundaryReviewBasis):
            identities.append(package.review_basis.brief_review)
        references: list[stored_state.ArtifactReference] = []
        artifact_bytes: dict[ArtifactRefId, bytes] = {}
        for identity in identities:
            accepted = store.read_artifact_reference(
                work_models.ArtifactKind(identity.kind),
                identity.key,
                identity.revision,
            )
            if accepted is None:
                return _unchanged("A covered checkpoint artifact identity is no longer accepted.", candidate=None)
            references.append(accepted)
            artifact_bytes[accepted.artifact_ref_id] = artifacts.read(accepted)
        package_brief_ref = references[0]
        package_binding = bindings_by_brief.get(package_brief_ref.artifact_ref_id)
        if package_binding is not None and package_binding.reviewed_brief_artifact_ref_id not in artifact_bytes:
            reviewed_brief_ref = store.read_artifact_reference_by_id(package_binding.reviewed_brief_artifact_ref_id)
            if reviewed_brief_ref is not None:
                references.append(reviewed_brief_ref)
                artifact_bytes[reviewed_brief_ref.artifact_ref_id] = artifacts.read(reviewed_brief_ref)
        if (
            failure := checkpoint_packages.validate_checkpoint_package_closure(
                package,
                tuple(references),
                artifact_bytes,
                brief_derivations=brief_derivations,
                brief_review_bindings=brief_review_bindings,
            )
        ) is not None:
            return _unchanged(failure.message, candidate=None)
        coverage.append(
            work_brief_models.CompletionCheckpointCoverage(
                int(facts.receipt.history_id),
                package.checkpoint,
                package.candidate,
                work_brief_models.CheckpointPackageCompletionIdentity(
                    "evidence",
                    reference.key,
                    reference.revision,
                    reference.selector,
                    reference.content_sha256,
                    reference.size_bytes,
                ),
                "reused" if supplied.disposition == work_models.CompletionPackageDisposition.REUSED else "revalidated",
                supplied.evidence,
            )
        )
    review = review_operations.select_completion_review(
        store,
        artifacts,
        attempt,
        brief,
        selected.continued_submission,
        candidate=attempt.candidate_revision or str(command.value.candidate),
        result_sha256=command.value.result_sha256,
        review_sha256=command.value.review_sha256,
        reviewer_task_id=str(command.value.reviewer_task_id),
    )
    if isinstance(review, DecisionFailure):
        return review
    return _CompletionContext(
        brief,
        attempt,
        tuple(coverage),
        current_attempt_work_brief_identity(brief, attempt.brief_artifact_ref_id),
        review,
    )


def _accepted_completion_brief(reference: BriefArtifactRef) -> work_brief_models.AcceptedBriefCompletionIdentity:
    return work_brief_models.AcceptedBriefCompletionIdentity(
        "brief", reference.key, reference.revision, reference.selector, reference.content_sha256, reference.size_bytes
    )


def _publish_completion(
    work_root: Path,
    artifacts: ArtifactRepository,
    command: decision_models.CoveredCompleteCommand,
    context: _CompletionContext,
) -> (
    tuple[CompletionArtifacts, tuple[str, ...]]
    | DecisionFailure[Literal[DecisionFailureCode.TRANSITION_INPUT_INVALID]]
    | PublishedTransitionFailure
):
    attempt_id = str(command.action.capability.subject)
    attempt_root = work_root / "attempts" / attempt_id
    try:
        result_bytes = (attempt_root / "result.md").read_bytes()
        review_bytes = (attempt_root / "review.md").read_bytes()
    except OSError as error:
        return _unchanged(f"Cannot read current completion result.md and review.md: {error}", candidate=None)
    if hashlib.sha256(result_bytes).hexdigest() != command.value.result_sha256:
        return _unchanged("Current result.md does not match result_sha256.", candidate=None)
    if hashlib.sha256(review_bytes).hexdigest() != command.value.review_sha256:
        return _unchanged("Current review.md does not match review_sha256.", candidate=None)
    created: list[str] = []
    try:
        result_publication = _publish_artifact(
            artifacts,
            NewArtifact(
                work_models.ArtifactKind.RESULT,
                artifact_identity.artifact_key(
                    artifact_identity.CompletionAddress(
                        AttemptId(attempt_id), artifact_identity.CompletionRole.RESULT, 1
                    )
                ),
                1,
                ".md",
                result_bytes,
            ),
            created,
        )
        if isinstance(result_publication, PublishedTransitionFailure):
            return result_publication
        review_publication = _publish_artifact(
            artifacts,
            NewArtifact(
                work_models.ArtifactKind.EVIDENCE,
                artifact_identity.artifact_key(
                    artifact_identity.CompletionAddress(
                        AttemptId(attempt_id), artifact_identity.CompletionRole.REVIEW, 1
                    )
                ),
                1,
                ".md",
                review_bytes,
            ),
            created,
        )
        if isinstance(review_publication, PublishedTransitionFailure):
            return review_publication
        result = ResultArtifactRef(
            result_publication.reference.key,
            result_publication.reference.revision,
            result_publication.reference.selector,
            result_publication.reference.content_sha256,
            result_publication.reference.size_bytes,
        )
        review = _evidence_reference(review_publication.reference)
        package = work_brief_models.CompletionReviewPackage(
            "pinboard-completion-review-package/v2",
            context.brief.attempt_id,
            context.brief.item_id,
            str(command.value.candidate),
            command.value.evidence,
            str(command.value.reviewer_task_id),
            context.brief.accepted_scope,
            _accepted_completion_brief(context.attempt.brief_reference),
            work_brief_models.TerminalResultCompletionIdentity(
                "result",
                result.key,
                result.revision,
                result.selector,
                result.content_sha256,
                result.size_bytes,
            ),
            work_brief_models.FinalReviewCompletionIdentity(
                "evidence",
                review.key,
                review.revision,
                review.selector,
                review.content_sha256,
                review.size_bytes,
            ),
            context.checkpoint_coverage,
        )
        package_publication = _publish_artifact(
            artifacts,
            NewArtifact(
                work_models.ArtifactKind.EVIDENCE,
                artifact_identity.artifact_key(
                    artifact_identity.CompletionAddress(
                        AttemptId(attempt_id), artifact_identity.CompletionRole.PACKAGE, 1
                    )
                ),
                1,
                ".json",
                canonical_completion_review_package_bytes(package),
            ),
            created,
        )
        if isinstance(package_publication, PublishedTransitionFailure):
            return package_publication
    except ArtifactError as error:
        return _publication_failure(error, tuple(created))
    return (
        CompletionArtifacts(result, review, _evidence_reference(package_publication.reference)),
        tuple(created),
    )


def _landing_rejected(
    message: str,
    continuation: str,
    context: _CompletionContext,
    landed: work_models.LandedCompletionInput,
    retry: RetryDisposition,
) -> LandingRejection:
    return LandingRejection(
        DecisionFailure(
            DecisionFailureCode.TRANSITION_INPUT_INVALID,
            message,
            FailureDetails(
                observed=(
                    FailureFact("attempt_id", context.brief.attempt_id),
                    FailureFact("candidate_revision", context.review.candidate.snapshot.candidate),
                    FailureFact("candidate_review_ref_id", int(context.review.ready.reference.artifact_ref_id)),
                    FailureFact("target", landed.target),
                    FailureFact("pre_landing_revision", landed.pre_landing_revision),
                    FailureFact("landed_revision", landed.landed_revision),
                    FailureFact(
                        "pre_landing_depth", 1 if landed.target_depths is None else landed.target_depths.pre_landing
                    ),
                    FailureFact("landed_depth", 0 if landed.target_depths is None else landed.target_depths.landed),
                ),
                mismatches=(),
                retry=retry,
                effect=EffectDisposition.UNCHANGED,
                changed_surfaces=(),
                alternatives=(),
            ),
        ),
        continuation,
    )


def _verify_landing_completion(
    source_checkout: Path,
    store: ports.WorkStore,
    artifacts: ArtifactRepository,
    context: _CompletionContext,
    landed: work_models.LandedCompletionInput,
    actor_task_id: str,
) -> work_brief_models.CompletionLandingEvidence | LandingRejection:
    decisions = store.read_landing_decisions(context.attempt)
    if decisions is None:
        return _landing_rejected(
            f"Attempt '{context.attempt.attempt_id}' changed while selecting decisions for landing completion.",
            "Rediscover complete with pinboard_actions on the same attempt and roots.",
            context,
            landed,
            RetryDisposition.REFRESH_ACTION,
        )
    observation = review_operations.observe_landing_difference(
        source_checkout,
        context.review,
        target=landed.target,
        pre_landing_revision=landed.pre_landing_revision,
        landed_revision=landed.landed_revision,
        target_depths=landed.target_depths,
        decisions=decisions,
    )
    if isinstance(observation, DecisionFailure):
        return _landing_rejected(
            observation.message,
            "Confirm the exact local target and both full first-parent commits. Supply their target_depths from "
            "the local target tip, then rediscover complete with pinboard_actions using the same roots.",
            context,
            landed,
            RetryDisposition.CORRECT_INPUT,
        )
    difference_review = None
    if landed.difference_review_ref_id is not None:
        difference_review = review_operations.read_landing_review(
            store,
            artifacts,
            landed.difference_review_ref_id,
            observation.subject,
            context.brief.owner_task_id,
            actor_task_id,
        )
    if (landed.difference_review_ref_id is not None and difference_review is None) or (
        not observation.equivalent and difference_review is None
    ):
        return _landing_rejected(
            f"Landing '{landed.pre_landing_revision}' to '{landed.landed_revision}' has no matching independent "
            f"difference review for the current recorded decisions and diff SHA-256 {observation.subject.diff_sha256}.",
            "Call pinboard_review_job with kind 'observe-landing-difference', using attempt_id, "
            "candidate_review_ref_id, target, pre_landing_revision and landed_revision from observed and the same "
            "roots. Set target_depths.pre_landing to pre_landing_depth and target_depths.landed to landed_depth. "
            "Commission the difference review or record an exact externally commissioned review, then "
            "rediscover complete and supply its accepted artifact_ref_id as landed.difference_review_ref_id.",
            context,
            landed,
            RetryDisposition.CORRECT_INPUT,
        )
    return work_brief_models.CompletionLandingEvidence(
        landed.target,
        observation.target_revision,
        observation.target_depths,
        landed.pre_landing_revision,
        landed.landed_revision,
        observation.subject.diff_sha256,
        observation.subject.decisions,
        difference_review,
    )


def _publish_verified_completion(
    artifacts: ArtifactRepository,
    command: decision_models.CoveredCompleteCommand,
    context: _CompletionContext,
    landing: work_brief_models.CompletionLandingEvidence | None,
) -> (
    tuple[VerifiedCompletionArtifact, tuple[str, ...]]
    | DecisionFailure[Literal[DecisionFailureCode.TRANSITION_INPUT_INVALID]]
    | PublishedTransitionFailure
):
    snapshot = context.review.candidate
    snapshot_id = snapshot.receipt.artifact_ref_id
    if snapshot_id is None:
        return _unchanged(
            "The exact candidate receipt has no accepted snapshot reference.", candidate=str(command.value.candidate)
        )
    ready = context.review.ready.reference
    continued = context.review.continued_acceptance
    accounting = command.value.accounting
    package = work_brief_models.VerifiedCompletionReviewPackage(
        context.brief.attempt_id,
        context.brief.item_id,
        str(command.value.candidate),
        command.value.evidence,
        str(command.value.reviewer_task_id),
        context.brief.accepted_scope,
        _accepted_completion_brief(context.attempt.brief_reference),
        context.checkpoint_coverage,
        work_brief_models.AcceptedCompletionEvidence(int(snapshot_id), snapshot.reference.content_sha256),
        work_brief_models.AcceptedCompletionEvidence(int(ready.artifact_ref_id), ready.content_sha256),
        None if continued is None else int(continued),
        None if accounting is None else action_models.completion_accounting_payload(accounting),
        landing,
    )
    data = canonical_completion_review_package_bytes(package)
    address = artifact_identity.CompletionAddress(
        command.action.capability.subject, artifact_identity.CompletionRole.PACKAGE, 1
    )
    # Content-specific bytes from a losing compare-and-set cannot collide with the next corrected request.
    key = f"{artifact_identity.artifact_key(address)}-{hashlib.sha256(data).hexdigest()}"
    created: list[str] = []
    try:
        publication = _publish_artifact(
            artifacts, NewArtifact(work_models.ArtifactKind.EVIDENCE, key, 1, ".json", data), created
        )
    except ArtifactError as error:
        return _publication_failure(error, tuple(created))
    if isinstance(publication, PublishedTransitionFailure):
        return publication
    return (
        VerifiedCompletionArtifact(_evidence_reference(publication.reference), snapshot.receipt.committed_at),
        tuple(created),
    )


def _complete(
    source_checkout: Path,
    work_root: Path,
    store: ports.WorkStore,
    artifacts: ArtifactRepository,
    selected: SelectedArtifactTransition,
    command: decision_models.CoveredCompleteCommand,
    operation_time: datetime,
    read_authorization_time: Callable[[], datetime],
) -> ArtifactTransitionResult:
    if selected.actor_task_id is None or selected.actor_host_id is None:
        return _unchanged("Covered completion requires project task and host attribution.", candidate=None)
    if command.value.reviewer_task_id == selected.actor_task_id:
        return _unchanged("The completion reviewer must differ from the invoking task.", candidate=None)
    context = _completion_context(store, artifacts, command)
    if isinstance(context, DecisionFailure):
        return context
    if (
        failure := service.preflight_covered_completion(
            store,
            command,
            operation_time,
            actor_task_id=selected.actor_task_id,
            actor_host_id=selected.actor_host_id,
            transition_brief_identity=context.identity,
        )
    ) is not None:
        return failure
    local_cleanup = None
    landing = None
    if command.value.landed is not None:
        landing = _verify_landing_completion(
            source_checkout, store, artifacts, context, command.value.landed, str(selected.actor_task_id)
        )
        if isinstance(landing, LandingRejection):
            return landing
        local_cleanup = LocalCleanupPlan(
            context.review.candidate.snapshot.branch, command.value.landed.retain_local_resources
        )
    published = (
        _publish_verified_completion(artifacts, command, context, landing)
        if command.value.accounting is not None or landing is not None
        else _publish_completion(work_root, artifacts, command, context)
    )
    if isinstance(published, (DecisionFailure, PublishedTransitionFailure)):
        return published
    completion_artifacts, created = published
    try:
        result = service.decide_and_commit_covered_completion(
            store,
            command,
            operation_time,
            completion_artifacts,
            read_authorization_time=read_authorization_time,
            actor_task_id=selected.actor_task_id,
            actor_host_id=selected.actor_host_id,
            transition_brief_identity=context.identity,
        )
    except StorageError as error:
        if error.invariant_violation:
            raise
        return _publication_terminal_result(error, created, None)
    return _publication_terminal_result(result, created, local_cleanup)


def _validate_refresh_base_checkout(
    source_checkout: Path,
    context: query_models.NonterminalAttemptContextFacts,
    new_base_revision: str,
    candidate: str,
) -> DecisionResult[tuple[str, CurrentHeadCandidate], Literal[DecisionFailureCode.TRANSITION_INPUT_INVALID]]:
    if new_base_revision == context.base_revision:
        return _unchanged(
            "Base refresh requires a new_base_revision distinct from the current base_revision.",
            candidate=candidate,
        )
    try:
        if resolve_local_ref_revision(source_checkout, new_base_revision) != new_base_revision:
            return _unchanged(
                f"Cannot resolve local commit for new_base_revision '{new_base_revision}'.",
                candidate=candidate,
            )
        if not is_ancestor(source_checkout, context.base_revision, new_base_revision):
            return _unchanged(
                f"new_base_revision '{new_base_revision}' does not descend from current base "
                f"'{context.base_revision}'.",
                candidate=candidate,
            )
        branch, _ = observe_checkout_identity(source_checkout)
        if branch != context.branch:
            return _unchanged("Base refresh requires the attempt's exact branch.", candidate=candidate)
        observed_commit = read_current_head_candidate(
            source_checkout, candidate, new_base_revision, excluded_untracked_paths=()
        )
    except RootError as error:
        return _unchanged(f"Cannot observe the base-refreshed checkout: {error}", candidate=candidate)
    match observed_commit:
        case CurrentHeadCandidate():
            return branch, observed_commit
        case DifferentHeadCandidate():
            return _unchanged(
                "Base refresh requires a clean commit candidate matching the exact current HEAD.",
                candidate=candidate,
            )
        case DirtyHeadCandidate():
            return _unchanged(
                "Base refresh requires a clean working tree for the commit candidate.",
                candidate=candidate,
            )
        case _ as unreachable:
            assert_never(unreachable)


def _validate_refresh_base_cross_boundary(
    source_checkout: Path,
    store: ports.WorkStore,
    artifacts: ArtifactRepository,
    context: query_models.NonterminalAttemptContextFacts,
    brief: work_brief_models.WorkBrief,
    new_base_revision: str,
    candidate: str,
) -> DecisionFailure[Literal[DecisionFailureCode.TRANSITION_INPUT_INVALID]] | None:
    if not isinstance(brief.checkpoint, work_brief_models.CrossBoundaryCheckpoint):
        return None
    authority_failure = validate_reviewed_authority_digests(
        partial(select_base_brief_source, source_checkout, new_base_revision),
        brief.checkpoint.reviewed_authorities,
    )
    recovery = (
        "Use return-for-correction, then pinboard_brief_draft_export with the updated base_revision and "
        "refreshed reviewed_authorities. Use pinboard_brief_publish_file, obtain independent brief review, "
        "then use rebind-attempt, submit-review, and obtain fresh candidate review."
    )
    match authority_failure:
        case None:
            pass
        case work_brief_models.ReviewedAuthoritySelectionFailure(
            authority_id=authority_id,
            selector=selector,
            reason=reason,
        ):
            return _unchanged(
                f"Cannot read reviewed authority '{authority_id}' ('{selector}') at new base "
                f"'{new_base_revision}': {reason} {recovery}",
                candidate=candidate,
            )
        case work_brief_models.ReviewedAuthorityDigestMismatch(
            authority_id=authority_id,
            selector=selector,
            expected_sha256=expected_sha256,
            observed_sha256=observed_sha256,
        ):
            return DecisionFailure(
                DecisionFailureCode.TRANSITION_INPUT_INVALID,
                f"Reviewed authority '{authority_id}' ('{selector}') changed at new base "
                f"'{new_base_revision}'. {recovery}",
                FailureDetails(
                    observed=(
                        FailureFact("candidate", candidate),
                        FailureFact("new_base_revision", new_base_revision),
                        FailureFact("authority_id", authority_id),
                        FailureFact("selector", selector),
                    ),
                    mismatches=(
                        FailureMismatch(f"reviewed_authority:{authority_id}", expected_sha256, observed_sha256),
                    ),
                    retry=RetryDisposition.CORRECT_INPUT,
                    effect=EffectDisposition.UNCHANGED,
                    changed_surfaces=(),
                    alternatives=(),
                ),
            )
        case _ as unreachable:
            assert_never(unreachable)
    if (
        context.work_item.route_facts is None
        or context.work_item.route_facts.size_class.requires_cross_boundary_brief_review
    ):
        verified = _verify_bound_cross_boundary_review(
            store,
            artifacts,
            context,
            brief,
            candidate=candidate,
            missing_message="Base refresh requires an accepted ready brief review binding for this cross-boundary brief.",
            invalid_prefix="The prior ready brief review is invalid",
        )
        if isinstance(verified, DecisionFailure):
            return verified
    return None


def _verify_refresh_prior_review(
    store: ports.WorkStore,
    artifacts: ArtifactRepository,
    context: query_models.NonterminalAttemptContextFacts,
    prior_candidate_review_ref_id: ArtifactRefId,
    candidate: str,
) -> DecisionFailure[Literal[DecisionFailureCode.TRANSITION_INPUT_INVALID]] | None:
    verified_review = review_operations.verify_commissioned_ready_review_by_id(
        store, artifacts, attempt_id=context.attempt_id, review_ref_id=prior_candidate_review_ref_id
    )
    if isinstance(verified_review, DecisionFailure):
        return _unchanged(verified_review.message, candidate=candidate)
    current_snapshot = store.read_candidate_snapshot_context(context.attempt_id)
    if (
        verified_review.review.candidate != context.candidate_revision
        or verified_review.brief_reference.content_sha256 != context.brief_reference.content_sha256
        or current_snapshot is None
        or verified_review.snapshot_reference.content_sha256 != current_snapshot.reference.content_sha256
    ):
        return _unchanged(
            f"Prior candidate review {prior_candidate_review_ref_id} does not cover the current protected "
            f"candidate '{context.candidate_revision}' and accepted brief.",
            candidate=candidate,
        )
    return None


def _refresh_base(
    source_checkout: Path,
    store: ports.WorkStore,
    artifacts: ArtifactRepository,
    selected: SelectedArtifactTransition,
    command: decision_models.RefreshBaseCommand,
    operation_time: datetime,
    read_authorization_time: Callable[[], datetime],
) -> ArtifactTransitionResult:
    attempt_id = command.action.capability.subject
    value = command.value
    candidate = str(value.candidate)
    context = store.read_attempt_context(attempt_id)
    if (
        not isinstance(context, query_models.NonterminalAttemptContextFacts)
        or context.state != work_models.AttemptState.REVIEW
        or context.candidate_revision is None
    ):
        return _unchanged(
            "Base refresh requires an attempt in review with an exact protected candidate.", candidate=candidate
        )
    brief = _read_current_attempt_brief(artifacts, context)
    if isinstance(brief, DecisionFailure):
        return brief
    if (
        prior_failure := _verify_refresh_prior_review(
            store, artifacts, context, value.prior_candidate_review_ref_id, candidate
        )
    ) is not None:
        return prior_failure
    checked = _validate_refresh_base_checkout(source_checkout, context, value.new_base_revision, candidate)
    if isinstance(checked, DecisionFailure):
        return checked
    branch, observed_commit = checked
    if (failure := validate_current_brief_definition(store, brief)) is not None:
        return _unchanged(failure.message, candidate=candidate)
    if (
        isinstance(brief, work_brief_models.WorkBrief)
        and (
            cb_failure := _validate_refresh_base_cross_boundary(
                source_checkout, store, artifacts, context, brief, value.new_base_revision, candidate
            )
        )
        is not None
    ):
        return cb_failure
    refreshed_brief = msgspec.structs.replace(
        brief, artifact_revision=brief.artifact_revision + 1, base_revision=value.new_base_revision
    )
    refreshed_brief_bytes = canonical_work_brief_bytes(refreshed_brief)
    existing_brief = store.read_artifact_reference(
        work_models.ArtifactKind.BRIEF, refreshed_brief.attempt_id, refreshed_brief.artifact_revision
    )
    if (
        existing_brief is not None
        and existing_brief.content_sha256 != hashlib.sha256(refreshed_brief_bytes).hexdigest()
    ):
        return _unchanged(
            f"Brief revision {refreshed_brief.artifact_revision} for '{refreshed_brief.attempt_id}' already exists "
            "with different bytes.",
            candidate=candidate,
        )
    snapshot = candidate_snapshots.CommitCandidateSnapshot(
        "pinboard-candidate-snapshot/v1",
        str(context.attempt_id),
        str(context.work_item_id),
        candidate,
        branch,
        value.new_base_revision,
        value.new_base_revision,
        operation_time.isoformat(),
        observed_commit.diff,
    )
    created: list[str] = []
    brief_publication = _publish_artifact(
        artifacts,
        NewArtifact(
            work_models.ArtifactKind.BRIEF,
            refreshed_brief.attempt_id,
            refreshed_brief.artifact_revision,
            ".json",
            refreshed_brief_bytes,
        ),
        created,
    )
    if isinstance(brief_publication, PublishedTransitionFailure):
        return brief_publication
    snapshot_publication = _publish_artifact(
        artifacts,
        NewArtifact(
            work_models.ArtifactKind.EVIDENCE,
            candidate_snapshots.candidate_snapshot_key(snapshot),
            1,
            ".json",
            candidate_snapshots.canonical_candidate_snapshot_bytes(snapshot),
        ),
        created,
    )
    if isinstance(snapshot_publication, PublishedTransitionFailure):
        return snapshot_publication
    brief_ref = ArtifactRef(
        work_models.ArtifactKind.BRIEF,
        brief_publication.reference.key,
        brief_publication.reference.revision,
        brief_publication.reference.selector,
        brief_publication.reference.content_sha256,
        brief_publication.reference.size_bytes,
    )
    snapshot_ref = EvidenceArtifactRef(
        snapshot_publication.reference.key,
        snapshot_publication.reference.revision,
        snapshot_publication.reference.selector,
        snapshot_publication.reference.content_sha256,
        snapshot_publication.reference.size_bytes,
    )
    try:
        result = service.decide_and_commit_refresh_base(
            store,
            command,
            operation_time,
            brief_ref,
            snapshot_ref,
            snapshot.schema,
            transition_brief_identity=current_attempt_work_brief_identity(brief, context.brief_artifact_ref_id),
            actor_task_id=selected.actor_task_id,
            actor_host_id=selected.actor_host_id,
            read_authorization_time=read_authorization_time,
        )
    except StorageError as error:
        if error.invariant_violation:
            raise
        return _publication_terminal_result(error, tuple(created), None)
    return _publication_terminal_result(result, tuple(created), None)


def execute_artifact_transition(
    source_checkout: Path,
    work_root: Path,
    store: ports.WorkStore,
    artifacts: ArtifactRepository,
    selected: SelectedArtifactTransition,
    operation_time: datetime,
    read_authorization_time: Callable[[], datetime],
) -> ArtifactTransitionResult:
    """Revalidate and retry once when the exact transition write is known to have rolled back."""

    def execute() -> ArtifactTransitionResult:
        return _execute_artifact_transition(
            source_checkout, work_root, store, artifacts, selected, operation_time, read_authorization_time
        )

    first = execute()
    if not isinstance(first, PublishedTransitionFailure) or first.details.retry != RetryDisposition.RETRY_SAME_INPUT:
        return first
    selectors = tuple(fact.value for fact in first.details.observed if isinstance(fact.value, str))
    try:
        second = execute()
    except (StorageError, ArtifactError) as error:
        if not selectors or (
            error.invariant_violation
            if isinstance(error, StorageError)
            else error.code == ArtifactErrorCode.STORAGE_INVARIANT_VIOLATION
        ):
            raise
        # A read or verification failure during re-entry cannot grant another write retry.
        return _published_failure(error.code.value, str(error), selectors, storage_error=None)
    match second:
        case ArtifactTransitionSuccess(published_selectors=created):
            return replace(second, published_selectors=tuple(dict.fromkeys((*selectors, *created))))
        case PublishedTransitionFailure(details=details):
            if not selectors:
                return second
            return replace(
                second,
                details=replace(
                    details,
                    observed=tuple(dict.fromkeys((*first.details.observed, *details.observed))),
                    effect=EffectDisposition.COMMITTED,
                    changed_surfaces=(ChangedSurface.IMMUTABLE_ARTIFACT,),
                ),
            )
        case DecisionFailure():
            return _committed_decision_failure(second, selectors) if selectors else second
        case LandingRejection(failure=failure):
            return _committed_decision_failure(failure, selectors) if selectors else second
        case _ as unreachable:
            assert_never(unreachable)


def _execute_artifact_transition(
    source_checkout: Path,
    work_root: Path,
    store: ports.WorkStore,
    artifacts: ArtifactRepository,
    selected: SelectedArtifactTransition,
    operation_time: datetime,
    read_authorization_time: Callable[[], datetime],
) -> ArtifactTransitionResult:
    match selected.command:
        case decision_models.SubmitReviewCommand() as command:
            return _submit_review(source_checkout, store, artifacts, command, operation_time, read_authorization_time)
        case decision_models.RefreshBaseCommand() as command:
            return _refresh_base(
                source_checkout, store, artifacts, selected, command, operation_time, read_authorization_time
            )
        case decision_models.AcceptCheckpointCommand() as command:
            return _accept_checkpoint(
                work_root, store, artifacts, selected, command, operation_time, read_authorization_time
            )
        case decision_models.CoveredCompleteCommand() as command:
            return _complete(
                source_checkout, work_root, store, artifacts, selected, command, operation_time, read_authorization_time
            )
        case _ as unreachable:
            assert_never(unreachable)
