"""Compose shared lifecycle selection with checkout and artifact adapters."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Literal, assert_never

from pinboard.adapters import base_sync, early_continuations, review_diff_shape, review_operations
from pinboard.adapters.artifact_repository import ArtifactRepository
from pinboard.adapters.files.brief_sources import select_base_brief_source
from pinboard.adapters.files.root import classify_checkout, observe_checkout_identity
from pinboard.adapters.transition_input import (
    ParsedTransitionInput,
    PendingActivation,
    PendingAmendment,
    PendingReturnForCorrection,
    TransitionInputFailure,
    parse_transition_input,
)
from pinboard.application import (
    action_models,
    actions,
    artifact_publication,
    brief_review_lineage,
    checkpoint_packages,
    diff_shape,
    ports,
    query_models,
    service,
    stored_state,
    work_brief_models,
)
from pinboard.application.artifacts import NewArtifact, WorkBriefIdentity
from pinboard.application.mutation_models import CommittedEffect, PreparedRebindReviewEvidence
from pinboard.application.service import TransitionFailureCode
from pinboard.application.work_briefs import (
    decode_attempt_brief,
    decode_canonical_accepted_brief,
    read_selected_work_brief_identity,
    validate_executable_work_brief,
    validate_reviewed_authority_digests,
)
from pinboard.domain import decision_models, return_decisions, routing, work_models
from pinboard.domain.errors import (
    DecisionFailure,
    DecisionFailureCode,
    DecisionResult,
    EffectDisposition,
    FailureDetails,
    FailureMismatch,
    RetryDisposition,
)
from pinboard.domain.identifiers import ActionId, ArtifactRefId, AttemptId, CandidateId, HostId, LeaseId, TaskId

type ProposedReturnFailureCode = Literal[
    DecisionFailureCode.ACTION_NOT_AVAILABLE,
    DecisionFailureCode.ATTEMPT_LEASE_REQUIRED,
    DecisionFailureCode.ROUTE_CLASSIFICATION_REQUIRED,
    DecisionFailureCode.TRANSITION_INPUT_INVALID,
]


@dataclass(frozen=True, slots=True)
class TransitionReceipt:
    role: decision_models.MutationRole
    action_id: ActionId
    subject_revision: str
    lease_id: LeaseId | None
    generation: int
    actor_task_id: TaskId | None
    actor_host_id: HostId | None


@dataclass(frozen=True, slots=True)
class SelectedDirectTransition:
    command: decision_models.DirectTransitionCommand
    actor_task_id: TaskId | None
    actor_host_id: HostId | None
    rebind_review_evidence: PreparedRebindReviewEvidence | None


@dataclass(frozen=True, slots=True)
class _BoundRebind:
    command: decision_models.RebindAttemptCommand
    witness: brief_review_lineage.BaseSyncReviewEvidence


@dataclass(frozen=True, slots=True)
class SelectedArtifactTransition:
    command: decision_models.ArtifactSensitiveCommand
    actor_task_id: TaskId | None
    actor_host_id: HostId | None


def _input_failure(
    message: str, mismatches: tuple[FailureMismatch, ...]
) -> DecisionFailure[Literal[DecisionFailureCode.TRANSITION_INPUT_INVALID]]:
    return DecisionFailure(
        DecisionFailureCode.TRANSITION_INPUT_INVALID,
        message,
        FailureDetails(
            observed=(),
            mismatches=mismatches,
            retry=RetryDisposition.CORRECT_INPUT,
            effect=EffectDisposition.UNCHANGED,
            changed_surfaces=(),
            alternatives=(),
        ),
    )


def resolve_activation(
    source_checkout: Path,
    store: ports.EvidenceSelectionSnapshot,
    pending: PendingActivation,
) -> DecisionResult[decision_models.ActivateCommand, Literal[DecisionFailureCode.TRANSITION_INPUT_INVALID]]:
    action = pending.action
    decoded = pending.payload
    artifact_ref_id = ArtifactRefId(decoded.brief_artifact_ref_id)
    reference = store.read_artifact_reference_by_id(artifact_ref_id)
    if reference is None or reference.kind != work_models.ArtifactKind.BRIEF:
        return _input_failure("Activation requires one existing brief artifact reference.", ())
    brief = decode_canonical_accepted_brief(store.read(reference))
    if isinstance(brief, work_brief_models.WorkBriefFailure):
        return _input_failure(f"The selected brief artifact is invalid: {brief.message}", ())
    if (failure := validate_executable_work_brief(store, brief, classify_checkout(source_checkout))) is not None:
        return _input_failure(f"The selected brief cannot authorize activation: {failure.message}", ())
    preparation = action.capability.preparation_authority
    if preparation is None:
        return _input_failure("Activation requires exact live preparation authority.", ())
    identity_mismatches = tuple(
        mismatch
        for mismatch in (
            FailureMismatch("item_id", str(action.capability.subject), brief.item_id),
            FailureMismatch("owner_task_id", str(preparation.task_id), brief.owner_task_id),
        )
        if mismatch.expected != mismatch.observed
    )
    if identity_mismatches:
        return _input_failure(
            "The selected brief item and owner must match the activate action and preparer.",
            identity_mismatches,
        )
    branch, revision = observe_checkout_identity(source_checkout)
    checkout_mismatches = tuple(
        mismatch
        for mismatch in (
            FailureMismatch("branch", brief.branch, branch),
            FailureMismatch("base_revision", brief.base_revision, revision),
        )
        if mismatch.expected != mismatch.observed
    )
    if checkout_mismatches:
        return _input_failure(
            "The selected source checkout does not match the accepted brief branch and base revision.",
            checkout_mismatches,
        )
    if isinstance(brief, work_brief_models.WorkBrief) and isinstance(
        brief.checkpoint, work_brief_models.CrossBoundaryCheckpoint
    ):
        authority_failure = validate_reviewed_authority_digests(
            partial(select_base_brief_source, source_checkout, brief.base_revision),
            brief.checkpoint.reviewed_authorities,
        )
        match authority_failure:
            case None:
                pass
            case work_brief_models.ReviewedAuthoritySelectionFailure(
                authority_id=authority_id,
                selector=selector,
                reason=reason,
            ):
                return _input_failure(
                    f"Cannot read reviewed authority '{authority_id}' ('{selector}') at accepted base "
                    f"'{brief.base_revision}': {reason} "
                    "Publish a corrected brief citing only sources present at the accepted base (or advance the base "
                    "revision first), then retry activation while the item stays ready and your preparation claim "
                    "remains live.",
                    (),
                )
            case work_brief_models.ReviewedAuthorityDigestMismatch(
                authority_id=authority_id,
                selector=selector,
                expected_sha256=expected_sha256,
                observed_sha256=observed_sha256,
            ):
                return _input_failure(
                    f"Reviewed authority '{authority_id}' ('{selector}') at accepted base '{brief.base_revision}' "
                    "does not match the reviewed digest. "
                    "Re-review the authority at the accepted base and publish a corrected brief, then retry activation "
                    "while the item stays ready and your preparation claim remains live.",
                    (FailureMismatch(f"reviewed_authority:{authority_id}", expected_sha256, observed_sha256),),
                )
            case _ as unreachable:
                assert_never(unreachable)
    return decision_models.ActivateCommand(
        action,
        work_models.ActivateInput(
            AttemptId(brief.attempt_id),
            brief.branch,
            brief.base_revision,
            brief.owner_task_id,
            artifact_ref_id,
        ),
    )


def resolve_amendment(
    store: ports.WorkStore,
    artifacts: ArtifactRepository,
    pending: PendingAmendment,
) -> DecisionResult[decision_models.RecordAmendmentCommand, Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE]]:
    action = pending.action
    decoded = pending.payload
    observed = review_operations.observe_amendment_review(store, artifacts, action.capability.subject)
    if isinstance(observed, DecisionFailure):
        return observed
    cleared, carried = observed
    return decision_models.RecordAmendmentCommand(
        action,
        work_models.RecordAmendmentInput(
            decoded.amendment_class, decoded.change, decoded.reason, decoded.human_decision, cleared, carried
        ),
    )


def resolve_return_for_correction(
    source_checkout: Path,
    store: ports.WorkStore,
    artifacts: ArtifactRepository,
    pending: PendingReturnForCorrection,
) -> DecisionResult[
    decision_models.ReturnForCorrectionCommand,
    Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE, DecisionFailureCode.TRANSITION_INPUT_INVALID],
]:
    action = pending.action
    decoded = pending.payload
    consolidation_decision = (
        None
        if decoded.consolidation_decision is None
        else action_models.consolidation_decision_from_payload(decoded.consolidation_decision)
    )
    human_continue = (
        None
        if decoded.human_continue is None
        else action_models.human_correction_continue_from_payload(decoded.human_continue)
    )
    history = _observe_correction_return_history(source_checkout, store, artifacts, action.capability.subject)
    if isinstance(history, DecisionFailure):
        return history
    return decision_models.ReturnForCorrectionCommand(
        action, work_models.ReturnForCorrectionInput(decoded.reason, consolidation_decision, human_continue, history)
    )


@dataclass(frozen=True, slots=True)
class ProposedCorrectionReturn:
    candidate: CandidateId
    assessment: return_decisions.CorrectionReturnAssessment


def preview_correction_return(
    source_checkout: Path,
    store: ports.WorkStore,
    artifacts: ArtifactRepository,
    attempt_id: AttemptId,
    subject_revision: str,
    proposed: work_models.ReturnConsolidationDecision | None,
    observed_at: datetime,
) -> DecisionResult[ProposedCorrectionReturn, ProposedReturnFailureCode]:
    """Observe the writer's return evidence while the selected project action still protects the same review."""

    before = _select_proposed_return(store, attempt_id, subject_revision, observed_at)
    if isinstance(before, DecisionFailure):
        return before
    history = _observe_correction_return_history(source_checkout, store, artifacts, attempt_id)
    after = _select_proposed_return(store, attempt_id, subject_revision, observed_at)
    if isinstance(after, DecisionFailure):
        return after
    if before != after:
        return DecisionFailure(
            DecisionFailureCode.ACTION_NOT_AVAILABLE, "The protected candidate changed during the proposed read.", None
        )
    if isinstance(history, DecisionFailure):
        return history
    return ProposedCorrectionReturn(after, return_decisions.assess_correction_return(history, proposed))


