from typing import assert_never

import msgspec

from pinboard.application import action_models, base_advances, decision_batches, stored_state, unblockers
from pinboard.application.artifacts import (
    ArtifactRef,
    CheckpointArtifacts,
    CompletionArtifacts,
    EvidenceArtifactRef,
    ResultArtifactRef,
    VerifiedCompletionArtifact,
)
from pinboard.application.mutation_models import (
    AttemptAuthorityMutation,
    CancellationMutation,
    CheckpointAcceptanceArtifactChanges,
    CheckpointAcceptanceMutation,
    CheckpointMutationAllocation,
    CompletionAcceptanceMutation,
    CompletionArtifactChanges,
    ConsolidationMutation,
    MutationAllocation,
    MutationReceipt,
    OrderMutation,
    PreparationAuthorityMutation,
    ProposalCreationMutation,
    RefreshBaseMutation,
    ReviewSubmissionMutation,
    StoredStateMutation,
    TransitionMutation,
    VerifiedCompletionArtifactChange,
)
from pinboard.domain import decision_models, work_models
from pinboard.domain.definition_decisions import DefinitionRevisionDecision
from pinboard.domain.history import (
    HistoryOutcome,
    encode_checkpoint_acceptance_outcome,
    encode_completion_acceptance_outcome,
    encode_transition_receipt_outcome,
)
from pinboard.domain.identifiers import (
    ArtifactRefId,
    CandidateId,
    HistorySubjectId,
    HostId,
    SubjectId,
    TaskId,
)


def _history_outcome(mutation: StoredStateMutation) -> HistoryOutcome:
    match mutation:
        case CompletionAcceptanceMutation(decision=decision):
            return HistoryOutcome(
                "completion-acceptance/v2",
                encode_completion_acceptance_outcome(
                    candidate=str(decision.change.candidate), evidence=decision.change.evidence
                ),
            )
        case CheckpointAcceptanceMutation(decision=decision):
            return HistoryOutcome(
                "checkpoint-acceptance/v2",
                encode_checkpoint_acceptance_outcome(
                    candidate=str(decision.change.candidate),
                    checkpoint=str(decision.change.checkpoint),
                    evidence=decision.change.evidence,
                    outcome=decision.receipt.outcome,
                ),
            )
        case (
            TransitionMutation(decision=decision)
            | ReviewSubmissionMutation(decision=decision)
            | RefreshBaseMutation(decision=decision)
        ):
            candidate = None
            match decision.change:
                case (
                    decision_models.ReviewAcceptanceChange(candidate=accepted_candidate)
                    | decision_models.ReviewSubmissionChange(protected_candidate_after=accepted_candidate)
                    | decision_models.RefreshBaseChange(protected_candidate_after=accepted_candidate)
                    | decision_models.ReviewReturnChange(candidate=accepted_candidate)
                ):
                    candidate = str(accepted_candidate)
                case decision_models.AmendmentChange(amendment=amendment):
                    # The amendment row, keyed by this receipt's history id, owns the amendment itself.
                    candidate = None if amendment.cleared_candidate is None else str(amendment.cleared_candidate)
                case (
                    decision_models.ActivationChange()
                    | decision_models.AttemptStateChange()
                    | decision_models.BlockAttemptChange()
                    | decision_models.BlockWorkItemChange()
                    | decision_models.CompletionChange()
                    | decision_models.WorkItemClosureChange()
                    | decision_models.WorkItemStateChange()
                    | decision_models.MergedProposalChange()
                    | decision_models.RejectedProposalChange()
                    | decision_models.RebindAttemptChange()
                    | decision_models.ResumeAttemptChange()
                    | decision_models.PlannedReplacementChange()
                    | decision_models.ReplacementDispositionChange()
                    | DefinitionRevisionDecision()
                ):
                    pass
                case _ as unreachable:
                    assert_never(unreachable)
            return HistoryOutcome(
                "transition-receipt/v1",
                encode_transition_receipt_outcome(
                    evidence=decision.receipt.evidence,
                    outcome=decision.receipt.outcome,
                    candidate=candidate,
                ),
            )
        case (
            ConsolidationMutation()
            | CancellationMutation()
            | ProposalCreationMutation()
            | AttemptAuthorityMutation()
            | PreparationAuthorityMutation()
            | OrderMutation()
        ):
            transition = mutation.receipt.transition
            return HistoryOutcome(
                "transition-receipt/v1",
                encode_transition_receipt_outcome(evidence=transition.evidence, outcome=transition.outcome),
            )
        case _ as unreachable:
            assert_never(unreachable)


