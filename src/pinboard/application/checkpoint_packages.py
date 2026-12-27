"""Validate selected checkpoint review packages and their immutable closure."""

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal, assert_never

import msgspec

from pinboard.application import (
    action_models,
    artifact_identity,
    candidate_snapshots,
    stored_state,
    work_brief_compatibility_models,
    work_brief_models,
    work_briefs,
)
from pinboard.application.work_briefs import (
    canonical_checkpoint_bytes,
    canonical_reviewed_authority_set_bytes,
    decode_bound_work_brief_review,
    decode_canonical_checkpoint_review_package,
    decode_canonical_historical_work_brief,
    decode_canonical_work_brief_review,
    ready_review_key_sha256,
    validate_bound_work_brief_review,
    validate_work_brief_review,
)
from pinboard.domain import decision_models, history, work_models
from pinboard.domain.errors import DecisionFailure, DecisionFailureCode, DecisionResult
from pinboard.domain.identifiers import ArtifactRefId, AttemptId, CheckpointId


def _invalid(message: str) -> work_brief_models.ReviewEvidenceFailure:
    return work_brief_models.ReviewEvidenceFailure(
        work_brief_models.ReviewEvidenceErrorCode.PACKAGE_PROVENANCE_INVALID, message
    )


def canonical_checkpoint_candidate_reference(
    package: work_brief_models.CheckpointReviewPackageV3, reference: stored_state.ArtifactReference
) -> bool:
    return (
        reference.kind == work_models.ArtifactKind.EVIDENCE
        and artifact_identity.CheckpointAddress(
            AttemptId(package.attempt_id),
            CheckpointId(package.checkpoint.id),
            artifact_identity.CheckpointRole.CANDIDATE,
            reference.revision,
        )
        in reference.owners
    )


def portable_candidate_identity_matches(
    identity: work_brief_models.PortableArtifactIdentity, reference: stored_state.ArtifactReference
) -> bool:
    return (
        identity.kind,
        identity.key,
        identity.revision,
        identity.selector,
        identity.content_sha256,
        identity.size_bytes,
    ) == (
        reference.kind.value,
        reference.key,
        reference.revision,
        reference.selector,
        reference.content_sha256,
        reference.size_bytes,
    )


def _portable_reference(
    identity: work_brief_models.PortableArtifactIdentity,
    references: Mapping[tuple[str, str, int], stored_state.ArtifactReference],
    artifact_bytes: Mapping[ArtifactRefId, bytes],
) -> work_brief_models.ReviewEvidenceResult[stored_state.ArtifactReference]:
    reference = references.get((identity.kind, identity.key, identity.revision))
    if reference is None:
        return _invalid(f"The {identity.role} identity does not resolve to an accepted artifact reference.")
    if (
        reference.selector != identity.selector
        or reference.content_sha256 != identity.content_sha256
        or reference.size_bytes != identity.size_bytes
        or reference.artifact_ref_id not in artifact_bytes
    ):
        return _invalid(f"The {identity.role} identity does not match its verified accepted artifact bytes.")
    return reference


