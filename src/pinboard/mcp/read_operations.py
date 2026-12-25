"""Agent coordination, preparation, and read-only MCP use-case composition."""

from __future__ import annotations

import hashlib
import shlex
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Literal, assert_never, overload

import msgspec

from pinboard import diagnostic_codes
from pinboard.adapters import candidate_evidence, dispatch_operations, review_design_notes, review_operations
from pinboard.adapters.files import file_io, root, views
from pinboard.adapters.files import fixture_review as fixture_review_files
from pinboard.adapters.files.artifacts import ArtifactRepository, read_reference
from pinboard.adapters.files.brief_sources import select_base_brief_source, select_checkout_brief_source
from pinboard.adapters.files.errors import (
    ArtifactError,
    FileIOError,
    FileIOErrorCode,
    ImmutableFilePublishedError,
    RootError,
    RootErrorCode,
)
from pinboard.adapters.files.file_io import DurableRoots, create_immutable
from pinboard.adapters.files.models import AffectedViews
from pinboard.adapters.files.root import resolve_source_checkout_root
from pinboard.adapters.generated_views import affected_views_for_effect
from pinboard.adapters.sqlite.design_notes import SQLiteDesignNotes
from pinboard.application import (
    actions,
    brief_source_codec,
    brief_source_models,
    brief_sources,
    candidate_snapshots,
    fixture_review,
    obligation_coverage,
    ports,
    queries,
    query_models,
    service,
    stored_state,
    work_brief_contract,
    work_brief_models,
    work_briefs,
)
from pinboard.application.artifact_publication import (
    RETRY_PUBLICATION,
    AcceptedEvidencePublication,
    ArtifactAcceptanceFailure,
    ArtifactWriteFailure,
    PublishedArtifactRejected,
    PublishedFailureDetails,
    UnconfirmedWriteDetails,
    UnpublishedFailureDetails,
)
from pinboard.application.ports import StaleWriteCode, WorkStore
from pinboard.diagnostic_codes import (
    BriefDraftExportRejectedCode,
    BriefReviewRejectedCode,
    BriefSourcesRejectedCode,
    ItemStatusGitCode,
    OrderRejectedCode,
    ProducerOnlyCode,
)
from pinboard.domain import decision_models, routing, work_models
from pinboard.domain.errors import (
    DecisionFailure,
    DecisionFailureCode,
    DecisionResult,
    EffectDisposition,
    FailureDetails,
    FailureFact,
    FailureMismatch,
    RetryDisposition,
)
from pinboard.domain.identifiers import (
    ActionId,
    ArtifactRefId,
    AttemptId,
    HistoryId,
    HostId,
    LeaseId,
    TaskId,
    WorkItemId,
)
from pinboard.domain.ledger import LedgerSnapshot
from pinboard.domain.ordering import OrderDecisionCode, ReplaceOrder
from pinboard.mcp import common, contracts, execution, host_profiles, instructions, tool_names
from pinboard.mcp.contracts import JsonValue

_ITEM_STATUS_RESULT_SCHEMA = "pinboard-mcp-item-status-result/v3"


def _read_retry(details: dispatch_operations.CorrectionReadDetails | None) -> Literal["correct-input"]:
    if details is None:
        return "correct-input"
    match details.retry:
        case RetryDisposition.CORRECT_INPUT:
            return "correct-input"
        case _ as unreachable:
            assert_never(unreachable)


def _branch_owner_not_found(branch: str, work_root: Path) -> execution.TypedOperationResult[contracts.ItemStatusResult]:
    return execution.TypedOperationResult(
        contracts.BranchOwnerNotFound(
            _ITEM_STATUS_RESULT_SCHEMA,
            "rejected",
            "BRANCH_OWNER_NOT_FOUND",
            f"No retained attempt in work root {work_root} records branch '{branch}'.",
            False,
            "unchanged",
            "correct-input",
            (),
            (contracts.FailureObservation("branch", branch), contracts.FailureObservation("work_root", str(work_root))),
            (),
            "Check the exact branch name and work root, then read the owning item with operation item when its "
            "id is known. A branch recorded before a rebind is not found because rebind overwrites the "
            "attempt's branch.",
        ),
        "rejected",
        None,
    )


def _integration_git_failure(
    project_root: str, code: RootErrorCode, diagnostic: str
) -> execution.TypedOperationResult[contracts.ItemStatusResult]:
    return execution.TypedOperationResult(
        contracts.ItemStatusGitUnavailable(
            _ITEM_STATUS_RESULT_SCHEMA,
            "rejected",
            _root_error_code(code),
            f"The Git content check cannot read the checkout at {project_root}: {diagnostic}",
            False,
            "unchanged",
            "correct-input",
            (),
            (
                contracts.FailureObservation("project_root", project_root),
                contracts.FailureObservation("diagnostic", diagnostic),
            ),
            (),
            "Pass a project_root inside the Git checkout that holds the reviewed history, or correct the Git or "
            "system temporary-directory condition the diagnostic names, then retry. Nothing was changed.",
        ),
        "rejected",
        None,
    )


def _item_status_failure(
    code: Literal[
        DecisionFailureCode.ITEM_NOT_FOUND,
        DecisionFailureCode.ITEM_DEFINITION_INVALID,
        DecisionFailureCode.ITEM_STATUS_INCONSISTENT,
    ],
    message: str,
    details: FailureDetails | None,
) -> execution.TypedOperationResult[contracts.ItemStatusResult]:
    unavailable: Literal["ITEM_NOT_FOUND", "ITEM_DEFINITION_INVALID"]
    match code:
        case DecisionFailureCode.ITEM_NOT_FOUND:
            unavailable = "ITEM_NOT_FOUND"
        case DecisionFailureCode.ITEM_DEFINITION_INVALID:
            unavailable = "ITEM_DEFINITION_INVALID"
        case DecisionFailureCode.ITEM_STATUS_INCONSISTENT:
            observed, mismatches = common._failure_evidence(details)
            return execution.TypedOperationResult(
                contracts.ItemStatusInconsistent(
                    _ITEM_STATUS_RESULT_SCHEMA,
                    "rejected",
                    "ITEM_STATUS_INCONSISTENT",
                    message,
                    False,
                    "unchanged",
                    "do-not-retry",
                    (),
                    observed,
                    mismatches,
                ),
                "rejected",
                None,
            )
        case _ as unreachable:
            assert_never(unreachable)
    return execution.TypedOperationResult(
        contracts.ItemStatusUnavailable(
            _ITEM_STATUS_RESULT_SCHEMA,
            "rejected",
            unavailable,
            message,
            False,
            "unchanged",
            "correct-input",
            (),
            (),
            (),
        ),
        "rejected",
        None,
    )


def _damaged_receipt_evidence(
    damaged: query_models.DamagedTransitionReceipt,
) -> tuple[tuple[contracts.FailureObservation, ...], tuple[contracts.FailureMismatch, ...]]:
    return (
        (
            contracts.FailureObservation("attempt_id", str(damaged.attempt_id)),
            contracts.FailureObservation("history_id", int(damaged.history_id)),
            contracts.FailureObservation("committed_at", damaged.committed_at.isoformat()),
            contracts.FailureObservation("action_kind", damaged.action_kind.value),
        ),
        (contracts.FailureMismatch("receipt", "decodable current-format receipt", damaged.defect),),
    )


def _item_status_receipt_damaged(
    damaged: query_models.DamagedTransitionReceipt,
) -> execution.TypedOperationResult[contracts.ItemStatusResult]:
    observed, mismatches = _damaged_receipt_evidence(damaged)
    return execution.TypedOperationResult(
        contracts.ItemStatusReceiptDamaged(
            _ITEM_STATUS_RESULT_SCHEMA,
            "rejected",
            "TRANSITION_RECEIPT_DAMAGED",
            queries.damaged_receipt_message(damaged),
            False,
            "unchanged",
            "do-not-retry",
            (),
            observed,
            mismatches,
            queries.damaged_receipt_recovery(damaged),
        ),
        "rejected",
        None,
    )


def _integration_unavailable_message(unavailable: query_models.IntegrationCandidateUnavailable) -> str:
    item = f"Item '{unavailable.work_item_id}' in state '{unavailable.state.value}'"
    attempt = f"attempt '{unavailable.attempt_id}'"
    match unavailable.reason:
        case query_models.IntegrationUnavailableReason.NO_REVIEWED_CANDIDATE:
            return (
                f"{item} has no reviewed candidate with accepted snapshot bytes: its current attempt has no "
                "protected review candidate and no checkpoint acceptance, and it has no completion candidate."
            )
        case query_models.IntegrationUnavailableReason.CLOSURE_UNKNOWN:
            return f"{item} has no closing receipt at its subject revision, so its closure outcome is unknown."
        case query_models.IntegrationUnavailableReason.CLOSED_WITHOUT_COMPLETION:
            return f"{item} closed without a completion, so no reviewed candidate was accepted."
        case query_models.IntegrationUnavailableReason.CHECKPOINT_WITHOUT_CANDIDATE_SNAPSHOT:
            return (
                f"{item}: the latest checkpoint acceptance of {attempt} has no accepted package reference "
                "for its complete candidate snapshot."
            )
        case query_models.IntegrationUnavailableReason.PRE_SNAPSHOT_CANDIDATE:
            return f"{item}: the reviewed candidate of {attempt} predates accepted candidate snapshots."
        case _ as unreachable:
            assert_never(unreachable)


def _present_integration(
    request: contracts.ItemStatusIntegrationRequest,
    observation: candidate_evidence.ItemIntegrationObservation,
) -> execution.TypedOperationResult[contracts.ItemStatusResult]:
    match observation:
        case query_models.ItemIntegration():
            return execution.TypedOperationResult(observation, "ok", observation.revision)
        case root.TargetUnresolved():
            return execution.TypedOperationResult(
                contracts.IntegrationTargetUnresolved(
                    _ITEM_STATUS_RESULT_SCHEMA,
                    "rejected",
                    "INTEGRATION_TARGET_UNRESOLVED",
                    f"Target '{observation.target}' does not name a commit in the local repository at "
                    f"{request.project_root}.",
                    False,
                    "unchanged",
                    "correct-input",
                    (),
                    (
                        contracts.FailureObservation("target", observation.target),
                        contracts.FailureObservation("project_root", request.project_root),
                    ),
                    (),
                    "Name an existing local branch, remote-tracking ref, tag, or full commit id. Pinboard never "
                    "fetches; when remote freshness matters, fetch the target outside Pinboard first, then retry.",
                ),
                "rejected",
                None,
            )
        case query_models.IntegrationCandidateUnavailable():
            return execution.TypedOperationResult(
                contracts.IntegrationCandidateUnavailable(
                    _ITEM_STATUS_RESULT_SCHEMA,
                    "rejected",
                    "INTEGRATION_CANDIDATE_UNAVAILABLE",
                    _integration_unavailable_message(observation),
                    False,
                    "unchanged",
                    "correct-input",
                    (),
                    (
                        contracts.FailureObservation("item_id", str(observation.work_item_id)),
                        contracts.FailureObservation("item_state", observation.state.value),
                        contracts.FailureObservation(
                            "attempt_id", None if observation.attempt_id is None else str(observation.attempt_id)
                        ),
                        contracts.FailureObservation("reason", observation.reason.value),
                    ),
                    (),
                    "Read the item with operation item to see its attempts, review verdict, and closure; check "
                    "integration only for an item with a protected review candidate, an accepted checkpoint on its "
                    "current attempt, or a completion.",
                ),
                "rejected",
                None,
            )
        case candidate_evidence.IntegrationEvidenceInvalid():
            reference = observation.reference
            return execution.TypedOperationResult(
                contracts.IntegrationCandidateEvidenceInvalid(
                    _ITEM_STATUS_RESULT_SCHEMA,
                    "rejected",
                    "INTEGRATION_CANDIDATE_EVIDENCE_INVALID",
                    f"The accepted candidate evidence of attempt '{observation.attempt_id}' failed verification: "
                    f"{observation.defect}",
                    False,
                    "unchanged",
                    "do-not-retry",
                    (),
                    (
                        contracts.FailureObservation("attempt_id", str(observation.attempt_id)),
                        contracts.FailureObservation("artifact_ref_id", int(reference.artifact_ref_id)),
                        contracts.FailureObservation("selector", reference.selector),
                        contracts.FailureObservation("sha256", reference.content_sha256),
                    ),
                    (contracts.FailureMismatch("evidence", "verified accepted evidence", observation.defect),),
                    "Diagnose the damaged evidence with 'pinboard validate --json'; this read repairs nothing and "
                    "repeating it cannot succeed until the accepted evidence is restored.",
                ),
                "rejected",
                None,
            )
        case candidate_evidence.IntegrationGitUnavailable():
            return _integration_git_failure(request.project_root, observation.code, observation.diagnostic)
        case query_models.DamagedTransitionReceipt():
            return _item_status_receipt_damaged(observation)
        case DecisionFailure():
            return _item_status_failure(observation.code, observation.message, observation.details)
        case _ as unreachable:
            assert_never(unreachable)


def _read_item_status(
    raw: Mapping[str, JsonValue], token: execution.CancellationToken
) -> execution.TypedOperationResult[contracts.ItemStatusResult]:
    token.checkpoint()
    try:
        request = msgspec.convert(raw, type=contracts.ItemStatusEnvelope, strict=True).request
        try:
            source_checkout, durable = common._resolve_source_and_durable(request.project_root, request.work_root)
        except RootError as error:
            if isinstance(request, contracts.ItemStatusIntegrationRequest):
                return _integration_git_failure(request.project_root, error.code, str(error))
            raise
    except (msgspec.ValidationError, ValueError, OSError) as error:
        return execution.TypedOperationResult(
            contracts.ItemStatusInvalid(
                _ITEM_STATUS_RESULT_SCHEMA,
                "rejected",
                "ITEM_STATUS_INVALID",
                f"Cannot read item status: {error}",
                False,
                "unchanged",
                "correct-input",
                (),
                (),
                (),
            ),
            "rejected",
            None,
        )
    token.checkpoint()
    store = common.compose_store(durable)
    match request:
        case contracts.ItemStatusItemRequest():
            projected = queries.project_item_status(
                store,
                review_operations.AttemptStatusArtifactReader(durable, store),
                WorkItemId(request.item_id),
                datetime.now(UTC),
                views.board_pages(durable.work_root),
            )
            if isinstance(projected, DecisionFailure):
                message = projected.message
                if projected.code == DecisionFailureCode.ITEM_STATUS_INCONSISTENT:
                    message += " Report the named item and current-attempt facts to the human for diagnosis. Preserve the ledger; do not retry unchanged or change lifecycle to conceal the inconsistency."
                else:
                    message += " Check the exact project_root, work_root and item_id against the accepted task or pinboard_overview. Report a missing accepted definition to the human; do not create a replacement merely to satisfy this read."
                return _item_status_failure(projected.code, message, projected.details)
            if isinstance(projected, query_models.DamagedTransitionReceipt):
                return _item_status_receipt_damaged(projected)
            selected: query_models.ItemStatus | query_models.BranchOwners = projected
        case contracts.ItemStatusBranchRequest():
            owners = queries.project_branch_owners(store, request.branch)
            if owners is None:
                return _branch_owner_not_found(request.branch, durable.work_root)
            selected = owners
        case contracts.ItemStatusIntegrationRequest():
            observation = candidate_evidence.observe_item_integration(
                source_checkout, durable.work_root, store, WorkItemId(request.item_id), request.target
            )
            token.checkpoint()
            return _present_integration(request, observation)
        case _ as unreachable:
            assert_never(unreachable)
    token.checkpoint()
    return execution.TypedOperationResult(selected, "ok", selected.revision)


def _read_correction_context(
    raw: Mapping[str, JsonValue], token: execution.CancellationToken
) -> execution.TypedOperationResult[contracts.CorrectionContextResult]:
    """Expose the dispatcher's effective review subject without publishing it."""
    token.checkpoint()
    try:
        request = msgspec.convert(raw, type=contracts.CorrectionContextRequest, strict=True)
        durable = common._resolve_durable(request.project_root, request.work_root)
    except (msgspec.ValidationError, ValueError, OSError) as error:
        return _correction_rejected(
            ProducerOnlyCode.CORRECTION_CONTEXT_INVALID.value,
            str(error),
            None,
        )
    token.checkpoint()
    context = dispatch_operations.read_correction_context(
        common.compose_store(durable),
        ArtifactRepository(durable),
        resolve_source_checkout_root(Path(request.project_root)),
        AttemptId(request.attempt_id),
        HistoryId(request.correction_history_id),
        dispatch_operations.ReturnedCorrectionStart(),
    )
    if isinstance(context, dispatch_operations.CorrectionReadFailure):
        return _correction_rejected(
            context.code.value,
            context.message
            + f" Inspect attempt '{request.attempt_id}' with pinboard_attempt_inspect using the same project_root/work_root and reconciliation:null before choosing a correction round. Report invalid accepted evidence to the human; do not reconstruct it or reset the checkout.",
            context.details,
        )
    result = _correction_context_view(context, request.project_root, request.work_root)
    token.checkpoint()
    return execution.TypedOperationResult(result, "read", None)


def _correction_rejected(
    code: str, message: str, details: dispatch_operations.CorrectionReadDetails | None
) -> execution.TypedOperationResult[contracts.CorrectionContextResult]:
    observed, mismatches = common._failure_evidence(details)
    return execution.TypedOperationResult(
        contracts.CorrectionContextRejected(
            "pinboard-correction-context/v2",
            "rejected",
            code,
            message,
            False,
            "unchanged",
            _read_retry(details),
            (),
            observed,
            mismatches,
        ),
        "rejected",
        None,
    )


def _correction_snapshot_metadata(
    snapshot: candidate_snapshots.CandidateSnapshot,
) -> contracts.CorrectionSnapshotMetadata:
    return contracts.CorrectionSnapshotMetadata(
        snapshot.schema,
        candidate_snapshots.candidate_kind(snapshot),
        snapshot.attempt_id,
        snapshot.item_id,
        snapshot.candidate,
        snapshot.branch,
        snapshot.preimage_revision,
        snapshot.accepted_base_revision,
        snapshot.recorded_at,
        hashlib.sha256(snapshot.diff).hexdigest(),
        len(snapshot.diff),
        candidate_snapshots.excluded_untracked_paths(snapshot),
    )