def stored_transition_receipt(mutation: StoredStateMutation) -> stored_state.StoredTransitionReceipt:
    """Convert one accepted mutation into its exact persisted receipt."""

    outcome = _history_outcome(mutation)
    receipt = mutation.receipt
    return stored_state.StoredTransitionReceipt(
        receipt.history_id,
        receipt.project_revision,
        receipt.transition.action_id,
        receipt.action_kind,
        receipt.subject_id,
        receipt.artifact_ref_id,
        receipt.authorization,
        receipt.actor_task_id,
        receipt.actor_host_id,
        receipt.input_schema,
        receipt.input_payload,
        outcome.outcome_schema,
        work_models.CanonicalJson(outcome.payload),
        receipt.transition.decided_at,
    )


def _artifact_ids(
    allocation: CheckpointMutationAllocation,
    artifacts: tuple[ArtifactRef | ResultArtifactRef | EvidenceArtifactRef, ...],
) -> tuple[ArtifactRefId, ...]:
    assigned: list[tuple[work_models.ArtifactKind, str, int, ArtifactRefId, str, str, int]] = [
        (
            value.kind,
            value.key,
            value.revision,
            value.artifact_ref_id,
            value.selector,
            value.content_sha256,
            value.size_bytes,
        )
        for value in allocation.accepted_artifacts
    ]
    next_id = int(allocation.next_artifact_ref_id)

    def identify(published: ArtifactRef | ResultArtifactRef | EvidenceArtifactRef) -> ArtifactRefId:
        nonlocal next_id
        existing = next(
            (value for value in assigned if value[:3] == (published.kind, published.key, published.revision)),
            None,
        )
        if existing is not None:
            return existing[3]
        result = ArtifactRefId(next_id)
        next_id += 1
        assigned.append(
            (
                published.kind,
                published.key,
                published.revision,
                result,
                published.selector,
                published.content_sha256,
                published.size_bytes,
            )
        )
        return result

    return tuple(identify(artifact) for artifact in artifacts)


def _transition_receipt[SubjectT: SubjectId](
    allocation: MutationAllocation,
    capability: decision_models.MutationActionCapability[SubjectT],
    action_kind: decision_models.ActionKind,
    transition: decision_models.TransitionReceipt,
    artifact_ref_id: ArtifactRefId | None,
    actor_task_id: TaskId | None,
    actor_host_id: HostId | None,
    input_schema: str,
    input_payload: work_models.CanonicalJson,
) -> MutationReceipt:
    if capability.authorization == decision_models.AuthorizationKind.ATTEMPT and capability.lease_id is not None:
        authority = capability.command_authority
        if authority is not None:
            actor_task_id, actor_host_id = authority.task_id, authority.host_id
    elif capability.authorization == decision_models.AuthorizationKind.PREPARATION:
        preparation = capability.preparation_authority
        if preparation is not None:
            actor_task_id, actor_host_id = preparation.task_id, preparation.host_id
    revision = allocation.project_revision + 1
    return MutationReceipt(
        transition,
        allocation.next_history_id,
        revision,
        action_kind,
        HistorySubjectId(capability.subject),
        artifact_ref_id,
        capability.authorization,
        actor_task_id,
        actor_host_id,
        input_schema,
        input_payload,
    )


def _pause_receipt_input(change: decision_models.AttemptStateChange) -> tuple[str, work_models.CanonicalJson]:
    match change.pause_input:
        case work_models.DecisionBatchInput() as batch:
            return "pinboard-pause-decisions/v1", work_models.CanonicalJson(
                msgspec.json.encode(decision_batches.pause_payload(batch), order="sorted")
            )
        case work_models.PlainPauseInput(reason=reason, unblocker=unblocker):
            return unblockers.PLAIN_PAUSE_RECEIPT_SCHEMA, work_models.CanonicalJson(
                msgspec.json.encode(
                    unblockers.PlainPauseReceiptInput(
                        unblockers.PLAIN_PAUSE_RECEIPT_SCHEMA, reason, unblockers.unblocker_payload(unblocker)
                    ),
                    order="sorted",
                )
            )
        case _ as unreachable:
            assert_never(unreachable)