def _select_proposed_return(
    store: ports.WorkStore, attempt_id: AttemptId, subject_revision: str, observed_at: datetime
) -> DecisionResult[
    CandidateId,
    Literal[
        DecisionFailureCode.ACTION_NOT_AVAILABLE,
        DecisionFailureCode.ATTEMPT_LEASE_REQUIRED,
        DecisionFailureCode.ROUTE_CLASSIFICATION_REQUIRED,
    ],
]:
    selected = actions.select_current_actions(
        store,
        decision_models.Role.PROJECT,
        observed_at=observed_at,
        lease_id=None,
        generation=None,
        selection=ActionId(f"return-for-correction:{attempt_id}"),
    )
    if isinstance(selected, routing.RouteClassificationRequired):
        return selected.failure()
    if isinstance(selected, DecisionFailure):
        return selected
    action = selected.actions[0]
    attempt = selected.snapshot.attempt(attempt_id)
    if not isinstance(action, decision_models.ReturnForCorrectionAction) or attempt is None:
        return DecisionFailure(
            DecisionFailureCode.ACTION_NOT_AVAILABLE, "The exact project correction return is unavailable.", None
        )
    if (failure := _validate_action_revision(action.capability.subject_revision, subject_revision)) is not None:
        return failure
    if attempt.protected_candidate_revision is None:
        return DecisionFailure(
            DecisionFailureCode.ACTION_NOT_AVAILABLE, "There is no exact protected candidate to return.", None
        )
    return attempt.protected_candidate_revision