def _artifact_identities(
    package: work_brief_models.CheckpointReviewPackageV3,
    references: Mapping[tuple[str, str, int], stored_state.ArtifactReference],
    artifact_bytes: Mapping[ArtifactRefId, bytes],
) -> work_brief_models.ReviewEvidenceResult[stored_state.ArtifactReference]:
    accepted_brief = _portable_reference(package.accepted_brief, references, artifact_bytes)
    if isinstance(accepted_brief, work_brief_models.ReviewEvidenceFailure):
        return accepted_brief
    result = _portable_reference(package.result, references, artifact_bytes)
    if isinstance(result, work_brief_models.ReviewEvidenceFailure):
        return result
    implementation_review = _portable_reference(package.implementation_review, references, artifact_bytes)
    if isinstance(implementation_review, work_brief_models.ReviewEvidenceFailure):
        return implementation_review
    checkpoint_id = package.checkpoint.id
    candidate = _portable_reference(package.candidate_snapshot, references, artifact_bytes)
    if isinstance(candidate, work_brief_models.ReviewEvidenceFailure):
        return candidate
    if not canonical_checkpoint_candidate_reference(package, candidate):
        return _invalid("Checkpoint package candidate snapshot identity is not canonical.")
    if (
        accepted_brief.kind != work_models.ArtifactKind.BRIEF
        or not any(owner.attempt_id == package.attempt_id for owner in accepted_brief.owners)
        or result.kind != work_models.ArtifactKind.RESULT
        or artifact_identity.CheckpointAddress(
            AttemptId(package.attempt_id),
            CheckpointId(checkpoint_id),
            artifact_identity.CheckpointRole.RESULT,
            result.revision,
        )
        not in result.owners
        or implementation_review.kind != work_models.ArtifactKind.EVIDENCE
        or artifact_identity.CheckpointAddress(
            AttemptId(package.attempt_id),
            CheckpointId(checkpoint_id),
            artifact_identity.CheckpointRole.REVIEW,
            implementation_review.revision,
        )
        not in implementation_review.owners
    ):
        return _invalid("Checkpoint package artifact roles do not use their canonical identities.")
    return accepted_brief


def _brief(
    package: work_brief_models.CheckpointReviewPackageV3,
    reference: stored_state.ArtifactReference,
    artifact_bytes: Mapping[ArtifactRefId, bytes],
) -> work_brief_models.ReviewEvidenceResult[work_briefs.CheckpointWorkBriefValue]:
    brief = decode_canonical_historical_work_brief(artifact_bytes[reference.artifact_ref_id])
    if isinstance(brief, work_brief_models.WorkBriefFailure):
        return _invalid(f"The package accepted brief is invalid: {brief.message}")
    if isinstance(brief, work_brief_models.SmallWorkBrief):
        return _invalid(
            "A small brief has no checkpoint packages: its one implicit terminal checkpoint completes through one "
            "commissioned candidate review."
        )
    if (
        brief.attempt_id != package.attempt_id
        or brief.item_id != package.item_id
        or brief.artifact_revision != package.accepted_brief.revision
        or brief.accepted_scope != package.accepted_scope
    ):
        return _invalid("The package accepted brief does not match its historical attempt binding.")
    digest = hashlib.sha256(canonical_checkpoint_bytes(brief.checkpoint)).hexdigest()
    if brief.checkpoint.checkpoint_id != package.checkpoint.id or digest != package.checkpoint.sha256:
        return _invalid("The package checkpoint identity does not match the accepted brief.")
    return brief


def _derives_from(
    brief_ref_id: ArtifactRefId,
    ancestor_ref_id: ArtifactRefId,
    brief_derivations: tuple[work_models.BriefDerivation, ...],
) -> bool:
    if brief_ref_id == ancestor_ref_id:
        return True
    parents = {value.brief_artifact_ref_id: value.parent_brief_artifact_ref_id for value in brief_derivations}
    seen: set[ArtifactRefId] = set()
    current: ArtifactRefId | None = brief_ref_id
    while current is not None and current not in seen:
        if current == ancestor_ref_id:
            return True
        seen.add(current)
        current = parents.get(current)
    return False