def project_transition_mutation(
    allocation: MutationAllocation,
    decision: decision_models.TransitionDecision,
    actor_task_id: TaskId | None = None,
    actor_host_id: HostId | None = None,
) -> TransitionMutation:
    """Project one accepted non-checkpoint decision into its exact mutation."""

    input_schema = "decision/v1"
    input_payload = work_models.CanonicalJson(b"{}")
    if isinstance(decision.change, decision_models.AttemptStateChange):
        input_schema, input_payload = _pause_receipt_input(decision.change)
    elif isinstance(decision.change, decision_models.BlockAttemptChange | decision_models.BlockWorkItemChange):
        input_schema = unblockers.HOLD_RECEIPT_SCHEMA
        input_payload = work_models.CanonicalJson(
            msgspec.json.encode(
                unblockers.HoldReceiptInput(
                    unblockers.HOLD_RECEIPT_SCHEMA, unblockers.unblocker_payload(decision.change.unblocker)
                ),
                order="sorted",
            )
        )
    elif isinstance(decision.change, decision_models.RebindAttemptChange):
        input_schema, input_payload = base_advances.encode_rebind_receipt(decision.change)
    elif isinstance(decision.change, decision_models.ResumeAttemptChange):
        resolved = decision.change.resolved_decisions
        resolution = None if resolved is None else decision_batches.resolution_payload(resolved)
        resume_schema = (
            decision_batches.SAME_BRIEF_RESUME_SCHEMA
            if decision.change.revised_brief is None
            else decision_batches.REVISED_RESUME_SCHEMA
        )
        input_schema = resume_schema
        input_payload = work_models.CanonicalJson(
            msgspec.json.encode(
                decision_batches.AttemptResumeReceipt(
                    resume_schema, int(decision.change.brief_artifact_ref_id), resolution
                ),
                order="sorted",
            )
        )
    elif isinstance(decision.change, decision_models.ReviewReturnChange):
        if decision.change.consolidation_decision is None:
            input_schema = action_models.RETURN_FOR_CORRECTION_V1_SCHEMA
            input_payload = work_models.CanonicalJson(
                msgspec.json.encode({"reason": decision.change.reason}, order="sorted")
            )
        else:
            input_schema = action_models.RETURN_FOR_CORRECTION_V2_SCHEMA
            input_payload = work_models.CanonicalJson(
                msgspec.json.encode(
                    action_models.ReturnForCorrectionReceiptV2(
                        action_models.RETURN_FOR_CORRECTION_V2_SCHEMA,
                        decision.change.reason,
                        action_models.consolidation_decision_payload(decision.change.consolidation_decision),
                    ),
                    order="sorted",
                )
            )
    elif isinstance(decision.change, decision_models.WorkItemClosureChange):
        closure = decision.change
        input_schema = "pinboard-close-decision/v1"
        input_payload = work_models.CanonicalJson(
            msgspec.json.encode(
                {
                    "human_decision": closure.human_decision,
                    "outcome": closure.terminal_state.value,
                    "reason": closure.evidence,
                },
                order="sorted",
            )
        )
    elif isinstance(decision.change, decision_models.PlannedReplacementChange):
        relation = decision.change.relation
        input_schema = "pinboard-planned-replacement/v1"
        input_payload = work_models.CanonicalJson(
            msgspec.json.encode(
                {
                    "affected_item": str(relation.affected_item),
                    "expected_relation_revision": relation.relation_revision - 1,
                    "recorded_by": str(relation.recorded_by),
                    "replacement_cost": relation.replacement_cost,
                    "replacement_item": str(relation.replacement_item),
                    "schema": input_schema,
                    "status": relation.status.value,
                },
                order="sorted",
            )
        )
    elif isinstance(decision.change, decision_models.ReplacementDispositionChange):
        disposition = decision.change.disposition
        input_schema = "pinboard-replacement-disposition/v1"
        input_payload = work_models.CanonicalJson(
            msgspec.json.encode(
                {
                    "accepted_cost": disposition.accepted_cost,
                    "affected_item": str(disposition.affected_item),
                    "rationale": disposition.rationale,
                    "recorded_by": str(disposition.recorded_by),
                    "relation_revision": disposition.relation_revision,
                    "schema": input_schema,
                },
                order="sorted",
            )
        )
    return TransitionMutation(
        decision,
        _transition_receipt(
            allocation,
            decision.action.capability,
            decision.action.kind,
            decision.receipt,
            None,
            actor_task_id,
            actor_host_id,
            input_schema,
            input_payload,
        ),
    )


def project_review_submission_mutation(
    allocation: CheckpointMutationAllocation,
    decision: decision_models.TransitionDecision,
    candidate: CandidateId,
    candidate_snapshot: EvidenceArtifactRef,
    candidate_snapshot_schema: str,
) -> ReviewSubmissionMutation:
    """Project one review submission and its exact snapshot acceptance.

    `candidate` is the submitted candidate, which the submit-review decision protects unchanged.
    """

    (snapshot_id,) = _artifact_ids(allocation, (candidate_snapshot,))
    return ReviewSubmissionMutation(
        decision,
        _transition_receipt(
            allocation,
            decision.action.capability,
            decision.action.kind,
            decision.receipt,
            snapshot_id,
            None,
            None,
            candidate_snapshot_schema,
            work_models.CanonicalJson(
                msgspec.json.encode(
                    {
                        "candidate": str(candidate),
                        "snapshot_artifact_ref_id": int(snapshot_id),
                    },
                    order="sorted",
                )
            ),
        ),
        candidate_snapshot,
        snapshot_id,
    )