def _reason_headline(reason: str | None) -> str | None:
    headline = next((line.strip() for line in (reason or "").splitlines() if line.strip()), None)
    if headline is not None and len(headline) > 200:
        return f"{headline[:199]}…"
    return headline


def _observe_correction_return_history(
    source_checkout: Path, store: ports.WorkStore, artifacts: ArtifactRepository, attempt_id: AttemptId
) -> DecisionResult[
    work_models.CorrectionReturnHistory,
    Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE, DecisionFailureCode.TRANSITION_INPUT_INVALID],
]:
    with store.evidence_snapshot() as snapshot:
        context = snapshot.read_proposed_correction_return(attempt_id)
        if context is None:
            return DecisionFailure(
                DecisionFailureCode.ACTION_NOT_AVAILABLE, "The attempt for this correction return is unavailable.", None
            )
        rounds: list[work_models.CommittedCorrectionReturn] = []
        recent_returned_candidates: list[str | None] = []
        for index, round_facts in enumerate(context.returned_rounds):
            receipt = round_facts.receipt
            if receipt.input_schema == "decision/v1":
                historical = checkpoint_packages.read_historical_receipt_outcome(
                    receipt.outcome_schema, bytes(receipt.outcome_payload)
                )
                reason = None if historical is None else historical.evidence
                rounds.append(
                    work_models.CommittedCorrectionReturn(receipt.history_id, _reason_headline(reason), "unavailable")
                )
                if index < 2:
                    # Legacy outcome candidates cannot prove the identity of a canonical correction snapshot.
                    recent_returned_candidates.append(None)
                continue
            returned = checkpoint_packages.decode_correction_receipt(receipt, attempt_id)
            if isinstance(returned, DecisionFailure):
                return DecisionFailure(DecisionFailureCode.TRANSITION_INPUT_INVALID, returned.message, returned.details)
            rounds.append(
                work_models.CommittedCorrectionReturn(
                    receipt.history_id, _reason_headline(returned.outcome.evidence), returned.consolidation_decision
                )
            )
            if index < 2:
                recent_returned_candidates.append(returned.outcome.candidate)
        summary, repeated_paths = review_diff_shape.observe_proposed_correction_return(
            source_checkout, snapshot.read, context, tuple(recent_returned_candidates)
        )
        diagnostic_summary = diff_shape.format_diff_shape_summary(summary).lstrip("\n").removeprefix("- ")
        return work_models.CorrectionReturnHistory(
            tuple(reversed(rounds)),
            repeated_paths,
            diagnostic_summary,
            base_sync.has_ready_review(artifacts.work_root, snapshot, attempt_id),
        )