def _validate_bound_package_review(
    package: work_brief_models.CheckpointReviewPackageV3,
    accepted_brief: stored_state.ArtifactReference,
    brief: (
        work_brief_models.WorkBrief
        | work_brief_models.CompatibilityWorkBriefV4
        | work_brief_compatibility_models.HistoricalWorkBriefV3
    ),
    review_reference: stored_state.ArtifactReference,
    binding: work_models.BriefReviewBinding,
    references_by_id: Mapping[ArtifactRefId, stored_state.ArtifactReference],
    artifact_bytes: Mapping[ArtifactRefId, bytes],
    brief_derivations: tuple[work_models.BriefDerivation, ...],
) -> work_brief_models.ReviewEvidenceFailure | None:
    if binding.attempt_id != package.attempt_id or binding.review_artifact_ref_id != review_reference.artifact_ref_id:
        return _invalid("The cross-boundary review basis does not match its explicit brief-review binding.")
    if binding.reviewed_brief_artifact_ref_id == accepted_brief.artifact_ref_id:
        reviewed_brief: (
            work_brief_models.WorkBrief
            | work_brief_models.CompatibilityWorkBriefV4
            | work_brief_compatibility_models.HistoricalWorkBriefV3
        ) = brief
    else:
        if not _derives_from(accepted_brief.artifact_ref_id, binding.reviewed_brief_artifact_ref_id, brief_derivations):
            return _invalid("The carried brief-review binding lacks valid refresh-base derivation lineage.")
        reviewed_brief_ref = references_by_id.get(binding.reviewed_brief_artifact_ref_id)
        if reviewed_brief_ref is None or reviewed_brief_ref.artifact_ref_id not in artifact_bytes:
            return _invalid("The reviewed ancestor brief for this carried brief review is missing.")
        decoded_ancestor = decode_canonical_historical_work_brief(artifact_bytes[reviewed_brief_ref.artifact_ref_id])
        if isinstance(
            decoded_ancestor,
            (
                work_brief_models.WorkBriefFailure,
                work_brief_models.SmallWorkBrief,
                work_brief_compatibility_models.HistoricalWorkBriefV2,
            ),
        ):
            return _invalid("The reviewed ancestor brief for this carried brief review is invalid.")
        reviewed_brief = decoded_ancestor
    review = decode_bound_work_brief_review(artifact_bytes[review_reference.artifact_ref_id], binding.binding_kind)
    if isinstance(review, work_brief_models.WorkBriefFailure):
        return _invalid(f"The package brief review is invalid: {review.message}")
    if (failure := validate_bound_work_brief_review(review, brief, reviewed_brief)) is not None:
        return _invalid(f"The package brief review is not ready: {failure.message}")
    return None


def _validate_historical_v2_review(
    package: work_brief_models.CheckpointReviewPackageV3,
    brief: work_brief_compatibility_models.HistoricalWorkBriefV2,
    checkpoint: work_brief_compatibility_models.HistoricalCrossBoundaryCheckpoint,
    review_identity: work_brief_models.PortableArtifactIdentity,
    review_reference: stored_state.ArtifactReference,
    checkpoint_sha256: str,
    authority_set_sha256: str,
    artifact_bytes: Mapping[ArtifactRefId, bytes],
) -> work_brief_models.ReviewEvidenceFailure | None:
    if (review_identity.kind, review_identity.key) != (
        work_models.ArtifactKind.EVIDENCE.value,
        f"{package.attempt_id}-brief-review-{package.checkpoint.sha256}",
    ):
        return _invalid("The cross-boundary review basis has a stale identity or digest.")
    original_review = work_brief_compatibility_models.decode_canonical_historical_work_brief_review(
        artifact_bytes[review_reference.artifact_ref_id]
    )
    if isinstance(original_review, work_brief_models.WorkBriefFailure):
        return _invalid(f"The historical package brief review is invalid: {original_review.message}")
    if (
        original_review.attempt_id != brief.attempt_id
        or original_review.checkpoint_id != checkpoint.checkpoint_id
        or original_review.checkpoint_sha256 != checkpoint_sha256
        or original_review.reviewed_authority_set_sha256 != authority_set_sha256
        or original_review.reviewer_task_id == brief.owner_task_id
        or {(row.authority_id, row.family, row.owner) for row in original_review.coverage}
        != {(row.authority_id, row.family, row.owner) for row in checkpoint.coverage}
    ):
        return _invalid("The historical package brief review does not match its original binding.")
    return None