def project_refresh_base_mutation(
    allocation: CheckpointMutationAllocation,
    decision: decision_models.TransitionDecision,
    *,
    candidate: CandidateId,
    refreshed_brief: ArtifactRef,
    candidate_snapshot: EvidenceArtifactRef,
    candidate_snapshot_schema: str,
    previous_base_commit: work_models.GitCommitId,
    actor_task_id: TaskId | None,
    actor_host_id: HostId | None,
) -> RefreshBaseMutation:
    """Project one coordinator base refresh with atomic acceptance of its refreshed brief and candidate snapshot."""

    change = decision.change
    assert isinstance(change, decision_models.RefreshBaseChange)
    refreshed_brief_id, snapshot_id = _artifact_ids(allocation, (refreshed_brief, candidate_snapshot))
    return RefreshBaseMutation(
        decision,
        _transition_receipt(
            allocation,
            decision.action.capability,
            decision.action.kind,
            decision.receipt,
            snapshot_id,
            actor_task_id,
            actor_host_id,
            base_advances.REFRESH_RECEIPT_SCHEMA,
            work_models.CanonicalJson(
                msgspec.json.encode(
                    base_advances.RefreshBaseReceipt(
                        base_advances.REFRESH_RECEIPT_SCHEMA,
                        str(candidate),
                        snapshot_id,
                        candidate_snapshot_schema,
                        previous_base_commit,
                        change.new_base_revision,
                    ),
                    order="sorted",
                )
            ),
        ),
        refreshed_brief,
        refreshed_brief_id,
        candidate_snapshot,
        snapshot_id,
    )


def project_checkpoint_acceptance_mutation(
    allocation: CheckpointMutationAllocation,
    decision: decision_models.CheckpointAcceptanceDecision,
    artifacts: CheckpointArtifacts,
    actor_task_id: TaskId | None = None,
    actor_host_id: HostId | None = None,
) -> CheckpointAcceptanceMutation:
    """Project checkpoint acceptance with its exact result and review artifacts."""

    candidate_id, result_id, review_id, package_id = _artifact_ids(
        allocation,
        (artifacts.candidate, artifacts.result, artifacts.review, artifacts.package),
    )
    checkpoint_changes = CheckpointAcceptanceArtifactChanges(
        artifacts.candidate,
        candidate_id,
        artifacts.result,
        result_id,
        artifacts.review,
        review_id,
        artifacts.package,
        package_id,
    )
    return CheckpointAcceptanceMutation(
        decision,
        _transition_receipt(
            allocation,
            decision.action.capability,
            decision.action.kind,
            decision.receipt,
            checkpoint_changes.package_id,
            actor_task_id,
            actor_host_id,
            "decision/v1",
            work_models.CanonicalJson(b"{}"),
        ),
        checkpoint_changes,
    )


def project_completion_acceptance_mutation(
    allocation: CheckpointMutationAllocation,
    decision: decision_models.CompletionAcceptanceDecision,
    value: work_models.CoveredCompleteInput,
    artifacts: CompletionArtifacts | VerifiedCompletionArtifact,
    actor_task_id: TaskId | None,
    actor_host_id: HostId | None,
) -> CompletionAcceptanceMutation:
    if isinstance(artifacts, VerifiedCompletionArtifact):
        (package_id,) = _artifact_ids(allocation, (artifacts.package,))
        completion_changes = VerifiedCompletionArtifactChange(
            artifacts.package, package_id, artifacts.candidate_recorded_at
        )
    else:
        result_id, review_id, package_id = _artifact_ids(
            allocation, (artifacts.result, artifacts.review, artifacts.package)
        )
        completion_changes = CompletionArtifactChanges(
            artifacts.result, result_id, artifacts.review, review_id, artifacts.package, package_id
        )
    input_payload = work_models.CanonicalJson(
        msgspec.json.encode(
            action_models.ReviewedCompletionReceiptPayload(
                "pinboard-reviewed-completion/v3",
                value.human_decision,
                str(value.candidate),
                value.evidence,
                str(value.reviewer_task_id),
                value.result_sha256,
                value.review_sha256,
                tuple(
                    action_models.CoveredCompletionPackageInputPayload(
                        int(row.history_id), row.package_sha256, row.disposition.value, row.evidence
                    )
                    for row in value.packages
                ),
            ),
            order="sorted",
        )
    )
    return CompletionAcceptanceMutation(
        decision,
        _transition_receipt(
            allocation,
            decision.action.capability,
            decision.action.kind,
            decision.receipt,
            completion_changes.package_id,
            actor_task_id,
            actor_host_id,
            "pinboard-reviewed-completion/v3",
            input_payload,
        ),
        completion_changes,
    )