def _validate_bound_schema(
    data: bytes,
) -> DecisionFailure[Literal[DecisionFailureCode.TRANSITION_INPUT_INVALID]] | None:
    original = decode_canonical_accepted_brief(data)
    if isinstance(original, work_brief_models.WorkBriefFailure):
        return _input_failure(original.message, ())
    return None


def _reviewed_rebind_candidate(
    store: ports.EvidenceSelectionSnapshot,
    attempt: query_models.NonterminalAttemptContextFacts,
    value: work_models.RebindAttemptInput,
) -> str | None:
    if value.early_landing is not None or value.base_revision == attempt.base_revision:
        return None
    _, continued = store.read_active_routing(attempt)
    ready = review_operations.applicable_continued_review(store, store, attempt, continued)
    return None if ready is None else ready.review.candidate


def _observe_brief_checkout(
    source_checkout: Path,
    work_root: Path,
    store: ports.EvidenceSelectionSnapshot,
    command: decision_models.TransitionCommand,
    brief: work_brief_models.AcceptedBrief,
) -> DecisionResult[
    tuple[work_models.CheckoutSelection, decision_models.TransitionCommand],
    Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE, DecisionFailureCode.TRANSITION_INPUT_INVALID],
]:
    """Classify the checkout and observe the Git and review evidence needed to rebind."""

    if not isinstance(command, decision_models.RebindAttemptCommand) or not isinstance(
        attempt := store.read_attempt_context(command.action.capability.subject),
        query_models.NonterminalAttemptContextFacts,
    ):
        return classify_checkout(source_checkout), command
    proof = base_sync.observe_base_sync(work_root, store, attempt, command.value.brief_artifact_ref_id, brief)
    if isinstance(proof, DecisionFailure):
        return proof
    reviewed = proof.candidate if proof is not None else _reviewed_rebind_candidate(store, attempt, command.value)
    return early_continuations.prepare_rebind(
        source_checkout, store, store, attempt, replace(command, base_sync=proof), reviewed
    )