def _correction_snapshot_verification(
    reference: stored_state.EvidenceArtifactReference, project_root: str, work_root: str
) -> contracts.ArtifactVerifyRequest:
    return contracts.ArtifactVerifyRequest(
        project_root,
        work_root,
        reference.artifact_ref_id,
        reference.selector,
        reference.content_sha256,
        reference.size_bytes,
    )


def _correction_context_view(
    context: dispatch_operations.CorrectionContext, project_root: str, work_root: str
) -> contracts.CorrectionContextReusable | contracts.CorrectionContextNotReusable:
    evidence = _correction_review_evidence(context, project_root, work_root)
    facts = (
        evidence.attempt_id,
        evidence.correction_history_id,
        evidence.correction_reason,
        evidence.effective_brief,
        evidence.effective_brief_sha256,
        evidence.checkpoint_sha256,
        evidence.reviewed_authority_set_sha256,
        evidence.starting_candidate,
        evidence.starting_candidate_reference,
        evidence.starting_candidate_verification,
        evidence.starting_snapshot_metadata,
    )
    ready = ("pinboard-correction-context/v2", "ready", False, "unchanged", "safe-to-repeat", ())
    if not evidence.reuse_blockers:
        return contracts.CorrectionContextReusable(*facts, True, (), *ready)
    return contracts.CorrectionContextNotReusable(*facts, False, evidence.reuse_blockers, *ready)


def _correction_review_evidence(
    context: dispatch_operations.CorrectionContext, project_root: str, work_root: str
) -> contracts.CorrectionReviewEvidence:
    brief = context.effective_brief
    checkpoint = brief.checkpoint
    reviewed_set_sha256 = (
        hashlib.sha256(work_briefs.canonical_reviewed_authority_set_bytes(checkpoint.reviewed_authorities)).hexdigest()
        if isinstance(checkpoint, work_brief_models.CrossBoundaryCheckpoint)
        else None
    )
    reference = context.starting_candidate_reference
    return contracts.CorrectionReviewEvidence(
        context.effective_brief.attempt_id,
        context.correction_history_id,
        context.correction_reason,
        brief,
        hashlib.sha256(work_briefs.canonical_work_brief_bytes(brief)).hexdigest(),
        hashlib.sha256(work_briefs.canonical_checkpoint_bytes(checkpoint)).hexdigest(),
        reviewed_set_sha256,
        context.starting_candidate,
        common._review_evidence_reference(reference),
        _correction_snapshot_verification(reference, project_root, work_root),
        _correction_snapshot_metadata(context.starting_snapshot),
        context.reuse_eligible,
        context.reuse_blockers,
    )


def _read_return_context(
    raw: Mapping[str, JsonValue], token: execution.CancellationToken
) -> execution.TypedOperationResult[contracts.ReturnContextResult]:
    token.checkpoint()
    schema = "pinboard-return-context/v2"
    try:
        request = msgspec.convert(raw, type=contracts.ReturnContextRequest, strict=True)
        durable = common._resolve_durable(request.project_root, request.work_root)
    except (msgspec.ValidationError, ValueError, OSError) as error:
        return _return_rejected(ProducerOnlyCode.RETURN_CONTEXT_INVALID.value, str(error), None)
    store = common.compose_store(durable)
    artifacts = ArtifactRepository(durable)
    history_id = HistoryId(request.selection.return_history_id)
    evidence = dispatch_operations.read_returned_evidence(store, artifacts, AttemptId(request.attempt_id), history_id)
    if isinstance(evidence, dispatch_operations.CorrectionReadFailure):
        return _return_rejected(
            evidence.code.value,
            evidence.message
            + f" Inspect attempt '{request.attempt_id}' with pinboard_attempt_inspect using the same project_root/work_root and reconciliation:null, and verify the selected return history. Report damaged accepted evidence to the human; do not reconstruct or overwrite it.",
            evidence.details,
        )
    receipt = evidence.receipt
    receipt_input_schema: Literal["return-for-correction/v1", "pinboard-return-for-correction/v2"]
    match receipt.input_schema:
        case "return-for-correction/v1":
            receipt_input_schema = "return-for-correction/v1"
        case "pinboard-return-for-correction/v2":
            receipt_input_schema = "pinboard-return-for-correction/v2"
        case other:
            return _return_rejected(
                ProducerOnlyCode.RETURN_CONTEXT_INVALID.value,
                f"Unsupported return receipt input schema {other!r}.",
                None,
            )
    receipt_view = contracts.ReturnReceiptEvidence(
        receipt.history_id,
        receipt.project_revision,
        receipt.action_id,
        "return-for-correction",
        receipt.subject_id,
        None,
        "project",
        receipt_input_schema,
        bytes(receipt.input_payload).decode(),
        "transition-receipt/v1",
        bytes(receipt.outcome_payload).decode(),
        receipt.actor_task_id,
        receipt.actor_host_id,
        receipt.committed_at.isoformat(),
    )
    selected: contracts.HistoricalReturnContext | contracts.CurrentCandidateReturnContext
    match request.selection:
        case contracts.HistoricalReturnSelection():
            selected = contracts.HistoricalReturnContext(
                receipt_view,
                evidence.reason,
                evidence.identity,
                common._review_evidence_reference(evidence.reference),
                _correction_snapshot_verification(evidence.reference, request.project_root, request.work_root),
                _correction_snapshot_metadata(evidence.snapshot),
            )
        case contracts.CurrentCandidateReturnSelection():
            source_checkout = resolve_source_checkout_root(Path(request.project_root))
            binding = dispatch_operations.observe_correction_candidate(source_checkout)
            if isinstance(binding, dispatch_operations.CorrectionReadFailure):
                return _return_rejected(binding.code.value, binding.message, binding.details)
            correction = dispatch_operations.read_correction_context(
                store,
                artifacts,
                source_checkout,
                AttemptId(request.attempt_id),
                history_id,
                dispatch_operations.ReviewedCurrentCorrectionStart(binding),
            )
            if isinstance(correction, dispatch_operations.CorrectionReadFailure):
                return _return_rejected(
                    correction.code.value,
                    correction.message
                    + f" Inspect attempt '{request.attempt_id}' with pinboard_attempt_inspect using the same project_root/work_root and reconciliation:null, and verify the selected return history. Report damaged accepted evidence to the human; do not reconstruct or overwrite it.",
                    correction.details,
                )
            selected = contracts.CurrentCandidateReturnContext(
                receipt_view, _correction_review_evidence(correction, request.project_root, request.work_root), binding
            )
        case _ as unreachable:
            assert_never(unreachable)
    token.checkpoint()
    return execution.TypedOperationResult(
        contracts.ReturnContextReady(
            schema, "ready", request.attempt_id, selected, False, "unchanged", "safe-to-repeat", ()
        ),
        "read",
        None,
    )


def _return_rejected(
    code: str, message: str, details: dispatch_operations.CorrectionReadDetails | None
) -> execution.TypedOperationResult[contracts.ReturnContextResult]:
    observed, mismatches = common._failure_evidence(details)
    return execution.TypedOperationResult(
        contracts.ReturnContextRejected(
            "pinboard-return-context/v2",
            "rejected",
            code,
            message,
            False,
            "unchanged",
            _read_retry(details),
            (),
            observed,
            mismatches,
        ),
        "rejected",
        None,
    )


def _brief_contract(
    raw: Mapping[str, JsonValue], token: execution.CancellationToken
) -> execution.TypedOperationResult[contracts.BriefContractResult]:
    """Construct unresolved contract data without resolving roots, stores or authority."""
    token.checkpoint()
    try:
        request = msgspec.convert(raw, type=contracts.BriefContractEnvelope, strict=True).request
    except (msgspec.ValidationError, ValueError) as error:
        return execution.TypedOperationResult(
            contracts.BriefContractRejected(
                "pinboard-mcp-brief-contract-result/v1",
                "rejected",
                "BRIEF_CONTRACT_REQUEST_INVALID",
                str(error),
                False,
                "unchanged",
                "correct-input",
                (),
            ),
            "rejected",
            None,
        )
    lookup = contracts.BriefLookupInvocation(
        "pinboard_brief_lookup",
        contracts.BriefLookupStarterArguments(request.project_root, request.work_root, None, None),
        ("attempt_id", "artifact_revision"),
    )
    result: contracts.WorkBriefContractResult | contracts.WorkBriefStarterContractResult
    match request:
        case contracts.BriefContractFullRequest():
            contract = work_brief_contract.describe_work_brief_contract()
            result = contracts.WorkBriefContractResult(
                contract.schema,
                contract.completion_rule,
                contract.structural_selection_rule,
                contract.canonicalization_rule,
                contract.fact_validation_boundary,
                contract.payload_schema,
                contract.local_starter,
                contract.cross_boundary_starter,
                contract.local_structural_choices,
                contract.cross_boundary_structural_choices,
                contract.relational_constraints,
                contract.small_payload_schema,
                contract.small_starter,
                contract.small_structural_choices,
                lookup,
            )
        case contracts.BriefContractStarterRequest():
            starter = work_brief_contract.describe_work_brief_starter(request.boundary)
            result = contracts.WorkBriefStarterContractResult(
                starter.schema,
                starter.boundary,
                starter.completion_rule,
                starter.structural_selection_rule,
                starter.canonicalization_rule,
                starter.fact_validation_boundary,
                starter.starter,
                starter.structural_choices,
                starter.relational_constraints,
                lookup,
            )
        case _ as unreachable:
            assert_never(unreachable)
    return execution.TypedOperationResult(result, "read", None)


def _root_error_code(code: RootErrorCode) -> ItemStatusGitCode:
    match code:
        case RootErrorCode.PROJECT_GIT_CHECKOUT_UNAVAILABLE:
            return "PROJECT_GIT_CHECKOUT_UNAVAILABLE"
        case RootErrorCode.PROJECT_GIT_EXCLUDE_UNAVAILABLE:
            return "PROJECT_GIT_EXCLUDE_UNAVAILABLE"
        case RootErrorCode.PROJECT_GIT_LAYOUT_UNSUPPORTED:
            return "PROJECT_GIT_LAYOUT_UNSUPPORTED"
        case RootErrorCode.PROJECT_GIT_ROOT_UNAVAILABLE:
            return "PROJECT_GIT_ROOT_UNAVAILABLE"
        case _ as unreachable:
            assert_never(unreachable)


def _source_error_code(code: brief_source_models.BriefSourceErrorCode) -> BriefSourcesRejectedCode:
    match code:
        case brief_source_models.BriefSourceErrorCode.BATCH_NOT_FOUND:
            return "BRIEF_SOURCE_BATCH_NOT_FOUND"
        case brief_source_models.BriefSourceErrorCode.LINE_TOO_LARGE:
            return "BRIEF_SOURCE_LINE_TOO_LARGE"
        case brief_source_models.BriefSourceErrorCode.MANIFEST_INVALID:
            return "BRIEF_SOURCE_MANIFEST_INVALID"
        case brief_source_models.BriefSourceErrorCode.PLAN_INVALID:
            return "BRIEF_SOURCE_PLAN_INVALID"
        case brief_source_models.BriefSourceErrorCode.SELECTOR_INVALID:
            return "BRIEF_SOURCE_SELECTOR_INVALID"
        case brief_source_models.BriefSourceErrorCode.SELECTOR_OVERLAP:
            return "BRIEF_SOURCE_SELECTOR_OVERLAP"
        case brief_source_models.BriefSourceErrorCode.SOURCE_NOT_UTF8:
            return "BRIEF_SOURCE_NOT_UTF8"
        case brief_source_models.BriefSourceErrorCode.SOURCE_CHANGED:
            return "BRIEF_SOURCE_CHANGED"
        case brief_source_models.BriefSourceErrorCode.SOURCE_UNREADABLE:
            return "BRIEF_SOURCE_UNREADABLE"
        case _ as unreachable:
            assert_never(unreachable)


def _plan_file_error_code(code: FileIOErrorCode) -> BriefSourcesRejectedCode:
    match code:
        case FileIOErrorCode.DIRECTORY_CREATE_FAILED:
            return "DIRECTORY_CREATE_FAILED"
        case FileIOErrorCode.DIRECTORY_INVALID:
            return "DIRECTORY_INVALID"
        case FileIOErrorCode.DIRECTORY_SYNC_FAILED:
            return "DIRECTORY_SYNC_FAILED"
        case FileIOErrorCode.DIRECTORY_VERIFY_FAILED:
            return "DIRECTORY_VERIFY_FAILED"
        case FileIOErrorCode.FILE_ALREADY_EXISTS:
            return "FILE_ALREADY_EXISTS"
        case FileIOErrorCode.FILE_PUBLISH_FAILED:
            return "FILE_PUBLISH_FAILED"
        case _ as unreachable:
            assert_never(unreachable)


def _brief_sources_rejected(code: BriefSourcesRejectedCode, message: str) -> contracts.BriefSourcesRejected:
    return contracts.BriefSourcesRejected(
        "pinboard-mcp-brief-sources-result/v1", "rejected", code, message, False, "unchanged", "correct-input", ()
    )


def _publish_source_plan(
    destination: Path,
    source_plan: brief_source_models.BriefSourcePlan,
    token: execution.CancellationToken,
) -> execution.TypedOperationResult[contracts.BriefSourcePlanOutputMcpResult]:
    """Check cancellation before immutable publication; report terminal visibility without a late check."""
    plan_bytes = brief_source_codec.encode_brief_source_plan(source_plan)
    token.checkpoint()
    try:
        created = create_immutable(destination, plan_bytes)
    except ImmutableFilePublishedError as error:
        return execution.TypedOperationResult(
            contracts.BriefSourcesPublishedFailure(
                "pinboard-mcp-brief-sources-result/v1",
                "committed-effect",
                "DIRECTORY_SYNC_FAILED",
                f"{error} The plan is visible at '{error.path}'; inspect that exact file and report the synchronization failure to the human. Do not replay publication or delete the visible output.",
                str(error.path),
                True,
                "committed",
                "do-not-retry",
                ("selected-output",),
            ),
            "committed-effect",
            None,
        )
    except FileIOError as error:
        return execution.TypedOperationResult(
            _brief_sources_rejected(
                _plan_file_error_code(error.code),
                f"{error} Inspect the selected output '{destination}' and resolve its named filesystem condition. If different plan bytes already occupy it, choose a fresh explicit destination; immutable plans are never overwritten.",
            ),
            "rejected",
            None,
        )
    plan = (
        hashlib.sha256(plan_bytes).hexdigest(),
        len(plan_bytes),
        len(source_plan.sources),
        len(source_plan.batches),
        sum(source.selected_byte_count for source in source_plan.sources),
    )
    schema = "pinboard-brief-source-plan-output/v1"
    if created:
        receipt = contracts.BriefSourcePlanOutputResult(
            schema, str(destination), True, *plan, True, "committed", "do-not-retry", ("selected-output",)
        )
        return execution.TypedOperationResult(receipt, "committed", None)
    unchanged = contracts.BriefSourcePlanOutputUnchanged(
        schema, str(destination), False, *plan, False, "unchanged", "safe-to-repeat", ()
    )
    return execution.TypedOperationResult(unchanged, "unchanged", None)


def _source_reader(
    checkout: Path, revision: str | None
) -> brief_source_models.BriefSourceResult[brief_sources.BriefSourceSelector]:
    if revision is None:
        return partial(select_checkout_brief_source, checkout)
    if root.resolve_local_ref_revision(checkout, revision) != revision:
        return brief_source_models.BriefSourceFailure(
            brief_source_models.BriefSourceErrorCode.PLAN_INVALID,
            f"Revision '{revision}' must name an available full Git commit in '{checkout}'. Select the exact brief base.",
        )
    return partial(select_base_brief_source, checkout, revision)


def _measure_brief_source_batch(payload: brief_sources.BriefSourceBatchPayload) -> int:
    content: dict[str, JsonValue] = {**payload}
    return host_profiles.envelope_size(content, host_profiles.Representation.STRUCTURED_AND_TEXT)


def _plan_sources(
    checkout: Path,
    request: contracts.BriefSourcesPlanRequest
    | contracts.BriefSourcesPlanToFileRequest
    | contracts.BriefSourcesRevisionRequest
    | contracts.BriefSourcesRevisionToFileRequest,
    delivery: brief_sources.BriefSourceDelivery,
) -> brief_source_models.BriefSourceResult[brief_source_models.BriefSourcePlan]:
    match request:
        case contracts.BriefSourcesPlanRequest() | contracts.BriefSourcesPlanToFileRequest():
            revision = None
        case (
            contracts.BriefSourcesRevisionRequest(revision=revision)
            | contracts.BriefSourcesRevisionToFileRequest(revision=revision)
        ):
            pass
        case _ as unreachable:
            assert_never(unreachable)
    reader = _source_reader(checkout, revision)
    if isinstance(reader, brief_source_models.BriefSourceFailure):
        return reader
    max_batch_bytes = host_profiles.effective_budget(request.max_batch_bytes, delivery.max_envelope_bytes)
    return brief_sources.plan_brief_sources(revision, reader, request.manifest, max_batch_bytes, delivery)


def _brief_source_batch_rejected(
    batch: brief_source_models.BriefSourceFailure, revision: str | None
) -> contracts.BriefSourcesRejected:
    message = batch.message
    if batch.code == brief_source_models.BriefSourceErrorCode.SOURCE_CHANGED:
        operation = "plan" if revision is None else "plan-revision"
        message += f" Re-plan the original selected manifest through pinboard_brief_sources operation {operation} with the same project_root/work_root and revision if applicable and restart at batch_index:0. If saving the plan, use pinboard_brief_source_plan_output operation {operation}-to-file with a fresh explicit destination and preserve the previous plan."
    if batch.code == brief_source_models.BriefSourceErrorCode.PLAN_INVALID:
        operation = "plan-to-file" if revision is None else "plan-revision-to-file"
        message += (
            f" Re-plan the same manifest with pinboard_brief_source_plan_output operation {operation}, "
            "the same roots and revision if applicable, max_batch_bytes:'host-profile', and a fresh authorized "
            "destination. Use emit-file with that plan_path and batch_index:0."
        )
    return _brief_sources_rejected(_source_error_code(batch.code), message)