def _review_basis(
    package: work_brief_models.CheckpointReviewPackageV3,
    accepted_brief: stored_state.ArtifactReference,
    brief: work_briefs.CheckpointWorkBriefValue,
    references: Mapping[tuple[str, str, int], stored_state.ArtifactReference],
    references_by_id: Mapping[ArtifactRefId, stored_state.ArtifactReference],
    artifact_bytes: Mapping[ArtifactRefId, bytes],
    brief_derivations: tuple[work_models.BriefDerivation, ...],
    brief_review_bindings: tuple[work_models.BriefReviewBinding, ...],
) -> work_brief_models.ReviewEvidenceFailure | None:
    match brief.checkpoint, package.review_basis:
        case work_brief_models.CrossBoundaryCheckpoint(), work_brief_models.SmallWorkReviewBasis():
            return None
        case (
            work_brief_models.LocalCheckpoint() | work_brief_compatibility_models.HistoricalLocalCheckpoint(),
            work_brief_models.LocalReviewBasis(),
        ):
            return None
        case (
            (
                work_brief_models.CrossBoundaryCheckpoint(reviewed_authorities=authorities)
                | work_brief_compatibility_models.HistoricalCrossBoundaryCheckpoint(reviewed_authorities=authorities)
            ) as checkpoint,
            work_brief_models.CrossBoundaryReviewBasis(
                brief_review=review_identity,
                checkpoint_sha256=checkpoint_sha256,
                reviewed_authority_set_sha256=authority_set_sha256,
            ),
        ):
            review_reference = _portable_reference(review_identity, references, artifact_bytes)
            if isinstance(review_reference, work_brief_models.ReviewEvidenceFailure):
                return review_reference
            if (
                checkpoint_sha256 != package.checkpoint.sha256
                or authority_set_sha256
                != hashlib.sha256(canonical_reviewed_authority_set_bytes(authorities)).hexdigest()
            ):
                return _invalid("The cross-boundary review basis has a stale identity or digest.")
            if isinstance(brief, work_brief_compatibility_models.HistoricalWorkBriefV2):
                assert isinstance(checkpoint, work_brief_compatibility_models.HistoricalCrossBoundaryCheckpoint)
                return _validate_historical_v2_review(
                    package,
                    brief,
                    checkpoint,
                    review_identity,
                    review_reference,
                    checkpoint_sha256,
                    authority_set_sha256,
                    artifact_bytes,
                )
            binding = next(
                (
                    value
                    for value in brief_review_bindings
                    if value.brief_artifact_ref_id == accepted_brief.artifact_ref_id
                ),
                None,
            )
            if binding is not None:
                return _validate_bound_package_review(
                    package,
                    accepted_brief,
                    brief,
                    review_reference,
                    binding,
                    references_by_id,
                    artifact_bytes,
                    brief_derivations,
                )
            if (review_identity.kind, review_identity.key) != (
                work_models.ArtifactKind.EVIDENCE.value,
                f"{package.attempt_id}-brief-review-{ready_review_key_sha256(brief)}",
            ):
                return _invalid("The cross-boundary review basis has a stale identity or digest.")
            review = decode_canonical_work_brief_review(artifact_bytes[review_reference.artifact_ref_id])
            if isinstance(review, work_brief_models.WorkBriefFailure):
                return _invalid(f"The package brief review is invalid: {review.message}")
            if (failure := validate_work_brief_review(review, brief)) is not None:
                return _invalid(f"The package brief review is not ready: {failure.message}")
            return None
        case (
            (
                work_brief_models.LocalCheckpoint() | work_brief_compatibility_models.HistoricalLocalCheckpoint(),
                work_brief_models.CrossBoundaryReviewBasis() | work_brief_models.SmallWorkReviewBasis(),
            )
            | (work_brief_models.CrossBoundaryCheckpoint(), work_brief_models.LocalReviewBasis())
            | (
                work_brief_compatibility_models.HistoricalCrossBoundaryCheckpoint(),
                work_brief_models.LocalReviewBasis() | work_brief_models.SmallWorkReviewBasis(),
            )
        ):
            return _invalid("The package review basis does not match the accepted checkpoint boundary.")
        case _ as unreachable:
            assert_never(unreachable)