def _resume_with_bound_brief(
    source_checkout: Path,
    store: ports.EvidenceSelectionSnapshot,
    command: decision_models.ResumeCommand,
    attempt: query_models.ItemStatusAttemptFacts,
) -> DecisionResult[decision_models.ResumeCommand, Literal[DecisionFailureCode.TRANSITION_INPUT_INVALID]]:
    brief = decode_attempt_brief(attempt, attempt.brief_reference, store)
    if isinstance(brief, work_brief_models.WorkBriefFailure):
        return _input_failure(brief.message, ())
    if (
        command.value.brief_artifact_ref_id is not None
        and (failure := validate_executable_work_brief(store, brief, classify_checkout(source_checkout))) is not None
    ):
        return _input_failure(f"The selected brief cannot authorize resume: {failure.message}", ())
    return command


def _bind_transition_brief(
    source_checkout: Path,
    work_root: Path,
    store: ports.EvidenceSelectionSnapshot,
    command: decision_models.TransitionCommand,
) -> DecisionResult[
    decision_models.TransitionCommand | _BoundRebind,
    Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE, DecisionFailureCode.TRANSITION_INPUT_INVALID],
]:
    match command:
        case decision_models.ResumeCommand(action=action, value=value):
            reference_id = value.brief_artifact_ref_id
            held = store.read_item_status(action.capability.subject)
            if (
                held is not None
                and held.attempts
                and reference_id in (None, held.attempts[0].brief_reference.artifact_ref_id)
            ):
                return _resume_with_bound_brief(source_checkout, store, command, held.attempts[0])
            if reference_id is None:
                return command
            operation = "resume"
        case decision_models.AcceptReviewAndContinueCommand() | decision_models.CompleteCommand():
            attempt = store.read_attempt_context(command.action.capability.subject)
            if not isinstance(attempt, query_models.NonterminalAttemptContextFacts):
                return command
            return _validate_bound_schema(store.read(attempt.brief_reference)) or command
        case decision_models.RebindAttemptCommand(value=value):
            reference_id = value.brief_artifact_ref_id
            operation = "rebind"
        case (
            decision_models.ActivateCommand()
            | decision_models.PauseCommand()
            | decision_models.BlockCommand()
            | decision_models.CloseCommand()
            | decision_models.ReturnForCorrectionCommand()
            | decision_models.RecordAmendmentCommand()
            | decision_models.RecordReplacementCommand()
            | decision_models.BlockWorkItemCommand()
            | decision_models.MergeProposalCommand()
            | decision_models.RetainTemporarilyCommand()
            | decision_models.ReviseWorkItemCommand()
            | decision_models.RejectProposalCommand()
            | decision_models.AcceptCheckpointCommand()
            | decision_models.CoveredCompleteCommand()
            | decision_models.RefreshBaseCommand()
            | decision_models.SubmitReviewCommand()
        ):
            return command
        case _ as unreachable:
            assert_never(unreachable)
    reference = store.read_artifact_reference_by_id(reference_id)
    if reference is None or reference.kind != work_models.ArtifactKind.BRIEF:
        return _input_failure(f"The {operation} operation requires one existing brief artifact reference.", ())
    brief = decode_canonical_accepted_brief(store.read(reference))
    if isinstance(brief, work_brief_models.WorkBriefFailure):
        return _input_failure(f"The selected brief artifact is invalid: {brief.message}", ())
    observed = _observe_brief_checkout(source_checkout, work_root, store, command, brief)
    if isinstance(observed, DecisionFailure):
        return observed
    checkout, command = observed
    if (failure := validate_executable_work_brief(store, brief, checkout)) is not None:
        return _input_failure(f"The selected brief cannot authorize {operation}: {failure.message}", ())
    return _with_rebind_review_evidence(store, command, reference, brief)