def _brief_sources(
    raw: Mapping[str, JsonValue], token: execution.CancellationToken, profile: host_profiles.HostProfile
) -> execution.TypedOperationResult[contracts.BriefSourcesResult]:
    """Plan or emit checkout or Git sources without an output write."""
    token.checkpoint()
    try:
        request = msgspec.convert(raw, type=contracts.BriefSourcesEnvelope, strict=True).request
    except (msgspec.ValidationError, ValueError) as error:
        return execution.TypedOperationResult(
            _brief_sources_rejected("BRIEF_SOURCES_REQUEST_INVALID", str(error)), "rejected", None
        )
    try:
        source_checkout = resolve_source_checkout_root(Path(request.project_root))
    except RootError as error:
        return execution.TypedOperationResult(
            _brief_sources_rejected(_root_error_code(error.code), str(error)), "rejected", None
        )
    token.checkpoint()
    delivery = brief_sources.BriefSourceDelivery(
        host_profiles.measured_page_bytes(profile), _measure_brief_source_batch
    )
    match request:
        case contracts.BriefSourcesPlanRequest() | contracts.BriefSourcesRevisionRequest():
            source_plan = _plan_sources(source_checkout, request, delivery)
            if isinstance(source_plan, brief_source_models.BriefSourceFailure):
                return execution.TypedOperationResult(
                    _brief_sources_rejected(_source_error_code(source_plan.code), source_plan.message), "rejected", None
                )
            plan = brief_source_codec.project_brief_source_plan(source_plan)
            presented_bytes = host_profiles.envelope_size(
                execution.wire_content(plan), host_profiles.Representation.STRUCTURED_AND_TEXT
            )
            if presented_bytes > delivery.max_envelope_bytes:
                operation = "plan-to-file" if source_plan.revision is None else "plan-revision-to-file"
                return execution.TypedOperationResult(
                    _brief_sources_rejected(
                        "BRIEF_SOURCE_PLAN_INVALID",
                        f"The complete inline plan requires {presented_bytes} SDK result bytes; "
                        f"the current host limit is {delivery.max_envelope_bytes}. "
                        f"Pass the same request to pinboard_brief_source_plan_output with operation '{operation}' "
                        "and an explicit authorized destination, then use emit-file with that plan_path and batch_index:0.",
                    ),
                    "rejected",
                    None,
                )
            return execution.TypedOperationResult(plan, "read", None)
        case contracts.BriefSourcesEmitRequest():
            source_plan = brief_source_codec.plan_from_view(request.plan)
        case contracts.BriefSourcesEmitFileRequest():
            try:
                plan_bytes = Path(request.plan_path).read_bytes()
            except OSError as error:
                return execution.TypedOperationResult(
                    _brief_sources_rejected(
                        "BRIEF_SOURCE_PLAN_INVALID", f"Cannot read brief source plan '{request.plan_path}': {error}"
                    ),
                    "rejected",
                    None,
                )
            source_plan = brief_source_codec.decode_brief_source_plan(plan_bytes)
            if isinstance(source_plan, brief_source_models.BriefSourceFailure):
                return execution.TypedOperationResult(
                    _brief_sources_rejected(
                        _source_error_code(source_plan.code),
                        source_plan.message
                        + f" Inspect saved plan '{request.plan_path}'. Re-plan the original selected manifest under the current negotiated schema at a fresh explicit destination; do not rewrite the old plan.",
                    ),
                    "rejected",
                    None,
                )
        case _ as unreachable:
            assert_never(unreachable)
    token.checkpoint()
    reader = _source_reader(source_checkout, source_plan.revision)
    batch = (
        reader
        if isinstance(reader, brief_source_models.BriefSourceFailure)
        else brief_sources.render_brief_source_batch(reader, source_plan, request.batch_index, delivery)
    )
    if isinstance(batch, brief_source_models.BriefSourceFailure):
        return execution.TypedOperationResult(
            _brief_source_batch_rejected(batch, source_plan.revision), "rejected", None
        )
    payload = brief_sources.brief_source_batch_payload(
        request.batch_index, source_plan.batches[request.batch_index].content_byte_count, batch
    )
    return execution.TypedOperationResult(contracts.BriefSourceBatchResult(**payload), "read", None)


def _brief_source_plan_output(
    raw: Mapping[str, JsonValue], token: execution.CancellationToken, profile: host_profiles.HostProfile
) -> execution.TypedOperationResult[contracts.BriefSourcePlanOutputMcpResult]:
    token.checkpoint()
    try:
        request = msgspec.convert(raw, type=contracts.BriefSourcePlanOutputEnvelope, strict=True).request
        source_checkout = resolve_source_checkout_root(Path(request.project_root))
    except (msgspec.ValidationError, ValueError) as error:
        return execution.TypedOperationResult(
            _brief_sources_rejected("BRIEF_SOURCES_REQUEST_INVALID", str(error)), "rejected", None
        )
    except RootError as error:
        return execution.TypedOperationResult(
            _brief_sources_rejected(_root_error_code(error.code), str(error)), "rejected", None
        )
    token.checkpoint()
    delivery = brief_sources.BriefSourceDelivery(
        host_profiles.measured_page_bytes(profile), _measure_brief_source_batch
    )
    source_plan = _plan_sources(source_checkout, request, delivery)
    if isinstance(source_plan, brief_source_models.BriefSourceFailure):
        return execution.TypedOperationResult(
            _brief_sources_rejected(_source_error_code(source_plan.code), source_plan.message), "rejected", None
        )
    token.checkpoint()
    return _publish_source_plan(Path(request.destination).absolute(), source_plan, token)


def _read_item_definition(
    raw: Mapping[str, JsonValue], token: execution.CancellationToken
) -> execution.TypedOperationResult[contracts.ItemDefinitionResult]:
    token.checkpoint()
    try:
        request = msgspec.convert(raw, type=contracts.ItemDefinitionEnvelope, strict=True).request
        durable = common._resolve_durable(request.project_root, request.work_root)
    except (msgspec.ValidationError, ValueError, OSError) as error:
        return execution.TypedOperationResult(
            contracts.ItemDefinitionRejected(
                "pinboard-mcp-item-definition-result/v1",
                "rejected",
                "ITEM_DEFINITION_REQUEST_INVALID",
                str(error),
                False,
                "unchanged",
                "correct-input",
                (),
                (),
                (),
            ),
            "rejected",
            None,
        )
    token.checkpoint()
    store = common.compose_store(durable)
    match request:
        case contracts.ItemDefinitionCurrentRequest():
            selected = queries.select_item_definition(store, WorkItemId(request.item_id))
        case contracts.ItemDefinitionHistoryRequest():
            selected = queries.select_item_definition_history(
                store, WorkItemId(request.item_id), limit=request.limit, before_revision=request.before_revision
            )
        case _ as unreachable:
            assert_never(unreachable)
    if isinstance(selected, DecisionFailure):
        match selected.code:
            case DecisionFailureCode.ITEM_NOT_FOUND:
                code = "ITEM_NOT_FOUND"
            case DecisionFailureCode.ITEM_DEFINITION_INVALID:
                code = "ITEM_DEFINITION_INVALID"
            case _ as unreachable:
                assert_never(unreachable)
        return execution.TypedOperationResult(
            contracts.ItemDefinitionRejected(
                "pinboard-mcp-item-definition-result/v1",
                "rejected",
                code,
                selected.message
                + f" Check item '{request.item_id}' and the exact roots against pinboard_overview or the accepted task. Report a missing accepted definition to the human; do not invent one.",
                False,
                "unchanged",
                "correct-input",
                (),
                (),
                (),
            ),
            "rejected",
            None,
        )
    token.checkpoint()
    return execution.TypedOperationResult(selected, "ok", str(selected.project_revision))


def _brief_review_correction(
    project_root: str, work_root: str, brief_artifact_ref_id: int
) -> contracts.BriefReviewCorrection:
    return contracts.BriefReviewCorrection(
        contracts.BriefReviewStatusRequest(project_root, work_root, brief_artifact_ref_id),
        contracts.CorrectedBriefPublicationTarget(tool_names.BRIEF_PUBLISH_TOOL, project_root, work_root),
        tool_names.BRIEF_REVIEW_TOOL,
        (
            "Export the accepted brief as an editable rev N+1 draft via pinboard_brief_draft_export, apply the "
            "verified findings to that draft, and publish it via pinboard_brief_publish_file (with optional "
            "verified source_plan) or pinboard_brief_publish at the returned roots. "
            "Independently reassess the corrected accepted brief under the bounded-correction review policy; "
            "keep the same independent reviewer unless widening requires a fresh reviewer. "
            "Use pinboard_brief_review publish with the new accepted brief reference and an exact bound "
            "needs-correction review only if blocking findings remain. Ready review remains dispatch-only; "
            "absence or publication of negative evidence grants no readiness, lifecycle change or authority."
        ),
    )


def _brief_review(  # noqa: PLR0912 - independent status, file input and publication outcomes
    raw: Mapping[str, JsonValue], token: execution.CancellationToken
) -> execution.TypedOperationResult[contracts.BriefReviewResult]:
    token.checkpoint()
    try:
        request = msgspec.convert(raw, type=contracts.BriefReviewEnvelope, strict=True).request
        durable = common._resolve_durable(request.project_root, request.work_root)
    except (msgspec.ValidationError, ValueError, OSError) as error:
        return _brief_review_rejected("BRIEF_REVIEW_REQUEST_INVALID", str(error), "correct-input", None)
    token.checkpoint()
    store = common.compose_store(durable)
    repository = ArtifactRepository(durable)
    correction = _brief_review_correction(request.project_root, request.work_root, request.brief_artifact_ref_id)
    match request:
        case contracts.BriefReviewStatusRequest():
            try:
                selected = work_briefs.read_brief_review_status(
                    store, repository, ArtifactRefId(request.brief_artifact_ref_id)
                )
            except ArtifactError as error:
                return _brief_review_rejected(
                    "ARTIFACT_BYTES_INVALID",
                    f"Brief-review status for accepted brief {request.brief_artifact_ref_id} at work_root "
                    f"'{request.work_root}' could not verify its accepted bytes: {error}. "
                    "Report this exact reference and defect to the human; do not retry unchanged, "
                    "reconstruct or overwrite accepted bytes.",
                    "do-not-retry",
                    FailureDetails(
                        observed=(FailureFact("brief_artifact_ref_id", request.brief_artifact_ref_id),),
                        mismatches=(
                            FailureMismatch(
                                "artifact_bytes", "match accepted size and SHA-256", "unreadable or mismatched"
                            ),
                        ),
                        retry=RetryDisposition.DO_NOT_RETRY,
                        effect=EffectDisposition.UNCHANGED,
                        changed_surfaces=(),
                        alternatives=(),
                    ),
                )
            if isinstance(selected, work_brief_models.WorkBriefFailure):
                return _brief_review_rejected(
                    _brief_review_failure_code(selected),
                    selected.message
                    + f" Check accepted brief reference {request.brief_artifact_ref_id} at work_root '{request.work_root}'. Correct a mistaken selection; report damaged accepted bytes to the human without rewriting them.",
                    "correct-input",
                    None,
                )
            token.checkpoint()
            return _brief_review_status(selected, correction, store, durable.database_path)
        case contracts.BriefReviewPublishRequest() | contracts.BriefReviewPublishFileRequest():
            if isinstance(request, contracts.BriefReviewPublishFileRequest):
                review_bytes = file_io.read_verified_input(Path(request.review_path), request.review_sha256)
                if isinstance(review_bytes, file_io.SelectedInputFailure):
                    return _brief_review_rejected(review_bytes.code, review_bytes.message, "correct-input", None)
                try:
                    review = msgspec.json.decode(review_bytes, type=work_brief_models.WorkBriefReviewNeedsCorrection)
                except msgspec.DecodeError as error:
                    return _brief_review_rejected(
                        "BRIEF_REVIEW_REQUEST_INVALID",
                        f"Cannot decode selected review '{request.review_path}' with verified SHA-256 {request.review_sha256}: {error}. Correct that file to the needs-correction review schema before retrying.",
                        "correct-input",
                        None,
                    )
            else:
                review = request.review
            token.checkpoint()
            publication = work_briefs.publish_brief_review_needs_correction(
                store,
                repository,
                repository,
                ArtifactRefId(request.brief_artifact_ref_id),
                review,
                datetime.now(UTC),
            )
            if isinstance(publication, (ArtifactAcceptanceFailure, ArtifactWriteFailure)):
                return _brief_review_publication_failure(
                    publication,
                    acceptance_recovery=f"Inspect the published selector under '{durable.work_root}' and pinboard_brief_review operation status with brief_artifact_ref_id:{request.brief_artifact_ref_id} and the same roots. Report the named storage condition; do not replay after a committed effect.",
                    publication_recovery=f"Inspect the published selector under '{durable.work_root}' and resolve the named filesystem condition. After any committed publication, do not publish again merely to recover the response.",
                )
            if isinstance(publication, work_brief_models.WorkBriefFailure):
                return _brief_review_rejected(
                    _brief_review_failure_code(publication),
                    publication.message
                    + " Correct the named review binding against pinboard_brief_review operation status for the same brief reference and roots; independent assessment must remain independent. Report damaged accepted evidence to the human without rewriting it.",
                    "correct-input",
                    None,
                )
            if isinstance(publication, (DecisionFailure, PublishedArtifactRejected)):
                return _brief_review_decision_failure(publication)
            return _brief_review_publication_result(publication, correction, durable, store)
        case _ as unreachable:
            assert_never(unreachable)


def _brief_review_status(
    selected: work_brief_models.BriefReviewStatus,
    correction: contracts.BriefReviewCorrection,
    store: WorkStore,
    database_path: Path,
) -> execution.TypedOperationResult[contracts.BriefReviewResult]:
    schema: Literal["pinboard-mcp-brief-review-result/v2"] = "pinboard-mcp-brief-review-result/v2"
    checkpoint = selected.accepted_brief.checkpoint
    item_id = selected.accepted_brief.brief.item_id
    current_definition = queries.select_item_definition(store, WorkItemId(item_id))
    if isinstance(current_definition, DecisionFailure):
        match current_definition.code:
            case DecisionFailureCode.ITEM_NOT_FOUND:
                cause = f"its item '{item_id}' has no record"
            case DecisionFailureCode.ITEM_DEFINITION_INVALID:
                cause = f"item '{item_id}' has an invalid current definition"
            case _ as unreachable:
                assert_never(unreachable)
        return _brief_review_rejected(
            "WORK_BRIEF_INVALID",
            f"Cannot verify the brief against its current accepted definition because {cause}: "
            f"{current_definition.message} Report this stored state to the human; repeating this read cannot "
            "succeed until the item's accepted definition is restored.",
            "do-not-retry",
            FailureDetails(
                observed=(FailureFact("item_id", item_id),),
                mismatches=(),
                retry=RetryDisposition.DO_NOT_RETRY,
                effect=EffectDisposition.UNCHANGED,
                changed_surfaces=(),
                alternatives=(),
            ),
        )
    reference = selected.accepted_brief.reference
    brief_reference = contracts.ArtifactReferenceResult(
        int(reference.artifact_ref_id),
        "brief",
        reference.key,
        reference.revision,
        reference.selector,
        reference.content_sha256,
        reference.size_bytes,
        reference.accepted_revision,
    )
    checkpoint_digest = hashlib.sha256(work_briefs.canonical_checkpoint_bytes(checkpoint)).hexdigest()
    authority_digest = hashlib.sha256(
        work_briefs.canonical_reviewed_authority_set_bytes(checkpoint.reviewed_authorities)
    ).hexdigest()
    design_note = review_design_notes.read_review_design_note(
        SQLiteDesignNotes(database_path), selected.accepted_brief.brief, reference.artifact_ref_id
    )
    fields = (
        schema,
        brief_reference,
        reference.content_sha256,
        checkpoint_digest,
        authority_digest,
        current_definition.item_id,
        current_definition.definition_revision,
        current_definition.definition_digest,
        correction,
    )
    status: contracts.BriefReviewResult
    match selected:
        case work_brief_models.NoNeedsCorrectionEvidence():
            if design_note is None:
                status = contracts.BriefReviewNoEvidence(
                    *fields, False, "unchanged", "safe-to-repeat", (), "no-needs-correction-evidence"
                )
            else:
                status = contracts.BriefReviewNoEvidenceWithDesignNote(
                    *fields, False, "unchanged", "safe-to-repeat", (), "no-needs-correction-evidence", design_note
                )
        case work_brief_models.NeedsCorrectionEvidence(reference=review_reference, review=review):
            evidence = common._review_evidence_reference(review_reference)
            if design_note is None:
                status = contracts.BriefReviewNeedsCorrection(
                    *fields, False, "unchanged", "safe-to-repeat", (), "needs-correction", evidence, review
                )
            else:
                status = contracts.BriefReviewNeedsCorrectionWithDesignNote(
                    *fields, False, "unchanged", "safe-to-repeat", (), "needs-correction", evidence, review, design_note
                )
        case _ as unreachable:
            assert_never(unreachable)
    return execution.TypedOperationResult(status, "ok", None)


def _brief_review_publication_result(
    publication: AcceptedEvidencePublication,
    correction: contracts.BriefReviewCorrection,
    durable: DurableRoots,
    store: WorkStore,
) -> execution.TypedOperationResult[contracts.BriefReviewResult]:
    schema = "pinboard-mcp-brief-review-result/v2"
    surfaces: tuple[contracts.JobPublicationSurface, ...] = (
        *(("immutable-artifact",) if publication.artifact_created else ()),
        *(("accepted-artifact-reference", "ledger") if publication.ledger_changed else ()),
    )
    view_warning = (
        common._refresh_affected_views(
            durable, store, AffectedViews((), (), (), publication.aggregate_scope), datetime.now(UTC)
        ).warning
        if publication.ledger_changed
        else None
    )
    reference = common._review_evidence_reference(publication.reference)
    published = (reference, correction, True, "committed", "do-not-retry", surfaces)
    if surfaces and view_warning is None:
        return execution.TypedOperationResult(
            contracts.BriefReviewCommitted(schema, "committed", None, *published),
            "committed",
            str(reference.artifact_ref_id),
        )
    if surfaces and view_warning is not None:
        warning = contracts.WarningResult(view_warning.message, view_warning.repair)
        return execution.TypedOperationResult(
            contracts.BriefReviewCommittedWithWarning(schema, "committed-with-warning", warning, *published),
            "committed",
            str(reference.artifact_ref_id),
        )
    return execution.TypedOperationResult(
        contracts.BriefReviewUnchanged(
            schema,
            "unchanged",
            None,
            reference,
            correction,
            False,
            "unchanged",
            "retry-same-input",
            (),
        ),
        "unchanged",
        str(reference.artifact_ref_id),
    )