def validate_selected_checkpoint_review_package(
    receipt: stored_state.StoredTransitionReceipt,
    package_reference: stored_state.ArtifactReference,
    package_bytes: bytes,
    *,
    attempt_id: str,
    item_id: str,
) -> work_brief_models.ReviewEvidenceResult[work_brief_models.CheckpointReviewPackageV3]:
    package = decode_canonical_checkpoint_review_package(package_bytes)
    if isinstance(package, work_brief_models.ReviewEvidenceFailure):
        return package
    try:
        outcome = msgspec.json.decode(bytes(receipt.outcome_payload), type=history.CheckpointAcceptanceOutcome)
    except msgspec.DecodeError as error:
        return _invalid(f"Checkpoint acceptance history {int(receipt.history_id)} has an invalid outcome: {error}")
    if (
        msgspec.json.encode(outcome, order="sorted") != bytes(receipt.outcome_payload)
        or receipt.outcome_schema != "checkpoint-acceptance/v2"
        or receipt.action_kind != decision_models.ActionKind.ACCEPT_CHECKPOINT
        or receipt.authorization != decision_models.AuthorizationKind.PROJECT
        or str(receipt.action_id) != f"accept-checkpoint:{package.attempt_id}"
        or str(receipt.subject_id) != package.attempt_id
        or outcome.candidate != package.candidate
        or outcome.checkpoint != package.checkpoint.id
        or outcome.evidence != package.acceptance_evidence
        or outcome.outcome != decision_models.ActionKind.ACCEPT_CHECKPOINT.value
    ):
        return _invalid(f"Checkpoint acceptance history {int(receipt.history_id)} does not match its review package.")
    if (
        receipt.artifact_ref_id != package_reference.artifact_ref_id
        or package_reference.kind != work_models.ArtifactKind.EVIDENCE
        or artifact_identity.CheckpointAddress(
            AttemptId(package.attempt_id),
            CheckpointId(package.checkpoint.id),
            artifact_identity.CheckpointRole.PACKAGE,
            package_reference.revision,
        )
        not in package_reference.owners
        or package_reference.revision != 1
        or package.attempt_id != attempt_id
        or package.item_id != item_id
    ):
        return _invalid(
            f"Checkpoint acceptance history {int(receipt.history_id)} does not resolve the selected attempt package."
        )
    return package


def validate_checkpoint_package_closure(
    package: work_brief_models.CheckpointReviewPackageV3,
    artifact_references: tuple[stored_state.ArtifactReference, ...],
    artifact_bytes: Mapping[ArtifactRefId, bytes],
    *,
    brief_derivations: tuple[work_models.BriefDerivation, ...],
    brief_review_bindings: tuple[work_models.BriefReviewBinding, ...],
) -> work_brief_models.ReviewEvidenceFailure | None:
    references = {(value.kind.value, value.key, value.revision): value for value in artifact_references}
    references_by_id = {value.artifact_ref_id: value for value in artifact_references}
    accepted_brief = _artifact_identities(package, references, artifact_bytes)
    if isinstance(accepted_brief, work_brief_models.ReviewEvidenceFailure):
        return accepted_brief
    brief = _brief(package, accepted_brief, artifact_bytes)
    if isinstance(brief, work_brief_models.ReviewEvidenceFailure):
        return brief
    candidate_reference = _portable_reference(package.candidate_snapshot, references, artifact_bytes)
    if isinstance(candidate_reference, work_brief_models.ReviewEvidenceFailure):
        return candidate_reference
    try:
        snapshot = candidate_snapshots.decode_candidate_snapshot(artifact_bytes[candidate_reference.artifact_ref_id])
    except (msgspec.DecodeError, ValueError) as error:
        return _invalid(f"The current portable candidate snapshot is invalid: {error}")
    if (
        snapshot.attempt_id,
        snapshot.item_id,
        snapshot.candidate,
        snapshot.branch,
        snapshot.accepted_base_revision,
    ) != (package.attempt_id, package.item_id, package.candidate, brief.branch, brief.base_revision):
        return _invalid("The portable candidate snapshot does not match its package and accepted brief.")
    return _review_basis(
        package,
        accepted_brief,
        brief,
        references,
        references_by_id,
        artifact_bytes,
        brief_derivations,
        brief_review_bindings,
    )