def _with_rebind_review_evidence(
    store: ports.EvidenceSelectionSnapshot,
    command: decision_models.TransitionCommand,
    reference: stored_state.ArtifactReference,
    brief: work_brief_models.AcceptedBrief,
) -> decision_models.TransitionCommand | _BoundRebind:
    if (
        isinstance(command, decision_models.RebindAttemptCommand)
        and (witness := base_sync.observe_rebind_review_evidence(store, command, reference, brief)) is not None
    ):
        return _BoundRebind(command, witness)
    return command


def _validate_action_revision(
    current: str, supplied: str
) -> DecisionFailure[Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE]] | None:
    if current == supplied:
        return None
    return DecisionFailure(
        DecisionFailureCode.ACTION_NOT_AVAILABLE,
        "The action subject changed after this action was selected.",
        FailureDetails(
            observed=(),
            mismatches=(FailureMismatch("subject_revision", current, supplied),),
            retry=RetryDisposition.REFRESH_ACTION,
            effect=EffectDisposition.UNCHANGED,
            changed_surfaces=(),
            alternatives=(),
        ),
    )


def select_transition(
    source_checkout: Path,
    store: ports.WorkStore,
    artifacts: ArtifactRepository,
    receipt: TransitionReceipt,
    payload: bytes | action_models.InputPayload,
    observed_at: datetime,
) -> DecisionResult[
    SelectedDirectTransition | SelectedArtifactTransition,
    Literal[
        DecisionFailureCode.ACTION_NOT_AVAILABLE,
        DecisionFailureCode.ACTION_NOT_MUTATING,
        DecisionFailureCode.ATTEMPT_LEASE_REQUIRED,
        DecisionFailureCode.ROUTE_CLASSIFICATION_REQUIRED,
        DecisionFailureCode.TRANSITION_INPUT_INVALID,
    ],
]:
    """Select one exact current receipt and decode its exact leaf payload."""

    selected = actions.select_current_actions(
        store,
        receipt.role,
        observed_at=observed_at,
        lease_id=receipt.lease_id,
        generation=receipt.generation,
        selection=receipt.action_id,
    )
    if isinstance(selected, routing.RouteClassificationRequired):
        return selected.failure()
    if isinstance(selected, DecisionFailure):
        return selected
    action = selected.actions[0]
    capability = action.capability
    if not isinstance(capability, decision_models.MutationActionCapability):
        return DecisionFailure(
            DecisionFailureCode.ACTION_NOT_MUTATING,
            f"Action '{receipt.action_id}' is not a canonical transition.",
            None,
        )
    if (failure := _validate_action_revision(capability.subject_revision, receipt.subject_revision)) is not None:
        return failure
    decoded: ParsedTransitionInput | TransitionInputFailure = parse_transition_input(action, payload)
    if isinstance(decoded, TransitionInputFailure):
        return DecisionFailure(decoded.code, decoded.message, decoded.details)
    command: (
        decision_models.TransitionCommand
        | DecisionFailure[
            Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE, DecisionFailureCode.TRANSITION_INPUT_INVALID]
        ]
    )
    if isinstance(decoded, PendingActivation):
        with store.evidence_snapshot() as snapshot:
            command = resolve_activation(source_checkout, snapshot, decoded)
    elif isinstance(decoded, PendingAmendment):
        command = resolve_amendment(store, artifacts, decoded)
    elif isinstance(decoded, PendingReturnForCorrection):
        command = resolve_return_for_correction(source_checkout, store, artifacts, decoded)
    else:
        command = decoded
    if isinstance(command, DecisionFailure):
        return command
    with store.evidence_snapshot() as snapshot:
        bound = _bind_transition_brief(source_checkout, artifacts.work_root, snapshot, command)
    if isinstance(bound, DecisionFailure):
        return bound
    return _selected_bound_transition(bound, receipt, artifacts)