def _brief_review_rejected(
    code: BriefReviewRejectedCode,
    message: str,
    retry: Literal["correct-input", "do-not-retry"],
    details: FailureDetails | None,
) -> execution.TypedOperationResult[contracts.BriefReviewResult]:
    observed, mismatches = common._failure_evidence(details)
    return execution.TypedOperationResult(
        contracts.BriefReviewRejected(
            "pinboard-mcp-brief-review-result/v2",
            "rejected",
            code,
            message,
            False,
            "unchanged",
            retry,
            (),
            observed,
            mismatches,
        ),
        "rejected",
        None,
    )


def _brief_review_failure_code(failure: work_brief_models.WorkBriefFailure) -> BriefReviewRejectedCode:
    match failure.code:
        case work_brief_models.WorkBriefErrorCode.BRIEF_INVALID:
            return "WORK_BRIEF_INVALID"
        case work_brief_models.WorkBriefErrorCode.BRIEF_NOT_CANONICAL:
            return "WORK_BRIEF_NOT_CANONICAL"
        case work_brief_models.WorkBriefErrorCode.REVIEW_INVALID:
            return "WORK_BRIEF_REVIEW_INVALID"
        case work_brief_models.WorkBriefErrorCode.REVIEW_NOT_CANONICAL:
            return "WORK_BRIEF_REVIEW_NOT_CANONICAL"
        case work_brief_models.WorkBriefErrorCode.REVIEW_NOT_INDEPENDENT:
            return "WORK_BRIEF_REVIEW_NOT_INDEPENDENT"
        case work_brief_models.WorkBriefErrorCode.REVIEW_STALE:
            return "WORK_BRIEF_REVIEW_STALE"
        case _ as unreachable:
            assert_never(unreachable)


def _brief_review_decision_failure(
    failure: DecisionFailure[StaleWriteCode] | PublishedArtifactRejected,
) -> execution.TypedOperationResult[contracts.BriefReviewResult]:
    match failure:
        case PublishedArtifactRejected(details=details):
            observed, mismatches = common._failure_evidence(details)
            return execution.TypedOperationResult(
                contracts.BriefReviewPublishedRejection(
                    "pinboard-mcp-brief-review-result/v2",
                    "rejected",
                    "ACTION_NOT_AVAILABLE",
                    failure.message,
                    True,
                    "committed",
                    "do-not-retry",
                    ("immutable-artifact",),
                    observed,
                    mismatches,
                ),
                "rejected",
                None,
            )
        case DecisionFailure():
            return _brief_review_rejected("ACTION_NOT_AVAILABLE", failure.message, "correct-input", failure.details)
        case _ as unreachable:
            assert_never(unreachable)


def _brief_review_publication_failure(
    failure: ArtifactAcceptanceFailure | ArtifactWriteFailure, *, acceptance_recovery: str, publication_recovery: str
) -> execution.TypedOperationResult[contracts.BriefReviewResult]:
    schema = "pinboard-mcp-brief-review-result/v2"
    if isinstance(failure, ArtifactAcceptanceFailure):
        code = "ARTIFACT_ACCEPTANCE_FAILED"
        message = f"The review's accepted reference could not be committed. {failure.cause}"
        recovery = acceptance_recovery
    else:
        code = "ARTIFACT_PUBLICATION_FAILED"
        message = f"The review's immutable publication could not be completed. {failure.cause}"
        recovery = publication_recovery
    record: (
        contracts.BriefReviewInfrastructureFailure
        | contracts.BriefReviewBusyAfterPublication
        | contracts.BriefReviewInfrastructureUnchangedFailure
        | contracts.BriefReviewAcceptanceUnconfirmed
    )
    match failure.details:
        case UnconfirmedWriteDetails(changed_surfaces=surfaces):
            record = contracts.BriefReviewAcceptanceUnconfirmed(
                schema,
                "write-outcome-unconfirmed",
                "ARTIFACT_ACCEPTANCE_FAILED",
                str(failure.cause),
                None,
                "unconfirmed",
                "do-not-retry",
                ("immutable-artifact",) if surfaces else (),
                (),
                (),
                failure.selector,
                acceptance_recovery,
            )
        case PublishedFailureDetails(retry=retry):
            if retry == RetryDisposition.RETRY_SAME_INPUT:
                record = contracts.BriefReviewBusyAfterPublication(
                    schema,
                    "failed-after-publication",
                    "STORAGE_BUSY",
                    message,
                    True,
                    "committed",
                    "retry-same-input",
                    ("immutable-artifact",),
                    (),
                    (),
                    failure.selector,
                    RETRY_PUBLICATION,
                )
            else:
                record = contracts.BriefReviewInfrastructureFailure(
                    schema,
                    "failed-after-publication",
                    code,
                    message,
                    True,
                    "committed",
                    "do-not-retry",
                    ("immutable-artifact",),
                    (),
                    (),
                    failure.selector,
                    recovery,
                )
        case UnpublishedFailureDetails(retry=retry):
            record = contracts.BriefReviewInfrastructureUnchangedFailure(
                schema,
                "infrastructure-failure",
                code,
                message,
                False,
                "unchanged",
                common.publication_retry(retry),
                (),
                (),
                (),
                failure.selector,
                RETRY_PUBLICATION if retry == RetryDisposition.RETRY_SAME_INPUT else recovery,
            )
        case _ as unreachable:
            assert_never(unreachable)
    return execution.TypedOperationResult(record, "infrastructure-failure", failure.selector)


def _draft_file_error_code(code: FileIOErrorCode) -> BriefDraftExportRejectedCode:
    match code:
        case FileIOErrorCode.DIRECTORY_CREATE_FAILED:
            return "DIRECTORY_CREATE_FAILED"
        case FileIOErrorCode.DIRECTORY_INVALID:
            return "DIRECTORY_INVALID"
        case FileIOErrorCode.DIRECTORY_SYNC_FAILED:
            return "DIRECTORY_SYNC_FAILED"
        case FileIOErrorCode.DIRECTORY_VERIFY_FAILED:
            return "DIRECTORY_VERIFY_FAILED"
        case FileIOErrorCode.FILE_ALREADY_EXISTS:
            return "FILE_ALREADY_EXISTS"
        case FileIOErrorCode.FILE_PUBLISH_FAILED:
            return "FILE_PUBLISH_FAILED"
        case _ as unreachable:
            assert_never(unreachable)


def _brief_draft_export_rejected(
    code: BriefDraftExportRejectedCode,
    message: str,
    retry: Literal["correct-input", "do-not-retry"],
) -> execution.TypedOperationResult[contracts.BriefDraftExportResult]:
    return execution.TypedOperationResult(
        contracts.BriefDraftExportRejected(
            "pinboard-brief-draft-export-result/v1",
            "rejected",
            code,
            message,
            False,
            "unchanged",
            retry,
            (),
        ),
        "rejected",
        None,
    )


def _brief_draft_export(
    raw: Mapping[str, JsonValue], token: execution.CancellationToken
) -> execution.TypedOperationResult[contracts.BriefDraftExportResult]:
    token.checkpoint()
    try:
        request = msgspec.convert(raw, type=contracts.BriefDraftExportEnvelope, strict=True).request
        durable = common._resolve_durable(request.project_root, request.work_root)
    except (msgspec.ValidationError, ValueError, OSError) as error:
        return _brief_draft_export_rejected("BRIEF_DRAFT_EXPORT_REQUEST_INVALID", str(error), "correct-input")
    token.checkpoint()
    store = common.compose_store(durable)
    repository = ArtifactRepository(durable)
    try:
        selected = work_briefs.read_accepted_brief(store, repository, ArtifactRefId(request.brief_artifact_ref_id))
    except ArtifactError as error:
        return _brief_draft_export_rejected(
            "ARTIFACT_BYTES_INVALID",
            f"Cannot verify accepted brief {request.brief_artifact_ref_id} at work_root '{request.work_root}': "
            f"{error}. Report this exact reference and defect to the human; do not retry unchanged, reconstruct, "
            "or overwrite accepted bytes.",
            "do-not-retry",
        )
    if isinstance(selected, work_brief_models.WorkBriefFailure):
        code: BriefDraftExportRejectedCode = (
            "WORK_BRIEF_NOT_CANONICAL"
            if selected.code == work_brief_models.WorkBriefErrorCode.BRIEF_NOT_CANONICAL
            else "WORK_BRIEF_INVALID"
        )
        return _brief_draft_export_rejected(
            code,
            selected.message
            + f" Check accepted brief reference {request.brief_artifact_ref_id} at work_root '{request.work_root}'.",
            "correct-input",
        )
    source_plan: brief_source_models.BriefSourcePlan | None = None
    if request.source_plan is not None:
        if not (
            isinstance(selected.brief, work_brief_models.WorkBrief)
            and isinstance(selected.brief.checkpoint, work_brief_models.CrossBoundaryCheckpoint)
        ):
            return _brief_draft_export_rejected(
                "WORK_BRIEF_INVALID",
                "source_plan refresh applies only to pinboard-work-brief/v5 briefs with a cross-boundary checkpoint; "
                "pass source_plan:null for local or small briefs.",
                "correct-input",
            )
        plan_bytes = file_io.read_verified_input(Path(request.source_plan.path), request.source_plan.sha256)
        if isinstance(plan_bytes, file_io.SelectedInputFailure):
            return _brief_draft_export_rejected(plan_bytes.code, plan_bytes.message, "correct-input")
        decoded_plan = brief_source_codec.decode_brief_source_plan(plan_bytes)
        if isinstance(decoded_plan, brief_source_models.BriefSourceFailure):
            return _brief_draft_export_rejected("BRIEF_SOURCE_PLAN_INVALID", decoded_plan.message, "correct-input")
        source_plan = decoded_plan
    exported = work_briefs.export_work_brief_draft(
        selected.brief, base_revision=request.base_revision, source_plan=source_plan
    )
    if isinstance(exported, work_brief_models.WorkBriefFailure):
        return _brief_draft_export_rejected("WORK_BRIEF_INVALID", exported.message, "correct-input")
    draft_bytes, next_revision, effective_base, changed_authorities = exported
    destination = Path(request.destination).absolute()
    token.checkpoint()
    try:
        created = create_immutable(destination, draft_bytes)
    except ImmutableFilePublishedError as error:
        return execution.TypedOperationResult(
            contracts.BriefDraftExportPublishedFailure(
                "pinboard-brief-draft-export-result/v1",
                "committed-effect",
                "DIRECTORY_SYNC_FAILED",
                f"{error} The draft is visible at '{error.path}'; inspect that exact file and report the "
                "synchronization failure to the human. Do not replay export or delete the visible output.",
                str(error.path),
                True,
                "committed",
                "do-not-retry",
                ("selected-output",),
            ),
            "committed-effect",
            None,
        )
    except FileIOError as error:
        return _brief_draft_export_rejected(
            _draft_file_error_code(error.code),
            f"{error} Inspect the selected destination '{destination}' and resolve its named filesystem condition. "
            "If different draft bytes already occupy it, choose a fresh explicit destination; existing differing files "
            "are never overwritten.",
            "correct-input",
        )
    draft = (
        hashlib.sha256(draft_bytes).hexdigest(),
        len(draft_bytes),
        request.brief_artifact_ref_id,
        selected.brief.artifact_revision,
        next_revision,
        effective_base,
        changed_authorities,
    )
    schema = "pinboard-brief-draft-export-result/v1"
    if created:
        result = contracts.BriefDraftExportSuccess(
            schema, "exported", str(destination), True, *draft, True, "committed", "do-not-retry", ("selected-output",)
        )
        return execution.TypedOperationResult(result, "committed", None)
    unchanged = contracts.BriefDraftExportUnchanged(
        schema, "unchanged", str(destination), False, *draft, False, "unchanged", "safe-to-repeat", ()
    )
    return execution.TypedOperationResult(unchanged, "unchanged", None)


def _discover_roots(
    raw: Mapping[str, JsonValue], token: execution.CancellationToken
) -> execution.TypedOperationResult[contracts.RootDiscoveryResult]:
    """Resolve Git and path identities without opening a ledger or running trace preflight."""
    token.checkpoint()
    try:
        request = msgspec.convert(raw, type=contracts.RootDiscoveryRequest, strict=True)
        checkout, shared_repository = root.resolve_checkout_roots(Path(request.project_root))
        explicit = request.work_root
        if explicit is None:
            selected = file_io.discover_work_root(shared_repository, None)
            default_work_root = str(selected)
        else:
            selected = file_io.discover_work_root(shared_repository, Path(explicit))
            try:
                default_work_root = str(file_io.discover_work_root(shared_repository, None))
            except OSError, FileIOError:
                default_work_root = None
    except (msgspec.ValidationError, ValueError, OSError, RootError, FileIOError) as error:
        return execution.TypedOperationResult(
            contracts.RootDiscoveryRejected(
                "pinboard-root-discovery/v1",
                "rejected",
                "ROOT_DISCOVERY_INVALID",
                f"Cannot discover Pinboard roots: {error}. Supply an existing Git checkout as project_root and "
                "pass work_root null for the default, or repair the named path and retry.",
                False,
                "unchanged",
                "correct-input",
                (),
            ),
            "rejected",
            None,
        )
    return execution.TypedOperationResult(
        contracts.RootDiscoverySuccess(
            "pinboard-root-discovery/v1",
            "ok",
            str(checkout),
            str(shared_repository),
            default_work_root,
            str(selected),
            "default" if explicit is None else "explicit",
            False,
            "unchanged",
            "safe-to-repeat",
            (),
        ),
        "ok",
        None,
    )


def _overview_page_fits(page: query_models.DiscoveryPage) -> bool:
    content = execution.wire_content(page)
    return host_profiles.envelope_size(content, host_profiles.Representation.STRUCTURED_AND_TEXT) <= page.max_bytes


def _fit_overview_labels(page: query_models.DiscoveryPage) -> query_models.DiscoveryPage | None:
    """Find the longest uniform title prefix fitting this selection's complete envelope."""
    lower = 32
    upper = max(len(item.label) for item in page.items) - 1
    selected = None
    while lower <= upper:
        length = (lower + upper) // 2
        candidate = msgspec.structs.replace(
            page, items=tuple(msgspec.structs.replace(item, label=item.label[:length]) for item in page.items)
        )
        if _overview_page_fits(candidate):
            selected = candidate
            lower = length + 1
        else:
            upper = length - 1
    return selected


def _read_overview(
    raw: Mapping[str, JsonValue],
    token: execution.CancellationToken,
    profile: host_profiles.HostProfile,
) -> execution.TypedOperationResult[contracts.OverviewResult]:
    token.checkpoint()
    try:
        request = msgspec.convert(raw, type=contracts.OverviewRequest, strict=True)
    except msgspec.ValidationError:
        return _overview_rejected(
            "Cannot read overview: use valid project_root and work_root, max_items from 1 to 200, and continuation null to restart."
        )
    try:
        durable = common._resolve_durable(request.project_root, request.work_root)
    except (ValueError, OSError, RootError, FileIOError) as error:
        diagnostic = str(error)
        return _overview_rejected(
            diagnostic
            if len(diagnostic.encode()) <= 2000
            else "Cannot resolve overview roots. Use the exact initialized project's roots from the accepted task; a human must repair unavailable board storage before discovery can continue."
        )
    token.checkpoint()
    store = common.compose_store(durable)
    cursor = request.continuation
    after = 0 if cursor is None else cursor.after_position
    facts = store.read_overview_page(after, request.max_items)
    if cursor is not None and (
        cursor.queue_revision != facts.queue_revision
        or cursor.work_root != str(durable.work_root)
        or cursor.after_position >= facts.total_items
    ):
        return _overview_rejected(
            "Overview continuation is stale or invalid for this board. Restart pinboard_overview with the same roots, max_items from 1 to 200, and continuation null; discard the previous partial traversal."
        )
    token.checkpoint()
    items = facts.items
    max_bytes = host_profiles.measured_page_bytes(profile)
    target_items = min(host_profiles.overview_target_items(profile), len(items))
    board = views.board_pages(durable.work_root)
    while True:
        last = after if not items else items[-1].position
        page = query_models.DiscoveryPage(
            "pinboard-overview/v11",
            "sqlite-v21",
            facts.revision,
            facts.queue_revision,
            items,
            facts.total_items,
            facts.initiative_count,
            facts.unassigned_count,
            facts.off_roadmap_count,
            facts.next_unstarted,
            None
            if last == facts.total_items
            else query_models.OverviewCursor(facts.queue_revision, last, str(durable.work_root)),
            request.max_items,
            max_bytes,
            "same-queue-revision-current-page-facts-use-item-status-and-initiative",
            board,
        )
        if _overview_page_fits(page):
            return execution.TypedOperationResult(page, "ok", facts.revision)
        if items and len(items) == target_items and (compact := _fit_overview_labels(page)) is not None:
            return execution.TypedOperationResult(compact, "ok", facts.revision)
        if len(items) <= 1:
            return _overview_rejected(
                f"The overview row at position {items[0].position} cannot fit the {max_bytes}-byte host page. If its identity is known, use pinboard_item_status operation item and pinboard_initiative for placement. Otherwise ask the human to identify that queue entry."
                if items
                else f"Overview metadata cannot fit the {max_bytes}-byte host page. Ask the human to inspect the selected work root."
            )
        items = items[:-1]


def _overview_rejected(message: str) -> execution.TypedOperationResult[contracts.OverviewResult]:
    return execution.TypedOperationResult(
        contracts.OverviewRejected(
            "pinboard-mcp-overview-result/v1",
            "rejected",
            "OVERVIEW_INVALID",
            message,
            False,
            "unchanged",
            "correct-input",
            (),
            (),
            (),
        ),
        "rejected",
        None,
    )


def _order_rejected_code(code: OrderDecisionCode | StaleWriteCode) -> OrderRejectedCode:
    """Name the order rejection for each code service.reorder declares."""
    match code:
        case DecisionFailureCode.ACTION_NOT_AVAILABLE:
            return "ACTION_NOT_AVAILABLE"
        case DecisionFailureCode.TRANSITION_INPUT_INVALID:
            return "TRANSITION_INPUT_INVALID"
        case _ as unreachable:
            assert_never(unreachable)