def _correction_failure(message: str) -> DecisionFailure[Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE]]:
    return DecisionFailure(DecisionFailureCode.ACTION_NOT_AVAILABLE, message, None)


@dataclass(frozen=True, slots=True)
class DecodedCorrectionReceipt:
    input_schema: action_models.ReturnReceiptInputSchema
    outcome: history.TransitionReceiptOutcome
    consolidation_decision: work_models.ReturnConsolidationDecision | None
    human_continue: work_models.HumanCorrectionContinue | None


def decode_return_input_schema(schema: str) -> action_models.ReturnReceiptInputSchema | None:
    """Return the canonical return-for-correction receipt input schema tag, or None for any other tag."""
    if schema == action_models.RETURN_FOR_CORRECTION_V1_SCHEMA:
        return action_models.RETURN_FOR_CORRECTION_V1_SCHEMA
    if schema == action_models.RETURN_FOR_CORRECTION_V2_SCHEMA:
        return action_models.RETURN_FOR_CORRECTION_V2_SCHEMA
    if schema == action_models.RETURN_FOR_CORRECTION_V3_SCHEMA:
        return action_models.RETURN_FOR_CORRECTION_V3_SCHEMA
    return None


def _decode_return_input(
    payload: bytes, schema: action_models.ReturnReceiptInputSchema
) -> (
    action_models.ReasonInputPayload
    | action_models.ReturnForCorrectionReceiptV2
    | action_models.ReturnForCorrectionReceiptV3
):
    match schema:
        case action_models.RETURN_FOR_CORRECTION_V1_SCHEMA:
            return msgspec.json.decode(payload, type=action_models.ReasonInputPayload, strict=True)
        case action_models.RETURN_FOR_CORRECTION_V2_SCHEMA:
            return msgspec.json.decode(payload, type=action_models.ReturnForCorrectionReceiptV2, strict=True)
        case action_models.RETURN_FOR_CORRECTION_V3_SCHEMA:
            return msgspec.json.decode(payload, type=action_models.ReturnForCorrectionReceiptV3, strict=True)
        case _ as unreachable:
            assert_never(unreachable)


def decode_correction_receipt(
    receipt: stored_state.StoredTransitionReceipt,
    attempt_id: str,
) -> DecisionResult[DecodedCorrectionReceipt, Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE]]:
    input_schema = decode_return_input_schema(receipt.input_schema)
    if input_schema is None:
        return _correction_failure("Selected correction history does not match this attempt's review return.")
    return _decode_correction_receipt(receipt, attempt_id, input_schema)


def read_historical_receipt_outcome(
    outcome_schema: str, outcome_payload: bytes
) -> history.TransitionReceiptOutcome | None:
    """Read an older decision/v1 outcome when it decodes. Older receipts may lack this evidence."""

    if outcome_schema != "transition-receipt/v1":
        return None
    try:
        return msgspec.json.decode(outcome_payload, type=history.TransitionReceiptOutcome, strict=True)
    except msgspec.DecodeError:
        return None