def _selected_bound_transition(
    bound: decision_models.TransitionCommand | _BoundRebind,
    receipt: TransitionReceipt,
    artifacts: ArtifactRepository,
) -> SelectedDirectTransition | SelectedArtifactTransition:
    if isinstance(bound, _BoundRebind):
        witness = bound.witness
        prepared = artifacts.prepare(
            NewArtifact(
                work_models.ArtifactKind.EVIDENCE,
                brief_review_lineage.evidence_key(witness.replacement_brief.artifact_ref_id),
                1,
                ".json",
                brief_review_lineage.encode_witness(witness),
            )
        )
        return SelectedDirectTransition(
            bound.command, receipt.actor_task_id, receipt.actor_host_id, PreparedRebindReviewEvidence(witness, prepared)
        )
    command = bound
    if isinstance(
        command,
        (
            decision_models.AcceptCheckpointCommand,
            decision_models.CoveredCompleteCommand,
            decision_models.RefreshBaseCommand,
            decision_models.SubmitReviewCommand,
        ),
    ):
        return SelectedArtifactTransition(command, receipt.actor_task_id, receipt.actor_host_id)
    return SelectedDirectTransition(command, receipt.actor_task_id, receipt.actor_host_id, None)


def transition_brief_identity(
    store: ports.WorkStore,
    command: decision_models.TransitionCommand,
) -> DecisionResult[WorkBriefIdentity | None, Literal[DecisionFailureCode.TRANSITION_INPUT_INVALID]]:
    if not artifact_publication.binds_work_brief(command):
        return None
    with store.evidence_snapshot() as snapshot:
        reference = None
        if (reference_id := command.value.brief_artifact_ref_id) is not None:
            reference = snapshot.read_artifact_reference_by_id(reference_id)
        elif isinstance(command, decision_models.ResumeCommand):
            held = snapshot.read_item_status(command.action.capability.subject)
            if held is not None and held.attempts:
                reference = held.attempts[0].brief_reference
        return read_selected_work_brief_identity(reference, snapshot)


def commit_direct_transition(
    store: ports.WorkStore,
    selected: SelectedDirectTransition,
    operation_time: datetime,
    read_authorization_time: Callable[[], datetime],
) -> DecisionResult[CommittedEffect, TransitionFailureCode]:
    """Commit a direct transition and its optional atomic rebind evidence."""

    command = selected.command
    brief_identity = transition_brief_identity(store, command)
    if isinstance(brief_identity, DecisionFailure):
        return brief_identity
    if selected.rebind_review_evidence is not None:
        assert isinstance(command, decision_models.RebindAttemptCommand)
        return service.decide_and_commit_rebind_with_review_evidence(
            store,
            command,
            operation_time,
            read_authorization_time=read_authorization_time,
            actor_task_id=selected.actor_task_id,
            actor_host_id=selected.actor_host_id,
            transition_brief_identity=brief_identity,
            rebind_review_evidence=selected.rebind_review_evidence,
        )
    return service.decide_and_commit_transition(
        store,
        command,
        operation_time,
        read_authorization_time=read_authorization_time,
        actor_task_id=selected.actor_task_id,
        actor_host_id=selected.actor_host_id,
        transition_brief_identity=brief_identity,
    )