def _order_rejected(
    code: OrderRejectedCode, message: str, details: FailureDetails | None, recovery: contracts.OrderRecovery | None
) -> execution.TypedOperationResult[contracts.OrderResult]:
    observed, mismatches = common._failure_evidence(details)
    return execution.TypedOperationResult(
        contracts.OrderRejected(
            "pinboard-mcp-order-result/v1",
            "rejected",
            code,
            message,
            False,
            "unchanged",
            "correct-input",
            (),
            observed,
            mismatches,
            recovery,
        ),
        "rejected",
        None,
    )


def _order(
    raw: Mapping[str, JsonValue], token: execution.CancellationToken
) -> execution.TypedOperationResult[contracts.OrderResult]:
    """Decode human-authorized order, commit under the shared lock, then refresh selected views."""
    token.checkpoint()
    try:
        # The published replacement leaf predates a tagged union. Select the leaf before decoding it exactly.
        supplied = raw.get("request")
        order = supplied.get("order") if isinstance(supplied, dict) else None
        request = (
            msgspec.convert(raw, type=contracts.PlaceOrderEnvelope, strict=True).request
            if isinstance(order, dict) and order.get("schema") == "pinboard-live-order-place/v1"
            else msgspec.convert(raw, type=contracts.OrderEnvelope, strict=True).request
        )
        durable = common._resolve_durable(request.project_root, request.work_root)
    except (msgspec.ValidationError, ValueError, OSError) as error:
        return _order_rejected("ORDER_INVALID", f"Cannot decode order request: {error}", None, None)
    recovery = contracts.OrderRecovery(
        "pinboard_overview",
        contracts.OverviewRequest(request.project_root, request.work_root, 200, None),
        "current-state-only-not-caller-commit-proof",
    )
    store = common.compose_store(durable)
    now = datetime.now(UTC)
    token.checkpoint()
    selected = (
        ReplaceOrder(request.order.expected_order, request.order.requested_order)
        if isinstance(request, contracts.OrderRequest)
        else request.order
    )
    result = service.apply_order(store, selected, TaskId(request.actor_task_id), HostId(request.actor_host_id), now)
    if isinstance(result, DecisionFailure):
        return _order_rejected(_order_rejected_code(result.code), result.message, result.details, recovery)
    committed = result.effect
    refreshed = common._refresh_affected_views(
        durable,
        store,
        affected_views_for_effect(committed),
        now,
    )
    warning = (
        None
        if refreshed.warning is None
        else contracts.WarningResult(
            refreshed.warning.message,
            shlex.join(
                (
                    "pinboard",
                    "--project-root",
                    request.project_root,
                    "--work-root",
                    str(durable.work_root),
                    "views",
                    "rebuild",
                )
            ),
        )
    )
    revision = committed.receipt.project_revision
    receipt = (revision, int(committed.receipt.history_id), True, "committed", "do-not-retry", ("ledger",))
    if isinstance(request, contracts.PlaceOrderRequest):
        after = result.change.after
        positions = {item: index for index, item in enumerate(after)}
        placements = tuple(_placed_item(after, positions[move.item_id]) for move in request.order.moves)
        if warning is None:
            return execution.TypedOperationResult(
                contracts.PlacementCommitted(
                    "pinboard-mcp-order-placement-result/v1", placements, "committed", *receipt, None, recovery
                ),
                "committed",
                str(revision),
            )
        return execution.TypedOperationResult(
            contracts.PlacementCommittedWithWarning(
                "pinboard-mcp-order-placement-result/v1",
                placements,
                "committed-with-warning",
                *receipt,
                warning,
                recovery,
            ),
            "committed-warning",
            str(revision),
        )
    schema = "pinboard-mcp-order-result/v1"
    order = result.change.after
    if warning is None:
        return execution.TypedOperationResult(
            contracts.OrderCommitted(schema, order, "committed", *receipt, None, recovery), "committed", str(revision)
        )
    return execution.TypedOperationResult(
        contracts.OrderCommittedWithWarning(schema, order, "committed-with-warning", *receipt, warning, recovery),
        "committed-warning",
        str(revision),
    )


def _placed_item(after: tuple[WorkItemId, ...], index: int) -> contracts.PlacedItem:
    return contracts.PlacedItem(
        after[index],
        index + 1,
        after[index - 1] if index else None,
        after[index + 1] if index + 1 < len(after) else None,
    )


def _parallel_preview(
    raw: Mapping[str, JsonValue], token: execution.CancellationToken
) -> execution.TypedOperationResult[contracts.ParallelPreviewResult]:
    """Read only exact selected constraints or explicit current portfolio facts; never launch work."""
    token.checkpoint()
    try:
        request = msgspec.convert(raw, type=contracts.ParallelPreviewEnvelope, strict=True).request
        durable = common._resolve_durable(request.project_root, request.work_root)
    except (msgspec.ValidationError, ValueError, OSError) as error:
        return execution.TypedOperationResult(
            contracts.ParallelPreviewRejected(
                "pinboard-mcp-parallel-preview-result/v1",
                "rejected",
                "PARALLEL_PREVIEW_INVALID",
                f"Cannot decode parallel preview: {error}",
                False,
                "unchanged",
                "correct-input",
                (),
                (),
                (),
            ),
            "rejected",
            None,
        )
    token.checkpoint()
    store = common.compose_store(durable)
    operation_time = datetime.now(UTC)
    match request:
        case contracts.SelectedParallelPreviewRequest(item_ids=item_ids):
            preview = queries.select_parallel_preview(store, selected=item_ids, now=operation_time)
        case contracts.AllSafeParallelPreviewRequest():
            preview = queries.project_current_parallel_preview(
                store.read_current_parallel_snapshot(operation_time), now=operation_time
            )
        case _ as unreachable:
            assert_never(unreachable)
    if isinstance(preview, query_models.ParallelSelectionInvalid):
        return execution.TypedOperationResult(
            contracts.ParallelPreviewRejected(
                "pinboard-mcp-parallel-preview-result/v1",
                "rejected",
                "PARALLEL_SELECTION_INVALID",
                preview.message
                + " Read pinboard_overview with the same exact roots, max_items:25 and continuation:null; follow continuation to verify all current item IDs, then correct the intended selection. This preview grants no launch authority.",
                False,
                "unchanged",
                "correct-input",
                (),
                (),
                (),
            ),
            "rejected",
            None,
        )
    token.checkpoint()
    view = queries.present_parallel_preview(preview)
    return execution.TypedOperationResult(
        contracts.ParallelPreviewSuccess(
            view.schema,
            view.revision,
            view.selection,
            view.safe,
            view.launchable,
            view.excluded,
            "ok",
            False,
            "unchanged",
            "safe-to-repeat",
            (),
        ),
        "ok",
        preview.revision,
    )


def _action_discovery_subject(
    reference: contracts.ActionIdentity | contracts.ActionSubject | None,
) -> tuple[decision_models.ActionSubjectKind, str] | None:
    match reference:
        case contracts.ActionIdentity(kind, subject):
            return decision_models.action_semantics(kind).subject_kind, subject
        case contracts.ItemActionSubject(item_id):
            return decision_models.ActionSubjectKind.ITEM, item_id
        case contracts.AttemptActionSubject(attempt_id):
            return decision_models.ActionSubjectKind.ATTEMPT, attempt_id
        case None:
            return None
        case _ as unreachable:
            assert_never(unreachable)


def _action_failure_details(
    failure: DecisionFailure[
        Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE, DecisionFailureCode.ATTEMPT_LEASE_REQUIRED]
    ],
    role: decision_models.Role,
    lease_id: LeaseId | None,
    generation: int | None,
    action_id: ActionId | None,
    reference: contracts.ActionIdentity | contracts.ActionSubject | None,
    project_root: str,
    work_root: str,
) -> FailureDetails:
    observations = (
        FailureFact("role", role.value),
        FailureFact("lease_id", lease_id),
        FailureFact("generation", generation),
        FailureFact("action_id", action_id),
    )
    subject = _action_discovery_subject(reference)
    if subject is not None:
        observations += (FailureFact("subject_kind", subject[0].value), FailureFact("subject_id", subject[1]))
    inspection_tool = tool_names.OVERVIEW_TOOL
    inspection_input: dict[str, JsonValue] = {"project_root": project_root, "work_root": work_root}
    match role:
        case decision_models.Role.WORKER:
            if subject is not None and subject[0] == decision_models.ActionSubjectKind.ATTEMPT:
                inspection_tool = tool_names.ATTEMPT_AUTHORITY_TOOL
                inspection_input = {"request": {**inspection_input, "operation": "status", "attempt_id": subject[1]}}
            note = common.ATTEMPT_LEASE_RECOVERY
        case decision_models.Role.PREPARER:
            if subject is not None and subject[0] == decision_models.ActionSubjectKind.ITEM:
                inspection_tool = tool_names.PREPARATION_AUTHORITY_TOOL
                inspection_input = {"request": {**inspection_input, "operation": "status", "item_id": subject[1]}}
            note = "Read pinboard_preparation_authority operation status for your accepted item's item_id before starting preparation again; do not borrow a conflicting lease."
        case decision_models.Role.PROJECT | decision_models.Role.OBSERVER:
            note = "Use current subject facts to rediscover only the intended supported action; discovery grants no mutation or human-decision authority."
        case _ as unreachable:
            assert_never(unreachable)
    if inspection_tool == tool_names.OVERVIEW_TOOL:
        inspection_input.update(max_items=25, continuation=None)
    observations += (
        FailureFact("next_step_tool", inspection_tool),
        FailureFact("next_step_input", msgspec.json.encode(inspection_input, order="sorted").decode()),
        FailureFact("next_step", note),
    )
    match failure.code:
        case DecisionFailureCode.ATTEMPT_LEASE_REQUIRED:
            return FailureDetails(
                observed=observations,
                mismatches=(
                    FailureMismatch(
                        "attempt_authority", "current active attempt lease and generation", "absent or stale"
                    ),
                ),
                retry=RetryDisposition.REACQUIRE_AUTHORITY,
                effect=EffectDisposition.UNCHANGED,
                changed_surfaces=(),
                alternatives=(),
            )
        case DecisionFailureCode.ACTION_NOT_AVAILABLE:
            return FailureDetails(
                observed=observations,
                mismatches=(FailureMismatch("legal_action", "currently available", "unavailable"),),
                retry=RetryDisposition.REFRESH_ACTION,
                effect=EffectDisposition.UNCHANGED,
                changed_surfaces=(),
                alternatives=(),
            )
        case _ as unreachable:
            assert_never(unreachable)


def _action_roots(request: contracts.ActionsRequest | contracts.SubjectActionsRequest) -> DurableRoots:
    """The intake advisory needs no saved board; all state-backed actions keep the initialized-root boundary."""
    if (
        isinstance(request, contracts.ProjectActionsRequest)
        and request.action_id is not None
        and request.action_id.kind == decision_models.ActionKind.CREATE_PROPOSAL
        and request.action_id.subject == "ledger"
    ):
        resolve_source_checkout_root(Path(request.project_root))
        work = Path(request.work_root).absolute()
        return DurableRoots(work.parent, (work.name,))
    return common._resolve_durable(request.project_root, request.work_root)


def _actions_actor(
    request: contracts.ActionsRequest | contracts.SubjectActionsRequest,
) -> tuple[decision_models.Role, LeaseId | None, int | None]:
    match request:
        case contracts.ObserverActionsRequest() | contracts.ObserverSubjectActionsRequest():
            return decision_models.Role.OBSERVER, None, None
        case contracts.ProjectActionsRequest() | contracts.ProjectSubjectActionsRequest():
            return decision_models.Role.PROJECT, None, None
        case (
            contracts.WorkerActionsRequest(lease_id=lease_id, generation=generation)
            | contracts.WorkerSubjectActionsRequest(lease_id=lease_id, generation=generation)
        ):
            return decision_models.Role.WORKER, LeaseId(lease_id), generation
        case (
            contracts.PreparerActionsRequest(lease_id=lease_id, generation=generation)
            | contracts.PreparerSubjectActionsRequest(lease_id=lease_id, generation=generation)
        ):
            return decision_models.Role.PREPARER, LeaseId(lease_id), generation
        case _ as unreachable:
            assert_never(unreachable)


def _action_subject(subject: contracts.ActionSubject) -> actions.ActionSubject:
    match subject:
        case contracts.ItemActionSubject(item_id):
            return actions.ItemActionSubject(WorkItemId(item_id))
        case contracts.AttemptActionSubject(attempt_id):
            return actions.AttemptActionSubject(AttemptId(attempt_id))
        case _ as unreachable:
            assert_never(unreachable)


def _read_actions(
    raw: Mapping[str, JsonValue],
    token: execution.CancellationToken,
    profile: host_profiles.HostProfile,
) -> execution.TypedOperationResult[contracts.ActionsResult]:
    token.checkpoint()
    try:
        request_raw = raw.get("request")
        request = (
            msgspec.convert(raw, type=contracts.SubjectActionsEnvelope, strict=True).request
            if isinstance(request_raw, dict) and "subject" in request_raw
            else msgspec.convert(raw, type=contracts.ActionsEnvelope, strict=True).request
        )
        durable = _action_roots(request)
    except (msgspec.ValidationError, ValueError, OSError, RootError, FileIOError) as error:
        return execution.TypedOperationResult(
            contracts.ActionsInvalid(
                "pinboard-mcp-actions-result/v1",
                "rejected",
                "ACTIONS_INVALID",
                f"Cannot discover actions: {error}. Use initialized roots and supply one subject selector, "
                "one action_id, or neither for all actions.",
                False,
                "unchanged",
                "correct-input",
                (),
                (),
                (),
            ),
            "rejected",
            None,
        )
    selected_role, selected_lease, selected_generation = _actions_actor(request)
    match request:
        case (
            contracts.ObserverSubjectActionsRequest(subject=wire_subject)
            | contracts.ProjectSubjectActionsRequest(subject=wire_subject)
            | contracts.WorkerSubjectActionsRequest(subject=wire_subject)
            | contracts.PreparerSubjectActionsRequest(subject=wire_subject)
        ):
            selected_action_id = None
        case (
            contracts.ObserverActionsRequest(action_id=selected_action_id)
            | contracts.ProjectActionsRequest(action_id=selected_action_id)
            | contracts.WorkerActionsRequest(action_id=selected_action_id)
            | contracts.PreparerActionsRequest(action_id=selected_action_id)
        ):
            wire_subject = None
        case _ as unreachable:
            assert_never(unreachable)
    token.checkpoint()
    selected_action = (
        None
        if selected_action_id is None
        else ActionId(f"{selected_action_id.kind.value}:{selected_action_id.subject}")
    )
    selection = selected_action if wire_subject is None else _action_subject(wire_subject)
    store = common.compose_store(durable)
    selected = actions.select_current_actions(
        store,
        selected_role,
        observed_at=datetime.now(UTC),
        lease_id=selected_lease,
        generation=selected_generation,
        selection=selection,
    )
    if isinstance(selected, routing.RouteClassificationRequired):
        return _actions_rejected(selected)
    if isinstance(selected, DecisionFailure):
        if (
            selected_action_id is not None
            and selected_action_id.kind == decision_models.ActionKind.COMPLETE
            and selected_role == decision_models.Role.PROJECT
        ):
            recovery = _unavailable_completion_recovery(store, AttemptId(selected_action_id.subject))
            if recovery is not None:
                return _actions_rejected(
                    _completion_warning(recovery.attempt_id, recovery.reason, request.project_root, request.work_root)
                )
        return _actions_rejected(
            DecisionFailure(
                selected.code,
                selected.message,
                _action_failure_details(
                    selected,
                    selected_role,
                    selected_lease,
                    selected_generation,
                    selected_action,
                    selected_action_id if wire_subject is None else wire_subject,
                    request.project_root,
                    request.work_root,
                ),
            )
        )
    token.checkpoint()
    artifacts = ArtifactRepository(durable)
    if wire_subject is not None:
        identities: list[contracts.ActionIdentity] = []
        for action in selected.actions:
            if isinstance(action, decision_models.CompleteAction) and not isinstance(
                _completion_availability(store, artifacts, action.capability.subject), actions.EligibleCompletion
            ):
                continue
            identities.append(contracts.ActionIdentity(action.kind, action.capability.subject))
        return execution.TypedOperationResult(
            contracts.SubjectActionsSuccess(
                "pinboard-mcp-subject-actions-result/v1",
                "ok",
                wire_subject,
                tuple(identities),
                False,
                "unchanged",
                "safe-to-repeat",
                (),
            ),
            "ok",
            None,
        )
    return _project_actions(
        selected,
        store,
        artifacts,
        request.project_root,
        request.work_root,
        selected_role,
        selected_action,
        profile,
    )


def _project_actions(
    selected: actions.ActionSelection,
    store: WorkStore,
    artifacts: ArtifactRepository,
    project_root: str,
    work_root: str,
    selected_role: decision_models.Role,
    selected_action: ActionId | None,
    profile: host_profiles.HostProfile,
) -> execution.TypedOperationResult[contracts.ActionsResult]:
    schema = "pinboard-mcp-actions-result/v1"
    projected_actions: list[contracts.ActionView] = []
    instruction_reader = instructions.load_catalog()
    for action in selected.actions:
        if selected_action is None and isinstance(action, decision_models.CompleteAction):
            continue
        projected = _mcp_action(
            action,
            store,
            project_root,
            work_root,
            focused=selected_action is not None,
            artifacts=artifacts,
            snapshot=selected.snapshot,
            caller_role=selected_role,
            profile=profile,
            instruction_reader=instruction_reader,
        )
        match projected:
            case DecisionFailure() | actions.AcceptedEvidenceDamaged() | _CloseCoverageUnavailable():
                return _actions_rejected(projected)
            case contracts.CompletionActionView():
                return execution.TypedOperationResult(
                    contracts.CompletionActionsSuccess(
                        schema, "ok", (projected,), False, "unchanged", "safe-to-repeat", ()
                    ),
                    "ok",
                    None,
                )
            case contracts.CloseActionView():
                return execution.TypedOperationResult(
                    contracts.CloseActionsSuccess(schema, "ok", (projected,), False, "unchanged", "safe-to-repeat", ()),
                    "ok",
                    None,
                )
            case contracts.ActionView():
                projected_actions.append(projected)
            case _ as unreachable:
                assert_never(unreachable)
    return execution.TypedOperationResult(
        contracts.ActionsSuccess(schema, "ok", tuple(projected_actions), False, "unchanged", "safe-to-repeat", ()),
        "ok",
        None,
    )