def validate_stored_return_approval(
    receipt: stored_state.StoredTransitionReceipt,
) -> DecisionFailure[Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE]] | None:
    """Validate approval-bearing history during complete validation and export."""
    match decode_return_input_schema(receipt.input_schema):
        case action_models.RETURN_FOR_CORRECTION_V3_SCHEMA as schema:
            decoded = _decode_correction_receipt(receipt, str(receipt.subject_id), schema)
            return decoded if isinstance(decoded, DecisionFailure) else None
        case action_models.RETURN_FOR_CORRECTION_V1_SCHEMA | action_models.RETURN_FOR_CORRECTION_V2_SCHEMA | None:
            return None
        case _ as unreachable:
            assert_never(unreachable)


def _decode_correction_receipt(
    receipt: stored_state.StoredTransitionReceipt,
    attempt_id: str,
    input_schema: action_models.ReturnReceiptInputSchema,
) -> DecisionResult[DecodedCorrectionReceipt, Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE]]:
    if (
        receipt.action_kind != decision_models.ActionKind.RETURN_FOR_CORRECTION
        or receipt.authorization != decision_models.AuthorizationKind.PROJECT
        or str(receipt.action_id) != f"return-for-correction:{attempt_id}"
        or str(receipt.subject_id) != attempt_id
        or receipt.artifact_ref_id is not None
        or receipt.outcome_schema != "transition-receipt/v1"
    ):
        return _correction_failure("Selected correction history does not match this attempt's review return.")
    input_bytes = bytes(receipt.input_payload)
    try:
        payload = _decode_return_input(input_bytes, input_schema)
    except msgspec.DecodeError as error:
        return _correction_failure(f"Selected correction history has an invalid input: {error}")
    if msgspec.json.encode(payload, order="sorted") != input_bytes:
        return _correction_failure("Selected correction history has a noncanonical input.")
    try:
        outcome = msgspec.json.decode(
            bytes(receipt.outcome_payload),
            type=history.TransitionReceiptOutcome,
            strict=True,
        )
    except msgspec.DecodeError as error:
        return _correction_failure(f"Selected correction history has an invalid outcome: {error}")
    if msgspec.json.encode(outcome, order="sorted") != bytes(receipt.outcome_payload):
        return _correction_failure("Selected correction history has a noncanonical outcome.")
    if (
        outcome.outcome != decision_models.ActionKind.RETURN_FOR_CORRECTION.value
        or outcome.evidence is None
        or outcome.candidate is None
        or outcome.checkpoint is not None
        or payload.reason != outcome.evidence
    ):
        return _correction_failure("Selected correction history does not preserve its candidate and reason.")
    match payload:
        case action_models.ReasonInputPayload():
            consolidation = None
            approval = None
        case action_models.ReturnForCorrectionReceiptV2(consolidation_decision=consolidation):
            approval = None
        case action_models.ReturnForCorrectionReceiptV3(
            consolidation_decision=consolidation,
            human_continue=human_continue,
            protected_subject_revision=protected_revision,
        ):
            if (
                human_continue.attempt_id != attempt_id
                or human_continue.candidate != outcome.candidate
                or human_continue.subject_revision != str(protected_revision)
                or protected_revision >= receipt.project_revision
            ):
                return _correction_failure("Selected correction history has a stale human_continue binding.")
            approval = action_models.human_correction_continue_from_payload(human_continue)
        case _ as unreachable:
            assert_never(unreachable)
    return DecodedCorrectionReceipt(
        input_schema,
        outcome,
        None if consolidation is None else action_models.consolidation_decision_from_payload(consolidation),
        approval,
    )


def decode_correction_outcome(
    receipt: stored_state.StoredTransitionReceipt,
    attempt_id: str,
) -> DecisionResult[history.TransitionReceiptOutcome, Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE]]:
    decoded = decode_correction_receipt(receipt, attempt_id)
    if isinstance(decoded, DecisionFailure):
        return decoded
    return decoded.outcome