@dataclass(frozen=True, slots=True)
class _CloseCoverageUnavailable:
    """A focused close whose planned-replacement coverage cannot be reported from the retained definitions."""

    code: obligation_coverage.PairCoverageFailureCode
    message: str
    observed: tuple[FailureFact, ...]


type _ActionsRejection = (
    DecisionFailure[Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE, DecisionFailureCode.ATTEMPT_LEASE_REQUIRED]]
    | routing.RouteClassificationRequired
    | actions.AcceptedEvidenceDamaged
    | _CloseCoverageUnavailable
)


def _actions_rejected(failure: _ActionsRejection) -> execution.TypedOperationResult[contracts.ActionsResult]:
    """Project one actions rejection; an unavailable action is always refreshable, damaged evidence never."""
    schema = "pinboard-mcp-actions-result/v1"
    record: (
        contracts.ActionUnavailable
        | contracts.AttemptLeaseRequired
        | contracts.ActionRouteClassificationRequired
        | contracts.ActionEvidenceDamaged
        | contracts.ActionCoverageUnavailable
    )
    match failure:
        case DecisionFailure():
            observed, mismatches = common._failure_evidence(failure.details)
            match failure.code:
                case DecisionFailureCode.ACTION_NOT_AVAILABLE:
                    record = contracts.ActionUnavailable(
                        schema,
                        "rejected",
                        "ACTION_NOT_AVAILABLE",
                        failure.message,
                        False,
                        "unchanged",
                        "refresh-action",
                        (),
                        observed,
                        mismatches,
                    )
                case DecisionFailureCode.ATTEMPT_LEASE_REQUIRED:
                    record = contracts.AttemptLeaseRequired(
                        schema,
                        "rejected",
                        "ATTEMPT_LEASE_REQUIRED",
                        failure.message,
                        False,
                        "unchanged",
                        "reacquire-authority",
                        (),
                        observed,
                        mismatches,
                    )
                case _ as unreachable:
                    assert_never(unreachable)
        case routing.RouteClassificationRequired():
            observed, mismatches = common._failure_evidence(failure.details)
            record = contracts.ActionRouteClassificationRequired(
                schema,
                "rejected",
                "ROUTE_CLASSIFICATION_REQUIRED",
                failure.message,
                False,
                "unchanged",
                "correct-input",
                (),
                observed,
                mismatches,
            )
        case actions.AcceptedEvidenceDamaged():
            record = contracts.ActionEvidenceDamaged(
                schema,
                "rejected",
                "ACTION_NOT_AVAILABLE",
                failure.message,
                False,
                "unchanged",
                "do-not-retry",
                (),
                tuple(contracts.FailureObservation(fact.field, fact.value) for fact in failure.observed),
                tuple(
                    contracts.FailureMismatch(fact.field, fact.expected, fact.observed) for fact in failure.mismatches
                ),
            )
        case _CloseCoverageUnavailable():
            match failure.code:
                case DecisionFailureCode.ITEM_NOT_FOUND:
                    code: diagnostic_codes.ActionCoverageUnavailableCode = "ITEM_NOT_FOUND"
                case DecisionFailureCode.ITEM_DEFINITION_INVALID:
                    code = "ITEM_DEFINITION_INVALID"
                case _ as unreachable:
                    assert_never(unreachable)
            record = contracts.ActionCoverageUnavailable(
                schema,
                "rejected",
                code,
                failure.message,
                False,
                "unchanged",
                "do-not-retry",
                (),
                tuple(contracts.FailureObservation(fact.field, fact.value) for fact in failure.observed),
                (),
            )
        case _ as unreachable:
            assert_never(unreachable)
    return execution.TypedOperationResult(record, "rejected", None)


def _mcp_action(
    action: decision_models.Action,
    store: WorkStore,
    project_root: str,
    work_root: str,
    *,
    focused: bool,
    snapshot: LedgerSnapshot,
    caller_role: decision_models.Role,
    profile: host_profiles.HostProfile,
    instruction_reader: instructions.InstructionReader,
    artifacts: ArtifactRepository,
) -> (
    DecisionResult[
        contracts.ActionView | contracts.CompletionActionView | contracts.CloseActionView,
        Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE],
    ]
    | actions.AcceptedEvidenceDamaged
    | _CloseCoverageUnavailable
):
    """Project a legal action; focused ending detail adds its current decision evidence."""
    anchor = routing.action_definition(snapshot, action)
    projected = actions.project_action(action, include_input_contract=True)
    procedure = instructions.action_instructions(
        instruction_reader, action.kind, caller_role, profile, None if anchor is None else anchor.definition.route_facts
    )
    identity = contracts.ActionIdentity(projected.kind, projected.subject)
    invocation = contracts.action_invocation(projected, project_root, work_root)
    if isinstance(action, decision_models.CompleteAction) and focused:
        completion = _completion_availability(store, artifacts, action.capability.subject)
        if isinstance(completion, query_models.CompletionCandidateRequired):
            return _completion_warning(
                completion.attempt_id,
                "Terminal completion lacks a protected current review candidate.",
                project_root,
                work_root,
            )
        if isinstance(completion, query_models.CompletionRecoveryRequired):
            return _completion_warning(completion.attempt_id, completion.reason, project_root, work_root)
        if isinstance(completion, (DecisionFailure, actions.AcceptedEvidenceDamaged)):
            return completion
        return contracts.CompletionActionView(
            identity,
            projected.label,
            projected.subject_revision,
            projected.authorization,
            projected.lease_id,
            projected.generation,
            projected.semantics,
            actions.completion_input_contract(completion, projected.semantics),
            invocation,
            procedure,
        )
    if isinstance(action, decision_models.CloseAction) and focused:
        facts = store.read_obligation_coverage(action.capability.subject, None)
        replacement_item = facts.replacement_item
        coverage = None if replacement_item is None else obligation_coverage.report_pair(facts, replacement_item)
        if isinstance(coverage, DecisionFailure):
            return _close_coverage_unavailable(coverage, facts)
        return contracts.CloseActionView(
            identity,
            projected.label,
            projected.subject_revision,
            projected.authorization,
            projected.lease_id,
            projected.generation,
            projected.semantics,
            projected.input_contract,
            invocation,
            procedure,
            coverage,
        )
    return contracts.ActionView(
        identity,
        projected.label,
        projected.subject_revision,
        projected.authorization,
        projected.lease_id,
        projected.generation,
        projected.semantics,
        projected.input_contract,
        invocation,
        procedure,
    )


def _close_coverage_unavailable(
    failure: DecisionFailure[obligation_coverage.PairCoverageFailureCode], facts: obligation_coverage.CoverageFacts
) -> _CloseCoverageUnavailable:
    """State the stored-state cause without the coverage tool's retry advice, which this action does not offer."""
    observed = (
        FailureFact("source_item", str(facts.source_item)),
        FailureFact("replacement_item", None if facts.replacement_item is None else str(facts.replacement_item)),
    )
    match failure.code:
        case DecisionFailureCode.ITEM_NOT_FOUND:
            missing = (
                f"source '{facts.source_item}'" if facts.source is None else f"replacement '{facts.replacement_item}'"
            )
            return _CloseCoverageUnavailable(
                failure.code,
                f"Close coverage cannot be reported because coverage {missing} has no retained definition. "
                "Report this stored state to the human; repeating this action cannot succeed until it changes.",
                observed,
            )
        case DecisionFailureCode.ITEM_DEFINITION_INVALID:
            return _CloseCoverageUnavailable(failure.code, failure.message, observed)
        case _ as unreachable:
            assert_never(unreachable)


def _completion_availability(
    store: WorkStore, artifacts: ArtifactRepository, attempt_id: AttemptId
) -> actions.CompletionAvailability:
    """Translate artifact read failures for both focused completion selectors."""
    try:
        return actions.read_completion_availability(store, artifacts, attempt_id)
    except ArtifactError as error:
        return actions.AcceptedEvidenceDamaged(
            f"Accepted attempt brief could not be verified: {error}. Report the exact accepted brief and defect to the human; do not retry unchanged, reconstruct or overwrite accepted bytes.",
            (FailureFact("attempt_id", str(attempt_id)),),
            (
                FailureMismatch(
                    "accepted_brief_bytes",
                    "match the accepted selector, size, and SHA-256",
                    "unreadable or mismatched",
                ),
            ),
        )


def _completion_warning(
    attempt_id: AttemptId,
    reason: str,
    project_root: str,
    work_root: str,
) -> DecisionFailure[Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE]]:
    """Report pending closure evidence with one read-only inspection."""
    inspection: dict[str, JsonValue] = {
        "project_root": project_root,
        "work_root": work_root,
        "attempt_id": str(attempt_id),
        "reconciliation": None,
    }
    return DecisionFailure(
        DecisionFailureCode.ACTION_NOT_AVAILABLE,
        f"{reason} Inspect this attempt's accepted work and current evidence before deciding what remains.",
        FailureDetails(
            observed=(
                FailureFact("attempt_id", str(attempt_id)),
                FailureFact("completion_inspection_tool", tool_names.ATTEMPT_INSPECT_TOOL),
                FailureFact("completion_inspection_input", msgspec.json.encode(inspection, order="sorted").decode()),
            ),
            mismatches=(),
            retry=RetryDisposition.REFRESH_ACTION,
            effect=EffectDisposition.UNCHANGED,
            changed_surfaces=(),
            alternatives=(),
        ),
    )


def _unavailable_completion_recovery(
    store: WorkStore,
    attempt_id: AttemptId,
) -> query_models.CompletionRecoveryRequired | None:
    """Explain why a focused completion action is absent without broad artifact reads."""
    completion = store.read_completion_context(attempt_id)
    if completion is None or not isinstance(completion.attempt, query_models.NonterminalAttemptContextFacts):
        return None
    attempt = completion.attempt
    item = attempt.work_item
    if not item.replacement_resolved:
        return query_models.CompletionRecoveryRequired(
            attempt_id,
            "Completion is withheld until the unresolved replacement is recorded or its temporary cost is explicitly retained.",
        )
    if (attempt.accepted_scope_revision, attempt.accepted_scope_digest) != (
        item.current_definition_revision,
        item.current_definition_digest,
    ):
        return query_models.CompletionRecoveryRequired(
            attempt_id,
            "Completion is withheld because the stale accepted attempt binding differs from the current definition.",
        )
    return None


def _evidence_reference(path: Path) -> contracts.EvidenceReference:
    try:
        content = path.read_bytes()
    except FileNotFoundError:
        return contracts.EvidenceAbsent(str(path))
    return contracts.EvidencePresent(str(path), hashlib.sha256(content).hexdigest(), len(content))


def _current_candidate_review(
    durable: DurableRoots,
    store: WorkStore,
    context: query_models.NonterminalAttemptContextFacts,
    brief: work_brief_models.AcceptedBrief,
    result: contracts.EvidenceReference,
    review: contracts.EvidenceReference,
) -> tuple[review_operations.CurrentCandidateReview | None, contracts.CandidateReviewReference]:
    if not (
        context.state == work_models.AttemptState.REVIEW
        and context.candidate_revision is not None
        and isinstance(result, contracts.EvidencePresent)
        and isinstance(review, contracts.EvidencePresent)
    ):
        return None, contracts.CandidateReviewAbsent()
    snapshot = store.read_candidate_snapshot_context(AttemptId(context.attempt_id))
    subject = review_operations.ready_record_subject(
        brief,
        context.candidate_revision,
        None if snapshot is None else snapshot.reference,
        context.brief_reference,
        review_operations.AttemptEvidenceDigests(result.sha256, review.sha256),
    )
    current = (
        None if subject is None else review_operations.read_ready_record(store, ArtifactRepository(durable), subject)
    )
    if current is None:
        return None, contracts.CandidateReviewAbsent()
    reference = current.reference
    return current, contracts.CandidateReviewPresent(
        int(reference.artifact_ref_id),
        reference.selector,
        reference.content_sha256,
        reference.size_bytes,
        reference.accepted_revision,
    )


def _live_item_action(
    action: decision_models.RecordReplacementAction
    | decision_models.RetainTemporarilyAction
    | decision_models.ReviseWorkItemAction,
) -> contracts.LiveItemAction:
    match action:
        case decision_models.RecordReplacementAction():
            return contracts.LiveItemAction("record-replacement")
        case decision_models.RetainTemporarilyAction():
            return contracts.LiveItemAction("retain-temporarily")
        case decision_models.ReviseWorkItemAction():
            return contracts.LiveItemAction("revise-item")
        case _ as unreachable:
            assert_never(unreachable)


def _held_item_action(
    action: decision_models.RecordReplacementAction
    | decision_models.CloseAction
    | decision_models.RetainTemporarilyAction
    | decision_models.ReviseWorkItemAction
    | decision_models.ResumeAction,
) -> contracts.HeldItemAction:
    match action:
        case decision_models.RecordReplacementAction():
            return contracts.HeldItemAction("record-replacement")
        case decision_models.CloseAction():
            return contracts.HeldItemAction("close")
        case decision_models.RetainTemporarilyAction():
            return contracts.HeldItemAction("retain-temporarily")
        case decision_models.ReviseWorkItemAction():
            return contracts.HeldItemAction("revise-item")
        case decision_models.ResumeAction():
            return contracts.HeldItemAction("resume")
        case _ as unreachable:
            assert_never(unreachable)


def _active_legal_action(action: decision_models.ActiveAttemptLegalAction) -> contracts.ActiveLegalAction:
    match action:
        case decision_models.ContinueAction():
            return contracts.ActiveAttemptAction("continue")
        case decision_models.DispatchAction():
            return contracts.ActiveAttemptAction("dispatch")
        case decision_models.RecordAmendmentAction():
            return contracts.ActiveAttemptAction("record-amendment")
        case decision_models.RebindAttemptAction():
            return contracts.ActiveAttemptAction("rebind-attempt")
        case decision_models.PauseAction():
            return contracts.ActiveAttemptAction("pause")
        case decision_models.BlockAttemptAction():
            return contracts.ActiveAttemptAction("block")
        case decision_models.CompleteAction():
            return contracts.ActiveAttemptAction("complete")
        case (
            decision_models.RecordReplacementAction()
            | decision_models.RetainTemporarilyAction()
            | decision_models.ReviseWorkItemAction()
        ):
            return _live_item_action(action)
        case _ as unreachable:
            assert_never(unreachable)


def _review_legal_action(action: decision_models.ReviewAttemptLegalAction) -> contracts.ReviewLegalAction:
    match action:
        case decision_models.ReturnForCorrectionAction():
            return contracts.ReviewAttemptAction("return-for-correction")
        case decision_models.ReviewCandidateAction():
            return contracts.ReviewAttemptAction("review-candidate")
        case decision_models.RefreshBaseAction():
            return contracts.ReviewAttemptAction("refresh-base")
        case decision_models.AcceptCheckpointAction():
            return contracts.ReviewAttemptAction("accept-checkpoint")
        case decision_models.AcceptReviewAndContinueAction():
            return contracts.ReviewAttemptAction("accept-review-and-continue")
        case decision_models.RecordAmendmentAction():
            return contracts.ReviewAttemptAction("record-amendment")
        case decision_models.CompleteAction():
            return contracts.ReviewAttemptAction("complete")
        case (
            decision_models.RecordReplacementAction()
            | decision_models.RetainTemporarilyAction()
            | decision_models.ReviseWorkItemAction()
        ):
            return _live_item_action(action)
        case _ as unreachable:
            assert_never(unreachable)


def _paused_legal_action(action: decision_models.PausedAttemptLegalAction) -> contracts.PausedLegalAction:
    match action:
        case decision_models.CompleteAction():
            return contracts.PausedAttemptAction("complete")
        case decision_models.RebindAttemptAction():
            return contracts.PausedAttemptAction("rebind-attempt")
        case (
            decision_models.RecordReplacementAction()
            | decision_models.CloseAction()
            | decision_models.RetainTemporarilyAction()
            | decision_models.ReviseWorkItemAction()
            | decision_models.ResumeAction()
        ):
            return _held_item_action(action)
        case _ as unreachable:
            assert_never(unreachable)


def _active_next_action(action: query_models.ActiveNextAction) -> contracts.ActiveNextAction:
    match action:
        case decision_models.ContinueAction():
            return contracts.ActiveNextAction("continue")
        case decision_models.RebindAttemptAction():
            return contracts.ActiveNextAction("rebind-attempt")
        case decision_models.PauseAction():
            return contracts.ActiveNextAction("pause")
        case decision_models.CompleteAction():
            return contracts.ActiveNextAction("complete")
        case _ as unreachable:
            assert_never(unreachable)


def _pending_relation(relation: query_models.PendingCandidateRelation) -> contracts.PendingCandidateRelation:
    match relation:
        case query_models.IntegrationRelation.CANDIDATE_PENDING_ON_ACCEPTED_BASE:
            return "candidate-pending-on-accepted-base"
        case query_models.IntegrationRelation.CANDIDATE_PENDING_ON_SQUASH_EQUIVALENT_BASE:
            return "candidate-pending-on-squash-equivalent-base"
        case _ as unreachable:
            assert_never(unreachable)


def _recoverable_status(status: query_models.RecoverableEffectStatus) -> Literal["denied", "unknown", "missing"]:
    match status:
        case query_models.RuntimeEffectStatus.DENIED:
            return "denied"
        case query_models.RuntimeEffectStatus.UNKNOWN:
            return "unknown"
        case None:
            return "missing"
        case _ as unreachable:
            assert_never(unreachable)


def _review_next_action(action: query_models.ReviewNextAction) -> contracts.ReviewNextAction:
    match action:
        case decision_models.AcceptCheckpointAction():
            return contracts.ReviewNextAction("accept-checkpoint")
        case decision_models.CompleteAction():
            return contracts.ReviewNextAction("complete")
        case decision_models.ReturnForCorrectionAction():
            return contracts.ReviewNextAction("return-for-correction")
        case _ as unreachable:
            assert_never(unreachable)


def _review_operation(operation: query_models.ReviewContinuationOperation) -> contracts.ReviewContinuationOperation:
    match operation:
        case query_models.ReviewActionContinuation(action=action, condition=condition):
            return contracts.ReviewContinuationAction(_review_next_action(action), condition)
        case query_models.ReviewContinuation(candidate_revision=candidate, required_capability=capability):
            return contracts.ContinuationReview(candidate, capability)
        case query_models.ReconcileRepositoryContinuation(candidate_revision=candidate, condition=condition):
            return contracts.ContinuationReconcileRepository(candidate, condition)
        case query_models.RefreshTargetContinuation(target_revision=target_revision):
            return contracts.ContinuationRefreshTarget(target_revision)
        case query_models.PermissionRecoveryContinuation(target_revision=target_revision, effect=effect, status=status):
            return contracts.ContinuationPermissionRecovery(target_revision, effect, _recoverable_status(status))
        case query_models.RepositoryDispositionContinuation(target_revision=target_revision, relation=relation):
            return contracts.ContinuationRepositoryDisposition(target_revision, _pending_relation(relation))
        case query_models.CommitThenReinspectContinuation(target_revision=target_revision, relation=relation):
            return contracts.ContinuationCommitThenReinspect(target_revision, _pending_relation(relation))
        case query_models.RepositoryCleanupContinuation(target_revision=target_revision):
            return contracts.ContinuationRepositoryCleanup(target_revision)
        case _ as unreachable:
            assert_never(unreachable)


def _held_next_action(action: query_models.HeldNextAction) -> contracts.HeldNextAction:
    match action:
        case decision_models.ResumeAction():
            return contracts.HeldNextAction("resume")
        case decision_models.CloseAction():
            return contracts.HeldNextAction("close")
        case _ as unreachable:
            assert_never(unreachable)


def _held_operation(operation: query_models.HeldContinuationOperation) -> contracts.HeldContinuationOperation:
    match operation:
        case query_models.HeldActionContinuation(action=action, condition=condition):
            return contracts.HeldContinuationAction(_held_next_action(action), condition)
        case query_models.DependencyContinuation(dependencies=dependencies):
            return contracts.ContinuationDependencies(dependencies)
        case _ as unreachable:
            assert_never(unreachable)


@overload
def _mcp_attempt_continuation(
    continuation: query_models.TerminalAttemptContinuation,
) -> contracts.TerminalAttemptContinuation: ...


@overload
def _mcp_attempt_continuation(
    continuation: query_models.NonterminalAttemptContinuation,
) -> contracts.NonterminalAttemptContinuation: ...


def _mcp_attempt_continuation(
    continuation: query_models.AttemptContinuation,
) -> contracts.AttemptContinuation:
    identity = (
        continuation.schema,
        continuation.attempt_id,
        continuation.item_id,
        continuation.revision,
    )
    match continuation:
        case query_models.TerminalAttemptContinuation():
            constructor: type[contracts.TerminalAttemptContinuation]
            match continuation:
                case query_models.CancelledAttemptContinuation():
                    constructor = contracts.CancelledAttemptContinuation
                case query_models.SupersededAttemptContinuation():
                    constructor = contracts.SupersededAttemptContinuation
                case query_models.TerminalAttemptContinuation():
                    constructor = contracts.TerminalAttemptContinuation
            return constructor(*identity, None, True, False, None, (), continuation.forbidden_routes)
        case query_models.ActiveAttemptContinuation():
            return contracts.ActiveAttemptContinuation(
                *identity,
                continuation.owner_task_id,
                False,
                False,
                contracts.ActiveContinuationAction(
                    _active_next_action(continuation.next_operation.action), continuation.next_operation.condition
                ),
                tuple(_active_legal_action(action) for action in continuation.legal_actions),
                continuation.forbidden_routes,
                continuation.decision_batch,
            )
        case query_models.ReviewAttemptContinuation():
            return contracts.ReviewAttemptContinuation(
                *identity,
                continuation.owner_task_id,
                False,
                False,
                _review_operation(continuation.next_operation),
                tuple(_review_legal_action(action) for action in continuation.legal_actions),
                continuation.forbidden_routes,
                continuation.decision_batch,
            )
        case query_models.PausedAttemptContinuation(pause_reason=pause_reason, unblocker=unblocker):
            return contracts.PausedAttemptContinuation(
                *identity,
                continuation.owner_task_id,
                False,
                False,
                _held_operation(continuation.next_operation),
                tuple(_paused_legal_action(action) for action in continuation.legal_actions),
                continuation.forbidden_routes,
                continuation.decision_batch,
                pause_reason,
                unblocker,
            )
        case query_models.BlockedAttemptContinuation(unblocker=unblocker):
            return contracts.BlockedAttemptContinuation(
                *identity,
                continuation.owner_task_id,
                False,
                False,
                _held_operation(continuation.next_operation),
                tuple(_held_item_action(action) for action in continuation.legal_actions),
                continuation.forbidden_routes,
                continuation.decision_batch,
                unblocker,
            )
        case _ as unreachable:
            assert_never(unreachable)


def _review_launch_invocations(
    project_root: str,
    work_root: str,
    continuation: query_models.NonterminalAttemptContinuation,
) -> contracts.ReviewLaunchInvocations | None:
    operation = continuation.next_operation
    if not isinstance(operation, query_models.ReviewContinuation):
        return None
    subject = (continuation.attempt_id, operation.candidate_revision, None, None)
    return contracts.ReviewLaunchInvocations(
        contracts.ReviewInvocation(
            "pinboard_review_job",
            contracts.ReviewStarterArguments(project_root, work_root, contracts.InitialReviewStarter(*subject)),
        ),
        contracts.ReviewInvocation(
            "pinboard_review_job",
            contracts.ReviewStarterArguments(
                project_root, work_root, contracts.PackageInitialReviewStarter(*subject, None)
            ),
        ),
        contracts.ReviewInvocation(
            "pinboard_review_job",
            contracts.ReviewStarterArguments(
                project_root, work_root, contracts.CorrectionReviewStarter(*subject, None)
            ),
        ),
        contracts.ReviewInvocation(
            "pinboard_review_job",
            contracts.ReviewStarterArguments(
                project_root, work_root, contracts.PackageCorrectionReviewStarter(*subject, None, None)
            ),
        ),
    )


def _mcp_candidate_recovery(
    durable: DurableRoots,
    store: WorkStore,
    context: query_models.AttemptContextFacts,
    attempt_id: str,
) -> contracts.CandidateRecovery | contracts.AttemptBriefInvalid:
    snapshot_context = store.read_candidate_snapshot_context(AttemptId(attempt_id))
    if snapshot_context is None:
        return contracts.CandidateRecoveryAbsent()
    try:
        snapshot_bytes = read_reference(durable.work_root, snapshot_context.reference)
        candidate = (
            context.candidate_revision if isinstance(context, query_models.NonterminalAttemptContextFacts) else None
        )
        evidence = candidate_snapshots.verify_candidate_snapshot_context(snapshot_context, candidate, snapshot_bytes)
    except (ArtifactError, ValueError) as error:
        return _attempt_brief_invalid(
            f"Accepted candidate snapshot '{durable.work_root / snapshot_context.reference.selector}' could not be verified: {error}. Report this accepted reference and defect to the human; do not retry unchanged, reconstruct or overwrite the snapshot.",
            FailureDetails(
                observed=(FailureFact("attempt_id", attempt_id),),
                mismatches=(
                    FailureMismatch(
                        "accepted_candidate_snapshot",
                        "canonical bytes matching the accepted receipt",
                        "unreadable, invalid, or mismatched",
                    ),
                ),
                retry=RetryDisposition.DO_NOT_RETRY,
                effect=EffectDisposition.UNCHANGED,
                changed_surfaces=(),
                alternatives=(),
            ),
        )
    return common._candidate_recovery_view(durable, evidence)


def _candidate_lineage_failure(attempt_id: str, message: str) -> contracts.AttemptBriefInvalid:
    return _attempt_brief_invalid(
        message
        + " Report the selected checkout, protected candidate and exact access/evidence defect to the human. Restore the named resource before reinspection; do not reset the checkout or rewrite accepted snapshot bytes.",
        FailureDetails(
            observed=(FailureFact("attempt_id", attempt_id),),
            mismatches=(FailureMismatch("candidate_lineage", "readable exact protected candidate", "unavailable"),),
            retry=RetryDisposition.DO_NOT_RETRY,
            effect=EffectDisposition.UNCHANGED,
            changed_surfaces=(),
            alternatives=(),
        ),
    )


def _candidate_lineage_for_disposition(
    project_root: str,
    durable: DurableRoots,
    store: WorkStore,
    context: query_models.NonterminalAttemptContextFacts,
    attempt_id: str,
    ready_review: bool,
    reconciliation: query_models.AttemptReconciliation | None,
) -> query_models.CandidateLineage | contracts.AttemptBriefInvalid | None:
    if (
        not ready_review
        or not isinstance(
            reconciliation, query_models.PendingOnAcceptedBase | query_models.PendingOnSquashEquivalentBase
        )
        or queries.pending_disposition_permission(reconciliation) is not None
    ):
        return None
    evidence = candidate_evidence.read_candidate_evidence(
        durable.work_root, store, AttemptId(attempt_id), context.candidate_revision
    )
    if isinstance(evidence, DecisionFailure):
        return _candidate_lineage_failure(
            attempt_id,
            f"Accepted candidate snapshot could not be revalidated: {evidence.message}",
        )
    try:
        source_checkout = resolve_source_checkout_root(Path(project_root))
        lineage = candidate_evidence.observe_candidate_lineage(source_checkout, evidence)
    except RootError as error:
        return _candidate_lineage_failure(
            attempt_id,
            f"Cannot reobserve the protected candidate checkout: {error}",
        )
    if isinstance(lineage, DecisionFailure):
        return _candidate_lineage_failure(attempt_id, lineage.message)
    return lineage


def _inspection_context(
    store: ports.AttemptInspectionContextReader, attempt_id: AttemptId
) -> (
    query_models.AttemptContextFacts
    | execution.TypedOperationResult[contracts.AttemptNotFound | contracts.AttemptReceiptDamaged]
):
    context = store.read_attempt_inspection_context(attempt_id)
    if context is None:
        return execution.TypedOperationResult(
            contracts.AttemptNotFound(
                "pinboard-mcp-attempt-inspection-result/v2",
                "rejected",
                "ATTEMPT_NOT_FOUND",
                f"Attempt '{attempt_id}' does not exist. Check the exact roots and accepted attempt_id; pinboard_item_status operation item for the accepted item lists its current attempt. Do not create a new task or attempt merely to satisfy this read.",
                False,
                "unchanged",
                "correct-input",
                (),
                (),
                (),
            ),
            "rejected",
            None,
        )
    if isinstance(context, query_models.DamagedTransitionReceipt):
        observed, mismatches = _damaged_receipt_evidence(context)
        return execution.TypedOperationResult(
            contracts.AttemptReceiptDamaged(
                "pinboard-mcp-attempt-inspection-result/v2",
                "rejected",
                "TRANSITION_RECEIPT_DAMAGED",
                queries.damaged_receipt_message(context),
                False,
                "unchanged",
                "do-not-retry",
                (),
                observed,
                mismatches,
                queries.damaged_receipt_recovery(context),
            ),
            "rejected",
            None,
        )
    return context


@dataclass(frozen=True, slots=True)
class _LiveAttemptInspectionContext:
    attempt: query_models.NonterminalAttemptContextFacts
    brief: work_brief_models.AcceptedBrief
    brief_identity: contracts.AcceptedBriefIdentity


def _read_live_attempt_inspection_context(
    durable: DurableRoots,
    store: WorkStore,
    context: query_models.NonterminalAttemptContextFacts,
) -> _LiveAttemptInspectionContext | contracts.AttemptBriefInvalid:
    """Verify bytes and match the stored reference before pairing the live attempt with its brief."""
    reference = context.brief_reference
    brief_reference_facts = (
        FailureFact("attempt_id", context.attempt_id),
        FailureFact("artifact_ref_id", int(context.brief_artifact_ref_id)),
        FailureFact("selector", reference.selector),
    )
    try:
        brief = work_briefs.decode_canonical_accepted_brief(read_reference(durable.work_root, reference))
    except ArtifactError as error:
        return _attempt_brief_invalid(
            f"Accepted attempt brief could not be verified: {error}. Report the exact accepted brief and defect to the human; do not retry unchanged, reconstruct or overwrite accepted bytes.",
            FailureDetails(
                observed=(
                    *brief_reference_facts,
                    FailureFact("sha256", reference.content_sha256),
                    FailureFact("size_bytes", reference.size_bytes),
                ),
                mismatches=(
                    FailureMismatch(
                        "accepted_brief_bytes",
                        "match the accepted selector, size, and SHA-256",
                        "unreadable or mismatched",
                    ),
                ),
                retry=RetryDisposition.DO_NOT_RETRY,
                effect=EffectDisposition.UNCHANGED,
                changed_surfaces=(),
                alternatives=(),
            ),
        )
    if isinstance(brief, work_brief_models.WorkBriefFailure):
        return _attempt_brief_invalid(
            brief.message
            + f" Report accepted brief '{durable.work_root / reference.selector}' and its canonical-content defect to the human; do not rewrite accepted bytes.",
            FailureDetails(
                observed=brief_reference_facts,
                mismatches=(FailureMismatch("accepted_brief", "canonical work brief", "invalid canonical content"),),
                retry=RetryDisposition.DO_NOT_RETRY,
                effect=EffectDisposition.UNCHANGED,
                changed_surfaces=(),
                alternatives=(),
            ),
        )
    if (failure := queries.validate_attempt_brief_identity(context, brief)) is not None:
        return _attempt_brief_invalid(
            failure.message
            + f" Report accepted brief '{durable.work_root / reference.selector}' and the current attempt identity mismatch to the human; do not normalize or rewrite accepted facts.",
            FailureDetails(
                observed=(
                    FailureFact("attempt_id", context.attempt_id),
                    FailureFact("brief_attempt_id", brief.attempt_id),
                    FailureFact("brief_item_id", brief.item_id),
                    FailureFact("brief_scope_revision", brief.accepted_scope.revision),
                    FailureFact("brief_scope_digest", brief.accepted_scope.digest),
                ),
                mismatches=(FailureMismatch("accepted_brief_identity", "match the current attempt", "different"),),
                retry=RetryDisposition.DO_NOT_RETRY,
                effect=EffectDisposition.UNCHANGED,
                changed_surfaces=(),
                alternatives=(),
            ),
        )
    stored_reference = store.read_artifact_reference_by_id(context.brief_artifact_ref_id)
    if stored_reference is None or (
        stored_reference.selector,
        stored_reference.content_sha256,
        stored_reference.size_bytes,
    ) != (reference.selector, reference.content_sha256, reference.size_bytes):
        return _attempt_brief_invalid(
            f"Accepted brief reference identity differs from attempt '{context.attempt_id}' at '{durable.work_root / reference.selector}'. Report the conflicting reference facts to the human; preserve accepted bytes and ledger state.",
            FailureDetails(
                observed=brief_reference_facts,
                mismatches=(
                    FailureMismatch(
                        "accepted_brief_reference",
                        "match the attempt brief reference",
                        "absent or different",
                    ),
                ),
                retry=RetryDisposition.DO_NOT_RETRY,
                effect=EffectDisposition.UNCHANGED,
                changed_surfaces=(),
                alternatives=(),
            ),
        )
    accepted_brief = contracts.AcceptedBriefIdentity(
        int(context.brief_artifact_ref_id),
        str(durable.work_root / reference.selector),
        reference.selector,
        reference.content_sha256,
        reference.size_bytes,
        stored_reference.accepted_revision,
        context.accepted_scope_revision,
        context.accepted_scope_digest,
    )
    return _LiveAttemptInspectionContext(context, brief, accepted_brief)


def _read_attempt_inspection(
    raw: Mapping[str, JsonValue], token: execution.CancellationToken
) -> execution.TypedOperationResult[contracts.AttemptInspectionResult]:
    token.checkpoint()
    try:
        request = msgspec.convert(raw, type=contracts.AttemptInspectRequest, strict=True)
        durable = common._resolve_durable(request.project_root, request.work_root)
    except (msgspec.ValidationError, ValueError, OSError) as error:
        return execution.TypedOperationResult(
            contracts.AttemptInspectInvalid(
                "pinboard-mcp-attempt-inspection-result/v2",
                "rejected",
                "ATTEMPT_INSPECT_INVALID",
                f"Cannot inspect attempt: {error}. Use reconciliation:null for ordinary inspection. "
                "For a resumed review, resend target_revision and relation, the applicable permissions as a mapping "
                "from effect names to allowed, denied or unknown, and cleanup_pending only for candidate-integrated.",
                False,
                "unchanged",
                "correct-input",
                (),
                (),
                (),
            ),
            "rejected",
            None,
        )
    store = common.compose_store(durable)
    context = _inspection_context(store, AttemptId(request.attempt_id))
    if isinstance(context, execution.TypedOperationResult):
        return execution.TypedOperationResult(context.record, context.classification, context.commit_reference)
    token.checkpoint()
    if isinstance(context, query_models.NonterminalAttemptContextFacts):
        inspection = _read_live_attempt_inspection_context(durable, store, context)
        if isinstance(inspection, contracts.AttemptBriefInvalid):
            return execution.TypedOperationResult(inspection, "rejected", None)
    else:
        inspection = context
    attempt_root = durable.work_root / "attempts" / request.attempt_id
    try:
        result = _evidence_reference(attempt_root / "result.md")
        review = _evidence_reference(attempt_root / "review.md")
        blocker = _evidence_reference(attempt_root / "blocker.md")
    except OSError as error:
        return execution.TypedOperationResult(
            _attempt_brief_invalid(
                f"Attempt evidence under '{attempt_root}' could not be inspected: {error}. Ask the human to restore access to the named evidence resource before reinspection; do not fabricate missing result or review evidence.",
                FailureDetails(
                    observed=(FailureFact("attempt_id", request.attempt_id),),
                    mismatches=(
                        FailureMismatch("attempt_evidence", "readable regular files or absence", "unreadable"),
                    ),
                    retry=RetryDisposition.DO_NOT_RETRY,
                    effect=EffectDisposition.UNCHANGED,
                    changed_surfaces=(),
                    alternatives=(),
                ),
            ),
            "rejected",
            None,
        )
    token.checkpoint()
    recovery = _mcp_candidate_recovery(durable, store, context, request.attempt_id)
    if isinstance(recovery, contracts.AttemptBriefInvalid):
        return execution.TypedOperationResult(recovery, "rejected", None)
    if isinstance(inspection, query_models.TerminalAttemptContextFacts):
        terminal = queries.project_terminal_attempt_continuation(inspection)
        return execution.TypedOperationResult(
            contracts.TerminalAttemptInspectionSuccess(
                "pinboard-mcp-attempt-inspection-result/v2",
                "ok",
                _mcp_attempt_continuation(terminal),
                recovery,
                None,
                result,
                review,
                blocker,
                False,
                "unchanged",
                "safe-to-repeat",
                (),
            ),
            "ok",
            str(inspection.project_revision),
        )
    context = inspection.attempt
    current_review, candidate_review = _current_candidate_review(
        durable, store, context, inspection.brief, result, review
    )
    candidate_lineage = _candidate_lineage_for_disposition(
        request.project_root,
        durable,
        store,
        context,
        request.attempt_id,
        current_review is not None,
        request.reconciliation,
    )
    if isinstance(candidate_lineage, contracts.AttemptBriefInvalid):
        return execution.TypedOperationResult(candidate_lineage, "rejected", None)
    continuation = queries.project_nonterminal_attempt_continuation(
        context,
        inspection.brief,
        request.reconciliation,
        candidate_lineage,
        current_review is not None,
    )
    if isinstance(continuation, DecisionFailure):
        details = continuation.details
        if details is None:
            details = FailureDetails(
                observed=(FailureFact("attempt_id", request.attempt_id),),
                mismatches=(FailureMismatch("continuation", "currently legal action", "unavailable"),),
                retry=RetryDisposition.REFRESH_ACTION,
                effect=EffectDisposition.UNCHANGED,
                changed_surfaces=(),
                alternatives=(),
            )
        observed, mismatches = common._failure_evidence(details)
        return execution.TypedOperationResult(
            contracts.AttemptActionUnavailable(
                "pinboard-mcp-attempt-inspection-result/v2",
                "rejected",
                "ACTION_NOT_AVAILABLE",
                continuation.message
                + f" Read pinboard_item_status operation item for '{context.work_item_id}' with the same roots and compare its review_verdict and current binding. Report an unresolved inconsistency to the human; do not choose a substitute task or lifecycle mutation.",
                False,
                "unchanged",
                "refresh-action",
                (),
                observed,
                mismatches,
            ),
            "rejected",
            None,
        )
    inspected = contracts.NonterminalAttemptInspectionSuccess(
        "pinboard-mcp-attempt-inspection-result/v2",
        "ok",
        _mcp_attempt_continuation(continuation),
        recovery,
        candidate_review,
        inspection.brief_identity,
        tuple(query_models.amendment_view(value) for value in context.amendments.current),
        result,
        review,
        blocker,
        False,
        "unchanged",
        "safe-to-repeat",
        (),
        _review_launch_invocations(request.project_root, request.work_root, continuation),
        instructions.native_document("recovery-launch"),
        _attempt_turn_continuation(continuation),
    )
    return execution.TypedOperationResult(inspected, "ok", str(context.project_revision))


def _attempt_turn_continuation(continuation: query_models.NonterminalAttemptContinuation) -> str | None:
    match continuation:
        case query_models.ActiveAttemptContinuation(attempt_id=attempt_id, item_id=item_id, decision_batch=None):
            return (
                f"Attempt '{attempt_id}' (item '{item_id}') is active with no pending user decision. "
                "Continue the next authorized step in this turn rather than stopping on a status report."
            )
        case query_models.ReviewAttemptContinuation(attempt_id=attempt_id, item_id=item_id, decision_batch=None):
            return (
                f"Attempt '{attempt_id}' (item '{item_id}') is in review with no pending user decision. "
                "Continue the next authorized review or disposition step in this turn rather than stopping on a "
                "status report."
            )
        case (
            query_models.ActiveAttemptContinuation()
            | query_models.ReviewAttemptContinuation()
            | query_models.PausedAttemptContinuation()
            | query_models.BlockedAttemptContinuation()
        ):
            return None
        case _ as unreachable:
            assert_never(unreachable)


def _attempt_brief_invalid(message: str, details: FailureDetails) -> contracts.AttemptBriefInvalid:
    observed, mismatches = common._failure_evidence(details)
    return contracts.AttemptBriefInvalid(
        "pinboard-mcp-attempt-inspection-result/v2",
        "rejected",
        "ATTEMPT_BRIEF_INVALID",
        message,
        False,
        "unchanged",
        "do-not-retry",
        (),
        observed,
        mismatches,
    )


def _verify_artifact(
    raw: Mapping[str, JsonValue], token: execution.CancellationToken
) -> execution.TypedOperationResult[contracts.ArtifactVerificationResult]:
    token.checkpoint()
    try:
        request = msgspec.convert(raw, type=contracts.ArtifactVerifyRequest, strict=True)
        durable = common._resolve_durable(request.project_root, request.work_root)
    except (msgspec.ValidationError, ValueError, OSError) as error:
        return execution.TypedOperationResult(
            contracts.ArtifactVerificationInvalid(
                "pinboard-mcp-artifact-verification-result/v1",
                "rejected",
                "ARTIFACT_VERIFY_INVALID",
                f"Cannot verify artifact request: {error}. "
                "Compare supplied project_root, work_root, artifact_ref_id, selector, sha256 and size_bytes with the "
                "exact producing response in available conversation/tool history; copy returned values exactly, "
                "never guess or pad a digest. For a worker/reviewer prompt, stop this invalid native context and ask "
                "the coordinator for a fresh launch under its dispatch/review-job recovery instructions, with unchanged "
                "native arguments; verify before reading the prompt. Never bypass verification or read an "
                "unverified prompt. If original response history is inaccessible, supported recovery is unavailable, "
                "or exact returned values still fail, preserve the full original response when available and the "
                "complete structured error and report them to the human/coordinator for investigation.",
                False,
                "unchanged",
                "correct-input",
                (),
                (),
                (),
            ),
            "rejected",
            None,
        )
    store = common.compose_store(durable)
    reference = store.read_artifact_reference_by_id(ArtifactRefId(request.artifact_ref_id))
    if reference is None:
        details = FailureDetails(
            (FailureFact("artifact_ref_id", request.artifact_ref_id),),
            (FailureMismatch("accepted_artifact_reference", "present", "absent"),),
            RetryDisposition.CORRECT_INPUT,
            EffectDisposition.UNCHANGED,
            (),
            (),
        )
        return _artifact_reference_mismatch(
            f"Accepted artifact reference {request.artifact_ref_id} does not exist under '{request.work_root}'. Check the exact work_root and obtain the intended accepted tuple from its producing operation; do not create a reference to satisfy verification.",
            details,
        )
    mismatches = tuple(
        FailureMismatch(field, expected, observed)
        for field, expected, observed in (
            ("selector", reference.selector, request.selector),
            ("sha256", reference.content_sha256, request.sha256),
            ("size_bytes", reference.size_bytes, request.size_bytes),
        )
        if expected != observed
    )
    observations = (
        FailureFact("artifact_ref_id", request.artifact_ref_id),
        FailureFact("selector", reference.selector),
        FailureFact("sha256", reference.content_sha256),
        FailureFact("size_bytes", reference.size_bytes),
    )
    if mismatches:
        return _artifact_reference_mismatch(
            "The supplied facts do not match the accepted artifact reference. Confirm this is the intended accepted artifact, then correct the supplied selector, SHA-256 or size from the reported mismatches; never silently select different bytes.",
            FailureDetails(
                observations,
                mismatches,
                RetryDisposition.CORRECT_INPUT,
                EffectDisposition.UNCHANGED,
                (),
                (),
            ),
        )
    verification = _verify_artifact_reference(durable, reference, token)
    if isinstance(verification, contracts.ArtifactVerified):
        return execution.TypedOperationResult(verification, "ok", str(reference.artifact_ref_id))
    return execution.TypedOperationResult(verification, "rejected", None)


def _artifact_reference_mismatch(
    message: str, details: FailureDetails
) -> execution.TypedOperationResult[contracts.ArtifactVerificationResult]:
    observed, mismatches = common._failure_evidence(details)
    return execution.TypedOperationResult(
        contracts.ArtifactReferenceMismatch(
            "pinboard-mcp-artifact-verification-result/v1",
            "rejected",
            "ARTIFACT_REFERENCE_MISMATCH",
            message,
            False,
            "unchanged",
            "correct-input",
            (),
            observed,
            mismatches,
        ),
        "rejected",
        None,
    )


def _lookup_brief(
    raw: Mapping[str, JsonValue], token: execution.CancellationToken
) -> execution.TypedOperationResult[contracts.BriefLookupResult]:
    """Recover one accepted brief receipt without publication, binding, or capture effects."""
    token.checkpoint()
    try:
        request = msgspec.convert(raw, type=contracts.BriefLookupRequest, strict=True)
        durable = common._resolve_durable(request.project_root, request.work_root)
    except (msgspec.ValidationError, ValueError, OSError, RootError) as error:
        project_root = raw.get("project_root")
        work_root = raw.get("work_root")
        attempt_id = raw.get("attempt_id")
        artifact_revision = raw.get("artifact_revision")
        return execution.TypedOperationResult(
            contracts.BriefLookupInvalid(
                "pinboard-mcp-brief-lookup-result/v1",
                "rejected",
                "BRIEF_LOOKUP_INVALID",
                f"Cannot look up brief for project_root={project_root!r}, work_root={work_root!r}, "
                f"attempt_id={attempt_id!r}, artifact_revision={artifact_revision!r}: {error}. "
                "Correct the named input or root condition, then repeat this read; do not replay publication.",
                False,
                "unchanged",
                "correct-input",
                (),
                (),
                (),
            ),
            "rejected",
            None,
        )
    reference = common.compose_store(durable).read_artifact_reference(
        work_models.ArtifactKind.BRIEF, request.attempt_id, request.artifact_revision
    )
    if reference is None:
        return execution.TypedOperationResult(
            contracts.BriefNotFound(
                "pinboard-mcp-brief-lookup-result/v1",
                "rejected",
                "BRIEF_NOT_FOUND",
                f"No accepted brief matches attempt '{request.attempt_id}' revision {request.artifact_revision} "
                f"under project_root '{request.project_root}', work_root '{request.work_root}'. "
                "Confirm these original request values. Absence does not prove the original publication had no "
                "partial immutable-file effect; report the lost publication and these values to the human for "
                "diagnosis. Do not reconstruct bytes or blindly replay publication.",
                False,
                "unchanged",
                "correct-input",
                (),
                (
                    contracts.FailureObservation("project_root", request.project_root),
                    contracts.FailureObservation("work_root", request.work_root),
                    contracts.FailureObservation("attempt_id", request.attempt_id),
                    contracts.FailureObservation("artifact_revision", request.artifact_revision),
                ),
                (contracts.FailureMismatch("accepted_brief_reference", "present", "absent"),),
            ),
            "rejected",
            None,
        )
    verification = _verify_artifact_reference(durable, reference, token)
    if isinstance(verification, contracts.ArtifactVerified):
        return execution.TypedOperationResult(verification, "ok", str(reference.artifact_ref_id))
    return execution.TypedOperationResult(verification, "rejected", None)


def _verify_artifact_reference(
    durable: DurableRoots,
    reference: stored_state.ArtifactReference,
    token: execution.CancellationToken,
) -> contracts.ArtifactVerified | contracts.ArtifactBytesInvalid:
    observations = (
        contracts.FailureObservation("artifact_ref_id", int(reference.artifact_ref_id)),
        contracts.FailureObservation("selector", reference.selector),
        contracts.FailureObservation("sha256", reference.content_sha256),
        contracts.FailureObservation("size_bytes", reference.size_bytes),
    )
    try:
        read_reference(durable.work_root, reference)
    except ArtifactError as error:
        return contracts.ArtifactBytesInvalid(
            "pinboard-mcp-artifact-verification-result/v1",
            "rejected",
            "ARTIFACT_BYTES_INVALID",
            f"Accepted artifact {reference.artifact_ref_id} at '{durable.work_root / reference.selector}' could not be verified: {error}. Report this exact reference and defect to the human; do not retry unchanged, reconstruct or overwrite accepted bytes.",
            False,
            "unchanged",
            "do-not-retry",
            (),
            observations,
            (
                contracts.FailureMismatch(
                    "artifact_bytes", "match accepted selector, size, and SHA-256", "unreadable or mismatched"
                ),
            ),
        )
    token.checkpoint()
    return contracts.ArtifactVerified(
        "pinboard-verified-artifact-reference/v1",
        int(reference.artifact_ref_id),
        reference.selector,
        reference.content_sha256,
        reference.size_bytes,
        reference.accepted_revision,
        True,
        False,
        "unchanged",
        "safe-to-repeat",
        (),
    )


def _fixture_review_rejected(
    resource: str, message: str, recovery: str, max_batch_bytes: int | None
) -> execution.TypedOperationResult[contracts.FixtureReviewResult]:
    result = contracts.FixtureReviewRejected(
        "pinboard-fixture-review-result/v1",
        "rejected",
        "FIXTURE_REVIEW_INVALID",
        resource,
        message,
        recovery,
        False,
        "unchanged",
        "correct-input",
        (),
    )
    if max_batch_bytes is not None and len(msgspec.json.encode(result)) > max_batch_bytes:
        result = msgspec.structs.replace(result, message="Selected input is invalid.")
        if len(msgspec.json.encode(result)) > max_batch_bytes:
            result = msgspec.structs.replace(
                result,
                resource="max_batch_bytes",
                message="The budget cannot fit the rejection's resource and correction.",
                recovery="Raise max_batch_bytes (up to 16000), or shorten selected paths, then restart with operation start.",
            )
    return execution.TypedOperationResult(result, "rejected", None)


def _fixture_page(
    request: contracts.FixtureReviewStartRequest | contracts.FixtureReviewContinueRequest,
    view: str,
    view_sha256: str,
    start: int,
    end: int,
    before_size: int,
    after_size: int,
    view_size: int,
) -> contracts.FixtureReviewPage:
    continuation = (
        contracts.FixtureReviewContinueRequest(
            request.project_root,
            request.work_root,
            request.before,
            request.after,
            request.recipe,
            request.max_batch_bytes,
            view_sha256,
            end,
        )
        if end < len(view)
        else None
    )
    return contracts.FixtureReviewPage(
        "pinboard-fixture-review-page/v1",
        "ok",
        request.before,
        before_size,
        request.after,
        after_size,
        request.recipe,
        view_sha256,
        view_size,
        start,
        end,
        view[start:end],
        request.max_batch_bytes,
        continuation,
        "presentation-only",
        False,
        "unchanged",
        "safe-to-repeat",
        (),
    )


def _fixture_review(
    raw: Mapping[str, JsonValue], token: execution.CancellationToken
) -> execution.TypedOperationResult[contracts.FixtureReviewResult]:
    """Verify two selected files, compare decoded fields and return one bound page without state access."""
    token.checkpoint()
    try:
        request = msgspec.convert(raw, type=contracts.FixtureReviewEnvelope, strict=True).request
    except (msgspec.ValidationError, ValueError) as error:
        return _fixture_review_rejected(
            "request",
            str(error),
            "Correct the request against pinboard_fixture_review's advertised start/continue schema.",
            None,
        )
    selected: list[bytes] = []
    selections: list[contracts.FixtureSource] = []
    for source in (request.before, request.after):
        path = Path(source.path)
        if not path.is_absolute():
            path = Path(request.project_root) / path
        path = path.absolute()
        acquired = fixture_review_files.read_verified_fixture(path, source.sha256)
        if isinstance(acquired, fixture_review.FixtureReviewFailure):
            return _fixture_review_rejected(
                acquired.resource,
                acquired.message,
                "Select the intended readable fixture and supply the SHA-256 of its complete bytes; restart with operation start.",
                request.max_batch_bytes,
            )
        selected.append(acquired)
        selections.append(contracts.FixtureSource(str(path), source.sha256))
        token.checkpoint()
    request = msgspec.structs.replace(request, before=selections[0], after=selections[1])
    view = fixture_review.render_fixture_review(
        selected[0],
        selected[1],
        request.recipe.repeat_text,
        request.recipe.repeat_count,
    )
    if isinstance(view, fixture_review.FixtureReviewFailure):
        source = request.before if view.resource == "before" else request.after
        return _fixture_review_rejected(
            source.path,
            view.message,
            "Select unambiguous UTF-8 JSON objects of serialized JSON strings, supply their exact hashes, and restart with operation start.",
            request.max_batch_bytes,
        )
    view_sha256 = hashlib.sha256(msgspec.json.encode((request.before, request.after, request.recipe, view))).hexdigest()
    match request:
        case contracts.FixtureReviewStartRequest():
            start = 0
        case contracts.FixtureReviewContinueRequest():
            start = request.start_character
            if request.view_sha256 != view_sha256 or start >= len(view):
                return _fixture_review_rejected(
                    "view",
                    "Continuation does not identify this exact source/recipe/view or an available character.",
                    "Restart with operation start for these exact sources and recipe, then follow its continuation verbatim.",
                    request.max_batch_bytes,
                )
        case _ as unreachable:
            assert_never(unreachable)
    token.checkpoint()
    page = _bounded_fixture_page(request, view, view_sha256, start, len(selected[0]), len(selected[1]))
    if not isinstance(page, contracts.FixtureReviewPage):
        return page
    token.checkpoint()
    return execution.TypedOperationResult(page, "read", None)


def _bounded_fixture_page(
    request: contracts.FixtureReviewStartRequest | contracts.FixtureReviewContinueRequest,
    view: str,
    view_sha256: str,
    start: int,
    before_size: int,
    after_size: int,
) -> contracts.FixtureReviewPage | execution.TypedOperationResult[contracts.FixtureReviewResult]:
    view_size = len(view.encode("utf-8"))
    # A final page has less metadata; price it first when its text can fit at all.
    if len(view) - start <= request.max_batch_bytes:
        page = _fixture_page(request, view, view_sha256, start, len(view), before_size, after_size, view_size)
        if len(msgspec.json.encode(page)) <= request.max_batch_bytes:
            return page
    low, high = start, min(len(view) - 1, start + request.max_batch_bytes)
    while low < high:
        end = (low + high + 1) // 2
        candidate = _fixture_page(request, view, view_sha256, start, end, before_size, after_size, view_size)
        if len(msgspec.json.encode(candidate)) <= request.max_batch_bytes:
            low = end
        else:
            high = end - 1
    if low == start:
        return _fixture_review_rejected(
            "max_batch_bytes",
            "The budget cannot fit page identities, continuation and one character.",
            "Raise max_batch_bytes (up to 16000), or shorten the selected paths/recipe, then restart with operation start.",
            request.max_batch_bytes,
        )
    return _fixture_page(request, view, view_sha256, start, low, before_size, after_size, view_size)
