"""Proposal, brief, lifecycle, and authority MCP mutation composition."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from shlex import quote
from typing import Literal, assert_never, overload
from uuid import uuid4

import msgspec

from pinboard import diagnostic_codes
from pinboard.adapters import (
    lifecycle_artifacts,
    lifecycle_operations,
    review_operations,
)
from pinboard.adapters.files import file_io, views
from pinboard.adapters.files import root as git_root
from pinboard.adapters.files.artifacts import ArtifactRepository, read_reference
from pinboard.adapters.files.errors import ArtifactError, FileIOError
from pinboard.adapters.files.file_io import DurableRoots
from pinboard.adapters.files.models import AffectedViews, ViewWarning
from pinboard.adapters.files.root import resolve_checkout_roots, resolve_source_checkout_root
from pinboard.adapters.generated_views import affected_views_for_effect
from pinboard.application import (
    action_models,
    authority_operations,
    brief_source_codec,
    brief_source_models,
    ports,
    proposals,
    queries,
    query_models,
    service,
    work_brief_models,
    work_briefs,
)
from pinboard.application.artifact_publication import (
    RETRY_PUBLICATION,
    AcceptedArtifactPublication,
    ArtifactAcceptanceFailure,
    ArtifactWriteFailure,
    PublishedArtifactRejected,
    PublishedFailureDetails,
    UnconfirmedWriteDetails,
    UnpublishedFailureDetails,
)
from pinboard.application.mutation_models import (
    AttemptAuthorityMutationResult,
    PreparationAuthorityMutationResult,
)
from pinboard.domain import authority_models, decision_models, work_models
from pinboard.domain.errors import (
    DecisionFailure,
    DecisionFailureCode,
    EffectDisposition,
    FailureDetails,
    FailureFact,
    FailureMismatch,
    RetryDisposition,
)
from pinboard.domain.identifiers import (
    ActionId,
    AttemptId,
    HostId,
    LeaseId,
    TaskId,
    WorkItemId,
)
from pinboard.mcp import common, contracts, execution, tool_names
from pinboard.mcp.contracts import JsonValue

# Transition and authority rejections both reach the shared retry decision, so their codes are its input.
# Selecting a transition adds the advisory-action refusal to every transition execution failure.
type TransitionOperationCode = (
    lifecycle_artifacts.ArtifactTransitionFailureCode | Literal[DecisionFailureCode.ACTION_NOT_MUTATING]
)
type TransitionRejectionCode = (
    TransitionOperationCode | Literal[DecisionFailureCode.ATTEMPT_LEASE_EXPIRED, DecisionFailureCode.LEASE_FENCED]
)
_ARCHITECTURE_IMPACT_KIND_PATH = "$.brief.checkpoint.architecture_impact.kind"
_ARCHITECTURE_IMPACT_KINDS = ("none", "read-only", "update-required")


type _ProposalRejectedFailureCode = Literal[
    DecisionFailureCode.PROPOSAL_INVALID,
    DecisionFailureCode.ITEM_ALREADY_EXISTS,
    DecisionFailureCode.ITEM_NOT_FOUND,
    DecisionFailureCode.ACTION_NOT_AVAILABLE,
    DecisionFailureCode.ITEM_DEFINITION_INVALID,
    DecisionFailureCode.ITEM_DEFINITION_LIFECYCLE_INVALID,
]


def _proposal_rejected_code(code: _ProposalRejectedFailureCode) -> diagnostic_codes.ProposalRejectedCode:
    match code:
        case DecisionFailureCode.PROPOSAL_INVALID:
            return "PROPOSAL_INVALID"
        case DecisionFailureCode.ITEM_ALREADY_EXISTS:
            return "ITEM_ALREADY_EXISTS"
        case DecisionFailureCode.ITEM_NOT_FOUND:
            return "ITEM_NOT_FOUND"
        case DecisionFailureCode.ACTION_NOT_AVAILABLE:
            return "ACTION_NOT_AVAILABLE"
        case DecisionFailureCode.ITEM_DEFINITION_INVALID:
            return "ITEM_DEFINITION_INVALID"
        case DecisionFailureCode.ITEM_DEFINITION_LIFECYCLE_INVALID:
            return "ITEM_DEFINITION_LIFECYCLE_INVALID"
        case _ as unreachable:
            assert_never(unreachable)


def _proposal_failure(
    failure: DecisionFailure[service.ProposalCreationFailureCode],
) -> execution.TypedOperationResult[contracts.ProposalResult]:
    schema = "pinboard-mcp-proposal-result/v2"
    match failure.code:
        case DecisionFailureCode.PROPOSAL_ALREADY_EXISTS:
            result: contracts.ProposalResult = contracts.ProposalDuplicate(
                schema,
                "rejected",
                "PROPOSAL_ALREADY_EXISTS",
                failure.message,
                False,
                "unchanged",
                "do-not-retry",
                (),
                (),
                (),
                "Read item status for the proposal_id before deciding whether any new proposal is needed.",
            )
        case (
            DecisionFailureCode.PROPOSAL_INVALID
            | DecisionFailureCode.ITEM_ALREADY_EXISTS
            | DecisionFailureCode.ITEM_NOT_FOUND
            | DecisionFailureCode.ACTION_NOT_AVAILABLE
            | DecisionFailureCode.ITEM_DEFINITION_INVALID
            | DecisionFailureCode.ITEM_DEFINITION_LIFECYCLE_INVALID
        ) as code:
            result = contracts.ProposalRejected(
                schema,
                "rejected",
                _proposal_rejected_code(code),
                failure.message,
                False,
                "unchanged",
                "correct-input",
                (),
                _observations(failure.details),
                (),
                None,
            )
        case _ as unreachable:
            assert_never(unreachable)
    return execution.TypedOperationResult(result, "rejected", None)


def _brief_failure(
    code: diagnostic_codes.BriefRejectedCode,
    message: str,
) -> execution.TypedOperationResult[contracts.BriefPublicationResult]:
    return execution.TypedOperationResult(
        contracts.BriefRejected(
            "pinboard-mcp-brief-publication-result/v1",
            "rejected",
            code,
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


def _brief_decode_failure(
    project_root: str,
    work_root: str,
    brief: JsonValue,
    error: msgspec.ValidationError,
) -> execution.TypedOperationResult[contracts.BriefPublicationResult]:
    message = f"Cannot decode brief publication request: {error}"
    if not str(error).endswith(f" - at `{_ARCHITECTURE_IMPACT_KIND_PATH}`"):
        return _brief_failure("WORK_BRIEF_INVALID", message)
    checkpoint = brief.get("checkpoint") if isinstance(brief, dict) else None
    if not isinstance(checkpoint, dict) or checkpoint.get("boundary") != "cross-boundary":
        return _brief_failure("WORK_BRIEF_INVALID", message)
    architecture_impact = checkpoint.get("architecture_impact")
    if not isinstance(architecture_impact, dict):
        return _brief_failure("WORK_BRIEF_INVALID", message)
    kind = architecture_impact.get("kind")
    if not isinstance(kind, str) or kind in _ARCHITECTURE_IMPACT_KINDS:
        return _brief_failure("WORK_BRIEF_INVALID", message)
    return execution.TypedOperationResult(
        contracts.BriefArchitectureImpactRejected(
            "pinboard-mcp-brief-publication-result/v1",
            "rejected",
            "WORK_BRIEF_INVALID",
            message,
            False,
            "unchanged",
            "correct-input",
            (),
            (contracts.BriefArchitectureImpactObservation(_ARCHITECTURE_IMPACT_KIND_PATH, kind),),
            (
                contracts.BriefArchitectureImpactMismatch(
                    _ARCHITECTURE_IMPACT_KIND_PATH,
                    "none | read-only | update-required",
                    kind,
                ),
            ),
            _ARCHITECTURE_IMPACT_KINDS,
            contracts.BriefContractStarterInvocation(
                tool_names.BRIEF_CONTRACT_TOOL,
                contracts.BriefContractStarterEnvelope(
                    contracts.CrossBoundaryStarterRequest(project_root, work_root, "cross-boundary")
                ),
            ),
        ),
        "rejected",
        None,
    )


def _proposal_created(
    raw: Mapping[str, JsonValue],
    token: execution.CancellationToken,
) -> execution.TypedOperationResult[contracts.ProposalResult]:
    token.checkpoint()
    try:
        request = msgspec.convert(raw, type=contracts.ProposalCreateRequest, strict=True)
        durable = common._resolve_durable(request.project_root, request.work_root)
    except (msgspec.ValidationError, ValueError, OSError) as error:
        return _proposal_failure(
            DecisionFailure(DecisionFailureCode.PROPOSAL_INVALID, f"Cannot decode proposal request: {error}", None)
        )
    decoded = request.proposal
    store = common.compose_store(durable)
    token.checkpoint()
    now = datetime.now(UTC)
    operation = proposals.convert_proposal(decoded)
    committed = service.create_proposal(
        store,
        operation,
        now,
        actor_task_id=TaskId(request.actor_task_id),
        actor_host_id=HostId(request.actor_host_id),
    )
    if isinstance(committed, DecisionFailure):
        return _proposal_failure(committed)
    effect = committed.effect
    view_result = common._refresh_affected_views(
        durable,
        store,
        affected_views_for_effect(effect),
        now,
    )
    warning = view_result.warning
    nested_cue = _nested_live_attempt_continuation(request.project_root, durable, store, request.actor_task_id, now)
    continuation = "Read item status or inspect the proposal before choosing a project disposition." + nested_cue
    if warning is None:
        result = contracts.ProposalCommitted(
            "pinboard-mcp-proposal-result/v2",
            "committed",
            decoded.proposal_id,
            committed.item.queue_position,
            "ready",
            effect.receipt.project_revision,
            int(effect.receipt.history_id),
            True,
            "committed",
            "do-not-retry",
            ("ledger",),
            continuation,
            None,
        )
    else:
        result = contracts.ProposalCommittedWithWarning(
            "pinboard-mcp-proposal-result/v2",
            "committed-with-warning",
            decoded.proposal_id,
            committed.item.queue_position,
            "ready",
            effect.receipt.project_revision,
            int(effect.receipt.history_id),
            True,
            "committed",
            "do-not-retry",
            ("ledger",),
            continuation,
            contracts.WarningResult(warning.message, warning.repair),
        )
    return execution.TypedOperationResult(
        result, "committed" if warning is None else "committed-warning", str(effect.receipt.project_revision)
    )


def _brief_published(
    raw: Mapping[str, JsonValue],
    token: execution.CancellationToken,
) -> execution.TypedOperationResult[contracts.BriefPublicationResult]:
    token.checkpoint()
    brief = raw.get("brief")
    if isinstance(brief, dict) and brief.get("schema") == "pinboard-work-brief/v4":
        return _brief_failure("WORK_BRIEF_INVALID", work_briefs.V4_RECOVERY)
    try:
        request = (
            msgspec.convert(raw, type=contracts.SmallBriefPublishRequest, strict=True)
            if isinstance(brief, dict) and brief.get("schema") == "pinboard-small-work-brief/v1"
            else msgspec.convert(raw, type=contracts.BriefPublishRequest, strict=True)
        )
        durable = common._resolve_durable(request.project_root, request.work_root)
    except msgspec.ValidationError as error:
        return _brief_decode_failure(str(raw.get("project_root", "")), str(raw.get("work_root", "")), brief, error)
    except (ValueError, OSError) as error:
        return _brief_failure("WORK_BRIEF_INVALID", f"Cannot decode brief publication request: {error}")
    return _publish_brief(durable, request.brief, token)


type SelectedBrief = work_brief_models.AcceptedBrief | execution.TypedOperationResult[contracts.BriefPublicationResult]


def _read_brief_file(raw: Mapping[str, JsonValue]) -> SelectedBrief:
    try:
        request = msgspec.convert(raw, type=contracts.BriefPublishFileRequest, strict=True)
    except msgspec.ValidationError as error:
        return _brief_failure("WORK_BRIEF_INVALID", str(error))
    content = file_io.read_verified_input(Path(request.brief_path), request.brief_sha256)
    if isinstance(content, file_io.SelectedInputFailure):
        return _brief_failure(content.code, content.message)
    if request.source_plan is not None:
        plan_bytes = file_io.read_verified_input(Path(request.source_plan.path), request.source_plan.sha256)
        if isinstance(plan_bytes, file_io.SelectedInputFailure):
            return _brief_failure(plan_bytes.code, plan_bytes.message)
        source_plan = brief_source_codec.decode_brief_source_plan(plan_bytes)
        if isinstance(source_plan, brief_source_models.BriefSourceFailure):
            return _brief_failure("BRIEF_SOURCE_PLAN_INVALID", source_plan.message)
        bound = work_briefs.bind_source_plan_to_brief_bytes(content, source_plan)
        if isinstance(bound, work_brief_models.WorkBriefFailure):
            return _brief_failure(
                "WORK_BRIEF_INVALID",
                f"Cannot bind source_plan '{request.source_plan.path}' to selected brief '{request.brief_path}' with verified SHA-256 {request.brief_sha256}: {bound.message}",
            )
        return bound
    try:
        return work_briefs.decode_accepted_brief(content)
    except msgspec.DecodeError as error:
        return _brief_failure(
            "WORK_BRIEF_INVALID",
            f"Cannot decode selected brief '{request.brief_path}' with verified SHA-256 {request.brief_sha256}: {error}. Correct that file to the current work-brief schema before retrying.",
        )


def _brief_published_file(
    raw: Mapping[str, JsonValue],
    token: execution.CancellationToken,
    read_brief: Callable[[], SelectedBrief],
) -> execution.TypedOperationResult[contracts.BriefPublicationResult]:
    token.checkpoint()
    brief = read_brief()
    if isinstance(brief, work_brief_models.CompatibilityWorkBriefV4):
        return _brief_failure("WORK_BRIEF_INVALID", work_briefs.V4_RECOVERY)
    if not isinstance(brief, (work_brief_models.WorkBrief, work_brief_models.SmallWorkBrief)):
        return brief
    try:
        durable = common._resolve_durable(str(raw["project_root"]), str(raw["work_root"]))
    except (ValueError, OSError) as error:
        return _brief_failure(
            "WORK_BRIEF_INVALID",
            f"Cannot resolve brief publication roots: {error}. Correct the selected project_root and work_root before retrying.",
        )
    return _publish_brief(durable, brief, token)


def _brief_publication_rejected(
    failure: DecisionFailure[ports.StaleWriteCode] | PublishedArtifactRejected,
) -> execution.TypedOperationResult[contracts.BriefPublicationResult]:
    match failure:
        case PublishedArtifactRejected(details=details):
            observed, mismatches = common._failure_evidence(details)
            return execution.TypedOperationResult(
                contracts.BriefPublishedRejection(
                    "pinboard-mcp-brief-publication-result/v1",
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
            return _brief_failure("ACTION_NOT_AVAILABLE", failure.message)
        case _ as unreachable:
            assert_never(unreachable)


def _brief_publication_failed(
    failure: ArtifactAcceptanceFailure | ArtifactWriteFailure,
) -> execution.TypedOperationResult[contracts.BriefPublicationResult]:
    acceptance_failed = isinstance(failure, ArtifactAcceptanceFailure)
    code = "ARTIFACT_ACCEPTANCE_FAILED" if acceptance_failed else "ARTIFACT_PUBLICATION_FAILED"
    message = (
        f"The brief's accepted reference could not be committed. {failure.cause}"
        if acceptance_failed
        else f"The brief's immutable publication could not be completed. {failure.cause}"
    )
    recovery = (
        "Preserve the published selector and repair artifact-reference acceptance before continuing."
        if acceptance_failed
        else "Inspect the published selector and repair immutable publication before continuing."
    )
    schema = "pinboard-mcp-brief-publication-result/v1"
    match failure.details:
        case UnconfirmedWriteDetails(changed_surfaces=surfaces):
            result = contracts.BriefPublicationAcceptanceUnconfirmed(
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
                "Inspect the accepted reference with pinboard_brief_lookup and confirm the ledger outcome before continuing.",
            )
        case PublishedFailureDetails(retry=retry):
            if retry == RetryDisposition.RETRY_SAME_INPUT:
                result = contracts.BriefPublicationBusyAfterPublication(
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
                result = contracts.BriefPublicationInfrastructureFailure(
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
            result = contracts.BriefPublicationInfrastructureUnchangedFailure(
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
    return execution.TypedOperationResult(result, "infrastructure-failure", failure.selector)


def _publish_brief(
    durable: DurableRoots, decoded: work_brief_models.AcceptedBrief, token: execution.CancellationToken
) -> execution.TypedOperationResult[contracts.BriefPublicationResult]:
    store = common.compose_store(durable)
    token.checkpoint()
    now = datetime.now(UTC)
    publication = work_briefs.publish_work_brief(store, ArtifactRepository(durable), decoded, now)
    if isinstance(publication, work_brief_models.WorkBriefFailure):
        return _brief_failure("WORK_BRIEF_INVALID", publication.message)
    if isinstance(publication, (DecisionFailure, PublishedArtifactRejected)):
        return _brief_publication_rejected(publication)
    if isinstance(publication, (ArtifactAcceptanceFailure, ArtifactWriteFailure)):
        return _brief_publication_failed(publication)
    warning = (
        common._refresh_affected_views(
            durable, store, AffectedViews((), (), (), publication.aggregate_scope), now
        ).warning
        if publication.ledger_changed
        else None
    )
    return _brief_publication_success(publication, warning)


def _brief_publication_success(
    publication: AcceptedArtifactPublication, warning: ViewWarning | None
) -> execution.TypedOperationResult[contracts.BriefPublicationResult]:
    schema = "pinboard-mcp-brief-publication-result/v1"
    accepted = publication.reference
    reference = contracts.ArtifactReferenceResult(
        int(accepted.artifact_ref_id),
        "brief",
        accepted.key,
        accepted.revision,
        accepted.selector,
        accepted.content_sha256,
        accepted.size_bytes,
        accepted.accepted_revision,
    )
    continuation = "Use the verified reference when preparing or rebinding the matching attempt."
    if warning is None:
        match publication.artifact_created, publication.ledger_changed:
            case True, True:
                result = contracts.BriefCommitted(
                    schema,
                    "committed",
                    reference,
                    True,
                    "committed",
                    "do-not-retry",
                    ("immutable-artifact", "accepted-artifact-reference", "ledger"),
                    continuation,
                    None,
                )
            case False, True:
                result = contracts.BriefReferenceCommitted(
                    schema,
                    "committed",
                    reference,
                    True,
                    "committed",
                    "do-not-retry",
                    ("accepted-artifact-reference", "ledger"),
                    continuation,
                    None,
                )
            case True, False:
                result = contracts.BriefArtifactCommitted(
                    schema,
                    "committed",
                    reference,
                    True,
                    "committed",
                    "do-not-retry",
                    ("immutable-artifact",),
                    continuation,
                    None,
                )
            case False, False:
                result = contracts.BriefUnchanged(
                    schema,
                    "unchanged",
                    reference,
                    False,
                    "unchanged",
                    "retry-same-input",
                    (),
                    continuation,
                    None,
                )
            case _ as unreachable:
                assert_never(unreachable)
        classification = "committed" if result.state_changed else "unchanged"
    else:
        rendered_warning = contracts.WarningResult(warning.message, warning.repair)
        match publication.artifact_created, publication.ledger_changed:
            case True, True:
                result = contracts.BriefCommittedWithWarning(
                    schema,
                    "committed-with-warning",
                    reference,
                    True,
                    "committed",
                    "do-not-retry",
                    ("immutable-artifact", "accepted-artifact-reference", "ledger"),
                    continuation,
                    rendered_warning,
                )
            case False, True:
                result = contracts.BriefReferenceCommittedWithWarning(
                    schema,
                    "committed-with-warning",
                    reference,
                    True,
                    "committed",
                    "do-not-retry",
                    ("accepted-artifact-reference", "ledger"),
                    continuation,
                    rendered_warning,
                )
            case True, False:
                result = contracts.BriefArtifactCommittedWithWarning(
                    schema,
                    "committed-with-warning",
                    reference,
                    True,
                    "committed",
                    "do-not-retry",
                    ("immutable-artifact",),
                    continuation,
                    rendered_warning,
                )
            case False, False:
                result = contracts.BriefUnchangedWithWarning(
                    schema,
                    "unchanged-with-warning",
                    reference,
                    False,
                    "unchanged",
                    "retry-same-input",
                    (),
                    continuation,
                    rendered_warning,
                )
            case _ as unreachable:
                assert_never(unreachable)
        classification = "committed-warning" if result.state_changed else "unchanged-warning"
    return execution.TypedOperationResult(result, classification, str(accepted.artifact_ref_id))


def _observations(details: FailureDetails | None) -> tuple[contracts.FailureObservation, ...]:
    return (
        ()
        if details is None
        else tuple(contracts.FailureObservation(fact.field, fact.value) for fact in details.observed)
    )


def _mismatches(details: FailureDetails | None) -> tuple[contracts.FailureMismatch, ...]:
    return (
        ()
        if details is None
        else tuple(
            contracts.FailureMismatch(mismatch.field, mismatch.expected, mismatch.observed)
            for mismatch in details.mismatches
        )
    )


_ATTEMPT_LEASE_CODES = frozenset(
    {
        DecisionFailureCode.ATTEMPT_AUTHORITY_REQUIRED,
        DecisionFailureCode.ATTEMPT_LEASE_REQUIRED,
        DecisionFailureCode.ATTEMPT_LEASE_EXPIRED,
    }
)


def _transition_rejected(
    action_id: contracts.ActionIdentity,
    failure: DecisionFailure[TransitionOperationCode],
    *,
    role: decision_models.MutationRole | None,
    continuation: str | None,
) -> execution.TypedOperationResult[contracts.TransitionResult]:
    retry = _rejection_retry(failure)
    return execution.TypedOperationResult(
        contracts.TransitionRejected(
            "pinboard-mcp-transition-result/v1",
            "rejected",
            action_id,
            failure.code,
            failure.message,
            False,
            "unchanged",
            retry,
            (),
            _observations(failure.details),
            _mismatches(failure.details),
            _transition_rejection_continuation(action_id.kind, failure.code, retry, role)
            if continuation is None
            else continuation,
        ),
        "rejected",
        None,
    )


def _transition_rejection_continuation(
    kind: decision_models.ActionKind,
    code: DecisionFailureCode,
    retry: RetryDisposition,
    role: decision_models.MutationRole | None,
) -> str:
    step = _transition_retry_step(kind, code, retry, role)
    if code != DecisionFailureCode.ACTION_NOT_AVAILABLE or retry == RetryDisposition.DO_NOT_RETRY:
        return step
    if retry == RetryDisposition.REFRESH_ACTION:
        return common.UNAVAILABLE_ACTION_RECOVERY
    return f"{step} {common.UNAVAILABLE_ACTION_RECOVERY}"


def _transition_retry_step(
    kind: decision_models.ActionKind,
    code: DecisionFailureCode,
    retry: RetryDisposition,
    role: decision_models.MutationRole | None,
) -> str:
    match retry:
        case RetryDisposition.CORRECT_INPUT:
            return (
                "Use the current pinboard-reviewed-completion/v3 input with the human's explicit whole-item "
                "completion decision in their own words as human_decision. Reuse their prior exact authorization "
                "only after its stated boundary is satisfied. If it is missing, ask the human and stop; never "
                "invent it. Then discover this exact current action through pinboard_actions."
                if kind == decision_models.ActionKind.COMPLETE
                else "Correct the reported input, then discover this exact current action through pinboard_actions."
            )
        case RetryDisposition.REFRESH_ACTION | RetryDisposition.RETRY_SAME_INPUT:
            return "Discover this exact current action through pinboard_actions before another transition."
        case RetryDisposition.REACQUIRE_AUTHORITY:
            if role == decision_models.Role.WORKER and code in _ATTEMPT_LEASE_CODES:
                return common.ATTEMPT_LEASE_RECOVERY
            if role == decision_models.Role.PREPARER:
                return (
                    "Read pinboard_preparation_authority operation status for this item_id, reacquire only if "
                    "permitted, then discover this action through pinboard_actions."
                )
            if role == decision_models.Role.PROJECT:
                return (
                    "Inspect the current attempt and authority state through pinboard_attempt_inspect and "
                    "pinboard_attempt_authority operation status, then discover this action through pinboard_actions."
                )
            return (
                "Check the relevant authority status, reacquire only if permitted, "
                "then discover this action through pinboard_actions."
            )
        case RetryDisposition.DO_NOT_RETRY:
            if (
                kind == decision_models.ActionKind.ACCEPT_CHECKPOINT
                and code == DecisionFailureCode.CANDIDATE_REVIEW_REQUIRED
            ):
                return (
                    "Inspect this attempt with pinboard_attempt_inspect. If a ready record lacks its published "
                    "prompt, stop and report the evidence mismatch to the owner. Only if the current review is "
                    "absent, commission the protected candidate through pinboard_review_job, record its independent "
                    "verdict with kind 'record-ready' when ready, then rediscover accept-checkpoint through pinboard_actions."
                )
            return (
                _COMMISSIONED_REVIEW_ROUTE
                if code == DecisionFailureCode.CANDIDATE_REVIEW_REQUIRED
                else _transition_current_state_route(kind, item_status_returned=False)
            )
        case _ as unreachable:
            assert_never(unreachable)


_COMMISSIONED_REVIEW_ROUTE = (
    "Do not replay this completion. Inspect this exact attempt through pinboard_attempt_inspect first. "
    "For a current protected candidate, reuse its commissioned ready record and recorded reviewer_task_id. "
    "If it lacks a ready record, run pinboard_review_job for the reported round and use kind:'record-ready' "
    "with the published prompt digest after the independent verdict. "
    "For an active or paused continuing attempt, rediscover complete to inspect the applicable prior review "
    "and use its exact evidence. If that history is unavailable, ask the owner how to proceed without recreating it."
)
_CLOSE_DECISION_ROUTE = (
    "Close only through pinboard_close with the human's explicit close decision in their own words as "
    "payload.human_decision. If you do not have that decision, ask the human and stop; never write it yourself. If "
    "the host denies pinboard_close, report that the human must confirm the close and seek no other route."
)


def _close_route_rejected(
    identity: contracts.ActionIdentity, message: str, observed: FailureFact
) -> execution.TypedOperationResult[contracts.TransitionResult]:
    """Refuse a close attempt unchanged and send the agent back to the human-confirmed close route."""

    return _transition_rejected(
        identity,
        DecisionFailure(
            DecisionFailureCode.TRANSITION_INPUT_INVALID,
            message,
            FailureDetails(
                observed=(observed,),
                mismatches=(),
                retry=RetryDisposition.CORRECT_INPUT,
                effect=EffectDisposition.UNCHANGED,
                changed_surfaces=(),
                alternatives=(),
            ),
        ),
        role=decision_models.Role.PROJECT,
        continuation=_CLOSE_DECISION_ROUTE,
    )


def _transition_current_state_route(kind: decision_models.ActionKind, *, item_status_returned: bool) -> str:
    match decision_models.action_semantics(kind).subject_kind:
        case decision_models.ActionSubjectKind.ATTEMPT:
            return "Inspect this attempt with pinboard_attempt_inspect and follow its next_operation; do not replay."
        case decision_models.ActionSubjectKind.ITEM:
            if item_status_returned:
                return "Use the returned item_status for current item facts, then discover its current action through pinboard_actions; do not replay."
            return "Read this item with pinboard_item_status operation item, then discover its current action; do not replay."
        case decision_models.ActionSubjectKind.PROPOSAL:
            if item_status_returned:
                return "Use the returned item_status for the same-identity proposal item, then discover its current action through pinboard_actions; do not replay."
            return "Read the exact proposal's same-identity item through pinboard_item_status operation item before another action; do not replay."
        case decision_models.ActionSubjectKind.LEDGER:
            return "Read pinboard_overview with the same roots, max_items:25 and continuation:null, then follow continuation for complete coverage before another action; do not replay."
        case _ as unreachable:
            assert_never(unreachable)


def _with_completion_reinspection(
    failure: DecisionFailure[TransitionOperationCode],
    identity: contracts.ActionIdentity,
    project_root: str,
    work_root: str,
) -> DecisionFailure[TransitionOperationCode]:
    """Attach the read-only focused route after any rejected completion receipt.

    A missing commissioned review keeps its own retry and names one evidence inspection.
    """
    if identity.kind != decision_models.ActionKind.COMPLETE:
        return failure
    details = failure.details
    roots: dict[str, JsonValue] = {"project_root": project_root, "work_root": work_root}
    request: dict[str, JsonValue] = {
        "request": {
            **roots,
            "role": "project",
            "action_id": {"kind": "complete", "subject": identity.subject},
        }
    }
    retry = RetryDisposition.REFRESH_ACTION
    if failure.code == DecisionFailureCode.CANDIDATE_REVIEW_REQUIRED and details is not None:
        retry = details.retry
        inspection: dict[str, JsonValue] = {**roots, "attempt_id": identity.subject, "reconciliation": None}
        continuation = (
            FailureFact("completion_inspection_tool", tool_names.ATTEMPT_INSPECT_TOOL),
            FailureFact("completion_inspection_input", msgspec.json.encode(inspection, order="sorted").decode()),
        )
    else:
        continuation = (
            FailureFact("completion_reinspection_tool", tool_names.ACTIONS_TOOL),
            FailureFact("completion_reinspection_input", msgspec.json.encode(request, order="sorted").decode()),
        )
    return DecisionFailure(
        failure.code,
        failure.message,
        FailureDetails(
            observed=(
                *(() if details is None else details.observed),
                *continuation,
            ),
            mismatches=() if details is None else details.mismatches,
            retry=retry,
            effect=EffectDisposition.UNCHANGED if details is None else details.effect,
            changed_surfaces=() if details is None else details.changed_surfaces,
            alternatives=() if details is None else details.alternatives,
        ),
    )


_REQUIRED_TRANSITION_RECEIPT_SHAPE = (
    '{"action_id":{"kind":"<action>","subject":"<id>"},"subject_revision":"<revision>"}'
)


def _transition_decode_details(inner: JsonValue, *, identity_decoded: bool) -> FailureDetails | None:
    if not isinstance(inner, dict):
        return None
    receipt = inner.get("receipt")
    if isinstance(receipt, dict) and identity_decoded:
        return None
    if not isinstance(receipt, dict):
        if "action" in inner:
            misplaced_key = "request.action"
        elif "action_id" in inner or "subject_revision" in inner:
            misplaced_key = ", ".join(f"request.{key}" for key in ("action_id", "subject_revision") if key in inner)
        else:
            misplaced_key = "request.receipt"
    else:
        misplaced_key = "request.receipt.action_id"
    return FailureDetails(
        observed=(
            FailureFact("decoded_action_id", None),
            FailureFact("misplaced_key", misplaced_key),
            FailureFact("required_receipt_field", "request.receipt"),
            FailureFact("required_receipt_keys", "action_id, subject_revision"),
            FailureFact("required_receipt_shape", _REQUIRED_TRANSITION_RECEIPT_SHAPE),
        ),
        mismatches=(FailureMismatch("request.receipt", _REQUIRED_TRANSITION_RECEIPT_SHAPE, misplaced_key),),
        retry=RetryDisposition.CORRECT_INPUT,
        effect=EffectDisposition.UNCHANGED,
        changed_surfaces=(),
        alternatives=(),
    )


def _transition(
    raw: Mapping[str, JsonValue],
    token: execution.CancellationToken,
) -> execution.TypedOperationResult[contracts.TransitionResult]:
    token.checkpoint()
    try:
        request = contracts.decode_transition_request(raw)
        source_checkout, shared_repository = resolve_checkout_roots(Path(request.project_root))
        durable = common._require_initialized_durable(shared_repository, Path(request.work_root))
    except (msgspec.ValidationError, ValueError, OSError) as error:
        inner = raw.get("request")
        receipt = inner.get("receipt") if isinstance(inner, dict) else None
        raw_identity = receipt.get("action_id") if isinstance(receipt, dict) else None
        try:
            identity = msgspec.convert(raw_identity, type=contracts.ActionIdentity, strict=True)
            identity_decoded = True
        except msgspec.ValidationError:
            # An undecodable identity names no action, so it must never select the close route.
            identity = contracts.ActionIdentity(decision_models.ActionKind.INSPECT, "invalid")
            identity_decoded = False
        if identity.kind == decision_models.ActionKind.CLOSE:
            return _close_route_rejected(
                identity,
                "pinboard_transition does not apply close; close is applied only through pinboard_close, which "
                "records the human's decision. Claude Code v2.1.199 or later asks the human to confirm that call; "
                "Codex and earlier Claude Code versions may not ask. Antigravity asks through Pinboard's PreToolUse "
                "force_ask decision, so close is unavailable in headless agy runs; when that hook does not run, "
                "Antigravity's own approval settings decide.",
                FailureFact("close_tool", tool_names.CLOSE_TOOL),
            )
        return _transition_rejected(
            identity,
            DecisionFailure(
                DecisionFailureCode.TRANSITION_INPUT_INVALID,
                f"Cannot decode transition request: {error}",
                _transition_decode_details(inner, identity_decoded=identity_decoded),
            ),
            role=None,
            continuation=None,
        )
    match request:
        case contracts.ProjectTransitionRequest(actor_task_id=task_id, actor_host_id=host_id):
            selected_role = decision_models.Role.PROJECT
            selected_lease = None
            selected_generation = 0
            selected_task = TaskId(task_id)
            selected_host = HostId(host_id)
        case contracts.WorkerTransitionRequest(lease_id=selected_lease_value, generation=selected_generation):
            selected_role = decision_models.Role.WORKER
            selected_lease = LeaseId(selected_lease_value)
            selected_task = None
            selected_host = None
        case contracts.PreparerTransitionRequest(lease_id=selected_lease_value, generation=selected_generation):
            selected_role = decision_models.Role.PREPARER
            selected_lease = LeaseId(selected_lease_value)
            selected_task = None
            selected_host = None
        case _ as unreachable:
            assert_never(unreachable)
    identity = contracts.ActionIdentity(
        decision_models.ActionKind(request.receipt.action_id.kind), request.receipt.action_id.subject
    )
    return _apply_transition(
        source_checkout,
        durable,
        request.project_root,
        request.work_root,
        identity,
        lifecycle_operations.TransitionReceipt(
            selected_role,
            ActionId(f"{identity.kind.value}:{identity.subject}"),
            request.receipt.subject_revision,
            selected_lease,
            selected_generation,
            selected_task,
            selected_host,
        ),
        request.payload,
        token,
    )


def _close(
    raw: Mapping[str, JsonValue],
    token: execution.CancellationToken,
) -> execution.TypedOperationResult[contracts.TransitionResult]:
    """Apply one human-confirmed close; a request without the human's own decision never reaches the ledger."""

    token.checkpoint()
    try:
        request = msgspec.convert(raw, type=contracts.CloseRequest, strict=True)
        source_checkout, shared_repository = resolve_checkout_roots(Path(request.project_root))
        durable = common._require_initialized_durable(shared_repository, Path(request.work_root))
    except (msgspec.ValidationError, ValueError, OSError) as error:
        receipt = raw.get("receipt")
        raw_identity = receipt.get("action_id") if isinstance(receipt, dict) else None
        subject = raw_identity.get("subject") if isinstance(raw_identity, dict) else None
        identity = contracts.ActionIdentity(decision_models.ActionKind.CLOSE, _fallback_subject(subject))
        payload = raw.get("payload")
        decision = payload.get("human_decision") if isinstance(payload, dict) else None
        return _close_route_rejected(
            identity,
            f"Cannot decode close request: {error}",
            FailureFact("human_decision_valid", isinstance(decision, str) and bool(decision) and "\n" not in decision),
        )
    identity = contracts.ActionIdentity(decision_models.ActionKind.CLOSE, request.receipt.action_id.subject)
    return _apply_transition(
        source_checkout,
        durable,
        request.project_root,
        request.work_root,
        identity,
        lifecycle_operations.TransitionReceipt(
            decision_models.Role.PROJECT,
            ActionId(f"{identity.kind.value}:{identity.subject}"),
            request.receipt.subject_revision,
            None,
            0,
            TaskId(request.actor_task_id),
            HostId(request.actor_host_id),
        ),
        request.payload,
        token,
    )


def _apply_transition(
    source_checkout: Path,
    durable: DurableRoots,
    project_root: str,
    work_root: str,
    identity: contracts.ActionIdentity,
    receipt: lifecycle_operations.TransitionReceipt,
    payload: action_models.InputPayload,
    token: execution.CancellationToken,
) -> execution.TypedOperationResult[contracts.TransitionResult]:
    store = common.compose_store(durable)
    artifacts = ArtifactRepository(durable)
    operation_time = datetime.now(UTC)
    selected = lifecycle_operations.select_transition(
        source_checkout, store, artifacts, receipt, payload, operation_time
    )
    if isinstance(selected, DecisionFailure):
        return _transition_rejected(
            identity,
            _with_completion_reinspection(selected, identity, project_root, work_root),
            role=receipt.role,
            continuation=None,
        )
    token.checkpoint()
    if isinstance(selected, lifecycle_operations.SelectedArtifactTransition):
        committed = lifecycle_artifacts.execute_artifact_transition(
            source_checkout,
            durable.work_root,
            store,
            artifacts,
            selected,
            operation_time,
            lambda: datetime.now(UTC),
        )
    else:
        committed = lifecycle_operations.commit_direct_transition(
            store, artifacts, selected, operation_time, lambda: datetime.now(UTC)
        )
    if isinstance(committed, lifecycle_artifacts.PublishedTransitionFailure):
        return _artifact_transition_failure(identity, committed)
    if isinstance(committed, lifecycle_artifacts.LandingRejection):
        return _transition_rejected(identity, committed.failure, role=receipt.role, continuation=committed.continuation)
    if isinstance(committed, DecisionFailure):
        if committed.details is not None and committed.details.effect == EffectDisposition.COMMITTED:
            return _transition_failed_after_publication(
                identity,
                committed.code.value,
                committed.message,
                committed.details,
            )
        return _transition_rejected(
            identity,
            _with_completion_reinspection(committed, identity, project_root, work_root),
            role=receipt.role,
            continuation=None,
        )
    changed_surfaces: contracts.PublicationSurfaces | contracts.ReferenceSurfaces | contracts.LedgerSurface
    cleanup: contracts.LocalCleanupPlanView | msgspec.UnsetType = msgspec.UNSET
    cleanup_continuation = ""
    if isinstance(committed, lifecycle_artifacts.ArtifactTransitionSuccess):
        committed_effect = committed.effect
        if committed.local_cleanup is not None:
            cleanup = contracts.LocalCleanupPlanView(
                committed.local_cleanup.branch,
                "retain" if committed.local_cleanup.retain_local_resources else "remove",
            )
            cleanup_continuation = _local_cleanup_steps(cleanup)
        changed_surfaces = (
            ("immutable-artifact", "accepted-artifact-reference", "ledger")
            if committed.published_selectors
            else ("accepted-artifact-reference", "ledger")
        )
    else:
        committed_effect = committed
        changed_surfaces = ("ledger",)
    refreshed = common._refresh_affected_views(
        durable,
        store,
        affected_views_for_effect(committed_effect),
        datetime.now(UTC),
    )
    warning = refreshed.warning
    item_id = committed_effect.receipt.transition.work_item_id
    if isinstance(selected.command, (decision_models.MergeProposalCommand, decision_models.RejectProposalCommand)):
        item_id = WorkItemId(selected.command.action.capability.subject)
    assert item_id is not None
    item_status = _committed_item_status(durable, store, item_id, datetime.now(UTC))
    replacement_notice = _brief_replacement_notice(selected.command)
    action_notice = _transition_action_continuation(identity.kind)
    continuation = (
        replacement_notice + action_notice + _transition_current_state_route(identity.kind, item_status_returned=True)
    )
    schema = "pinboard-mcp-transition-result/v1"
    revision = committed_effect.receipt.project_revision
    history_id = int(committed_effect.receipt.history_id)
    if isinstance(item_status, contracts.TransitionItemStatusUnavailable):
        warning_result = contracts.WarningResult(
            item_status.message if warning is None else f"{warning.message} {item_status.message}",
            item_status.recovery if warning is None else f"{warning.repair} {item_status.recovery}",
        )
        result = contracts.TransitionCommittedStatusUnavailable(
            schema=schema,
            status="committed-with-warning",
            action_id=identity,
            committed_revision=revision,
            history_id=history_id,
            state_changed=True,
            effect="committed",
            retry="do-not-retry",
            changed_surfaces=changed_surfaces,
            continuation=cleanup_continuation + replacement_notice + action_notice + item_status.recovery,
            warning=warning_result,
            item_status=item_status,
            local_cleanup=cleanup,
        )
        return execution.TypedOperationResult(result, "committed-warning", str(revision))
    return _transition_committed(
        (identity, revision, history_id, True, "committed", "do-not-retry", changed_surfaces),
        cleanup_continuation + continuation,
        warning,
        (item_status, cleanup),
    )


def _local_cleanup_steps(cleanup: contracts.LocalCleanupPlanView) -> str:
    """Name the post-merge Git steps for the returned branch; the coordinator runs them after the commit."""
    match cleanup.disposition:
        case "retain":
            return f"Keep both the worktree and the local branch {cleanup.branch}, as the human asked. "
        case "remove":
            branch = quote(cleanup.branch)
            local_ref = f"refs/heads/{cleanup.branch}"
            origin_ref = f"refs/remotes/origin/{cleanup.branch}"
            return (
                "Apply this local cleanup in this turn from the primary checkout, through native exact-command "
                "approval. (1) Run `git worktree list --porcelain` and find the record whose branch is exactly "
                f"{local_ref}. Decode a quoted path. No record means the worktree is already absent. (2) Run "
                "`git worktree remove -- <path>` with that path quoted for the shell and without force. Git alone "
                "decides whether it can go, including for ignored files. (3) Run `git for-each-ref "
                f"--format='%(refname) %(objectname)' -- {quote(local_ref)} {quote(origin_ref)}` and compare only "
                "those exact refs. No local ref means the branch is already absent. (4) Only when both tips are "
                f"equal, run `git branch -D -- {branch}`. If the origin ref is absent or differs, keep the local "
                "branch and report its tip and the reason. (5) Report the worktree and the branch separately as "
                "deleted, already absent or kept, with any exact Git diagnostic or permission denial. A Git refusal "
                "leaves the item done. Keep this chat open in the surviving checkout. "
            )
        case _ as unreachable:
            assert_never(unreachable)


def _transition_committed(
    commit: tuple[
        contracts.ActionIdentity,
        int,
        int,
        Literal[True],
        Literal["committed"],
        Literal["do-not-retry"],
        contracts.PublicationSurfaces | contracts.ReferenceSurfaces | contracts.LedgerSurface,
    ],
    continuation: str,
    warning: ViewWarning | None,
    status: tuple[query_models.ItemStatus, contracts.LocalCleanupPlanView | msgspec.UnsetType],
) -> execution.TypedOperationResult[contracts.TransitionResult]:
    """Select the committed record whose status names whether its generated views need repair."""
    schema = "pinboard-mcp-transition-result/v1"
    revision = str(commit[1])
    if warning is None:
        committed = contracts.TransitionCommitted(schema, "committed", *commit, continuation, None, *status)
        return execution.TypedOperationResult(committed, "committed", revision)
    warned = contracts.TransitionCommittedWithWarning(
        schema,
        "committed-with-warning",
        *commit,
        continuation,
        contracts.WarningResult(warning.message, warning.repair),
        *status,
    )
    return execution.TypedOperationResult(warned, "committed-warning", revision)


def _nested_live_attempt_continuation(
    project_root: str,
    durable: DurableRoots,
    store: ports.WorkStore,
    actor_task_id: str,
    now: datetime,
) -> str:
    """Best-effort read-only check for a live active/review attempt owned by this checkout or actor_task_id."""
    try:
        attempts = store.read_board_records(now).records.attempts
    except Exception:
        return ""
    live_attempts = tuple(
        attempt
        for attempt in attempts
        if attempt.state in {work_models.AttemptState.ACTIVE, work_models.AttemptState.REVIEW}
    )
    if not live_attempts:
        return ""
    checkout_branch: str | None = None
    try:
        source_checkout = resolve_source_checkout_root(Path(project_root))
        checkout_branch, _head = git_root.observe_checkout_identity(source_checkout)
    except Exception:
        checkout_branch = None
    if checkout_branch is not None:
        for attempt in live_attempts:
            if attempt.branch == checkout_branch:
                return _nested_attempt_cue(attempt)
    for attempt in live_attempts:
        try:
            brief = work_briefs.decode_accepted_brief(read_reference(durable.work_root, attempt.brief_reference))
        except ArtifactError, msgspec.DecodeError:
            brief = None
        if brief is not None and brief.owner_task_id == actor_task_id:
            return _nested_attempt_cue(attempt)
        try:
            authority = authority_operations.attempt_authority_status(store, attempt.attempt_id, now)
        except Exception:
            authority = None
        if (
            authority is not None
            and authority.status == authority_models.AttemptLeaseStatus.ACTIVE
            and authority.task_id == actor_task_id
        ):
            return _nested_attempt_cue(attempt)
    return ""


def _nested_attempt_cue(attempt: query_models.BoardAttemptRecords) -> str:
    return (
        f" Return to live attempt '{attempt.attempt_id}' (item '{attempt.item_id}', state '{attempt.state.value}') "
        "in this turn rather than ending on this proposal confirmation."
    )


def _transition_action_continuation(kind: decision_models.ActionKind) -> str:
    match kind:
        case decision_models.ActionKind.SUBMIT_REVIEW:
            return (
                "The submitted candidate is unreviewed; keep any PR draft and do not mark it ready or invite merge "
                "until an independent ready review covers this exact head on the current target base. "
            )
        case decision_models.ActionKind.RETURN_FOR_CORRECTION:
            return (
                "Returned for correction: prior ready review no longer covers this branch; keep any open PR draft and "
                "do not mark it ready or invite merge until a fresh independent ready review covers the corrected head "
                "on the current target base. "
            )
        case decision_models.ActionKind.REBIND_ATTEMPT:
            return (
                "Attempt rebound: prior ready review no longer covers this branch; keep any open PR draft and do not "
                "mark it ready or invite merge until a fresh independent ready review covers the current head on the "
                "current target base. "
            )
        case decision_models.ActionKind.REFRESH_BASE:
            return (
                "Base refreshed in review state: prior ready review no longer covers the new head on the updated "
                "target base; keep any open PR draft and do not mark it ready or invite merge until you commission "
                "an independent focused delta review via pinboard_review_job with kind 'merge-delta' and record its "
                "ready verdict. "
            )
        case decision_models.ActionKind.ACCEPT_CHECKPOINT:
            return (
                "Checkpoint accepted. The item and attempt are active. Item authority covers using fresh actions "
                "to bind the next declared checkpoint brief, obtain its required review, and dispatch in this turn. "
                "If an explicit hold, unresolved product or contract decision, or missing resource permission "
                "blocks that step, finish read-only inspection and surface the specific blocker. "
            )
        case decision_models.ActionKind.ACCEPT_REVIEW_AND_CONTINUE:
            return (
                "Review accepted and attempt remains active. Continue straight into the next authorized round in "
                "this turn without stopping on a status report; ask the human only when a decision is pending. "
            )
        case (
            decision_models.ActionKind.ACTIVATE
            | decision_models.ActionKind.BLOCK
            | decision_models.ActionKind.BLOCK_ITEM
            | decision_models.ActionKind.CANCEL
            | decision_models.ActionKind.CLOSE
            | decision_models.ActionKind.CLOSE_PR_REVIEW
            | decision_models.ActionKind.COMPLETE
            | decision_models.ActionKind.CONSOLIDATE
            | decision_models.ActionKind.CONTINUE
            | decision_models.ActionKind.CREATE_PROPOSAL
            | decision_models.ActionKind.DISPATCH
            | decision_models.ActionKind.INSPECT
            | decision_models.ActionKind.INSPECT_INITIATIVE
            | decision_models.ActionKind.MERGE_PROPOSAL
            | decision_models.ActionKind.OBSERVE_PR_HEAD
            | decision_models.ActionKind.ORDER
            | decision_models.ActionKind.PAUSE
            | decision_models.ActionKind.PREPARE
            | decision_models.ActionKind.PREVIEW_PARALLEL
            | decision_models.ActionKind.RECORD_AMENDMENT
            | decision_models.ActionKind.RECORD_PR_ROUND
            | decision_models.ActionKind.RECORD_REPLACEMENT
            | decision_models.ActionKind.REJECT_PROPOSAL
            | decision_models.ActionKind.REPORT_BLOCKER
            | decision_models.ActionKind.RESUME
            | decision_models.ActionKind.RETAIN_TEMPORARILY
            | decision_models.ActionKind.REVIEW_CANDIDATE
            | decision_models.ActionKind.REVIEW_PR_BRIEF
            | decision_models.ActionKind.REVISE_ITEM
            | decision_models.ActionKind.START_PR_REVIEW
        ):
            return ""
        case _ as unreachable:
            assert_never(unreachable)


def _brief_replacement_notice(command: decision_models.TransitionCommand) -> str:
    match command:
        case decision_models.RebindAttemptCommand(value=value) | decision_models.ResumeCommand(value=value) if (
            value.brief_artifact_ref_id is not None
        ):
            if value.supersessions:
                histories = ", ".join(str(supersession.history_id) for supersession in value.supersessions)
                return f"Superseded amendment history IDs {histories}. All other current approvals still apply. "
            return "Current amendment approvals still apply under the accepted brief. "
        case _:
            return ""


def _artifact_transition_failure(
    identity: contracts.ActionIdentity, failure: lifecycle_artifacts.PublishedTransitionFailure
) -> execution.TypedOperationResult[contracts.TransitionResult]:
    if failure.storage_error is not None and failure.storage_error.write_unconfirmed:
        return execution.TypedOperationResult(
            contracts.TransitionWriteUnconfirmed(
                "pinboard-mcp-transition-result/v1",
                "write-outcome-unconfirmed",
                identity,
                failure.code,
                failure.message,
                None,
                "unconfirmed",
                "do-not-retry",
                ("immutable-artifact",) if failure.details.changed_surfaces else (),
                _observations(failure.details),
                (),
                _transition_current_state_route(identity.kind, item_status_returned=False),
            ),
            "write-outcome-unconfirmed",
            None,
        )
    return _transition_failed_after_publication(identity, failure.code, failure.message, failure.details)


def _transition_failed_after_publication(
    identity: contracts.ActionIdentity,
    code: str,
    message: str,
    details: FailureDetails,
) -> execution.TypedOperationResult[contracts.TransitionResult]:
    retrying = details.retry == RetryDisposition.RETRY_SAME_INPUT
    retry_instruction = (
        f"{RETRY_PUBLICATION} Pinboard rechecks the supplied action and any candidate evidence. "
        "A new invocation can publish a new timestamped snapshot."
    )
    if details.effect == EffectDisposition.UNCHANGED:
        return execution.TypedOperationResult(
            contracts.TransitionStorageBusy(
                "pinboard-mcp-transition-result/v1",
                "infrastructure-failure",
                identity,
                "STORAGE_BUSY",
                message,
                False,
                "unchanged",
                "retry-same-input",
                (),
                _observations(details),
                (),
                retry_instruction,
            ),
            "infrastructure-failure",
            None,
        )
    if retrying:
        return execution.TypedOperationResult(
            contracts.TransitionBusyAfterPublication(
                "pinboard-mcp-transition-result/v1",
                "failed-after-publication",
                identity,
                "STORAGE_BUSY",
                message,
                True,
                "committed",
                "retry-same-input",
                ("immutable-artifact",),
                _observations(details),
                (),
                retry_instruction,
            ),
            "failed-after-publication",
            None,
        )
    return execution.TypedOperationResult(
        contracts.TransitionFailedAfterPublication(
            "pinboard-mcp-transition-result/v1",
            "failed-after-publication",
            identity,
            code,
            message,
            True,
            "committed",
            "do-not-retry",
            ("immutable-artifact",),
            _observations(details),
            _mismatches(details),
            _transition_current_state_route(identity.kind, item_status_returned=False),
        ),
        "failed-after-publication",
        None,
    )


def _committed_item_status(
    durable: DurableRoots, store: ports.WorkStore, item_id: WorkItemId, now: datetime
) -> query_models.ItemStatus | contracts.TransitionItemStatusUnavailable:
    """Read only the committed subject; a failed read cannot undo or invite replay of its commit."""
    try:
        status = queries.project_item_status(
            store,
            review_operations.AttemptStatusArtifactReader(durable, store),
            item_id,
            now,
            views.board_pages(durable.work_root),
        )
    except (ports.WorkStoreError, ArtifactError, FileIOError, OSError) as error:
        code, message = "ITEM_STATUS_UNAVAILABLE", str(error)
    else:
        if isinstance(status, DecisionFailure):
            code, message = status.code.value, status.message
        elif isinstance(status, query_models.DamagedTransitionReceipt):
            code, message = "TRANSITION_RECEIPT_DAMAGED", queries.damaged_receipt_message(status)
        else:
            return status
    return contracts.TransitionItemStatusUnavailable(
        str(item_id),
        str(durable.database_path),
        code,
        f"The transition committed, but current status for item '{item_id}' is unavailable: {message}",
        f"Do not replay the committed transition. Diagnose the named read failure, then read pinboard_item_status with operation:'item', item_id:'{item_id}', project_root and work_root from this call before another consequential action.",
    )


def _rejection_retry(failure: DecisionFailure[TransitionRejectionCode]) -> RetryDisposition:
    if failure.details is not None:
        return failure.details.retry
    match failure.code:
        case (
            DecisionFailureCode.ATTEMPT_AUTHORITY_REQUIRED
            | DecisionFailureCode.ATTEMPT_LEASE_EXPIRED
            | DecisionFailureCode.ATTEMPT_LEASE_REQUIRED
            | DecisionFailureCode.LEASE_FENCED
        ):
            return RetryDisposition.REACQUIRE_AUTHORITY
        case DecisionFailureCode.ACTION_NOT_AVAILABLE | DecisionFailureCode.ITEM_DEFINITION_STALE:
            return RetryDisposition.REFRESH_ACTION
        case (
            DecisionFailureCode.ACTION_NOT_MUTATING
            | DecisionFailureCode.ATTEMPT_NOT_FOUND
            | DecisionFailureCode.CANDIDATE_REVIEW_REQUIRED
            | DecisionFailureCode.DEPENDENCY_NOT_SATISFIED
            | DecisionFailureCode.HISTORY_RECORD_EXISTS
            | DecisionFailureCode.ITEM_DEFINITION_INVALID
            | DecisionFailureCode.ROUTE_CLASSIFICATION_REQUIRED
            | DecisionFailureCode.ITEM_DEFINITION_LIFECYCLE_INVALID
            | DecisionFailureCode.ITEM_DEPENDENCY_CYCLE
            | DecisionFailureCode.ITEM_NOT_FOUND
            | DecisionFailureCode.LIVE_DEPENDENTS
            | DecisionFailureCode.PROPOSAL_NOT_FOUND
            | DecisionFailureCode.REPLACEMENT_INVALID
            | DecisionFailureCode.REPLACEMENT_STALE
            | DecisionFailureCode.TRANSITION_INPUT_INVALID
        ):
            return RetryDisposition.CORRECT_INPUT
        case _ as unreachable:
            assert_never(unreachable)


def _fallback_subject(subject: JsonValue) -> str:
    if not isinstance(subject, str) or not subject:
        return "invalid"
    msgspec.convert(subject, type=contracts.PathComponent, strict=True)
    return subject


def _authority_rejection_message(
    failure: DecisionFailure[
        Literal[
            DecisionFailureCode.ACTION_NOT_AVAILABLE,
            DecisionFailureCode.ATTEMPT_AUTHORITY_REQUIRED,
            DecisionFailureCode.ATTEMPT_LEASE_REQUIRED,
            DecisionFailureCode.ATTEMPT_LEASE_EXPIRED,
            DecisionFailureCode.ITEM_DEFINITION_INVALID,
            DecisionFailureCode.ITEM_DEFINITION_STALE,
            DecisionFailureCode.ROUTE_CLASSIFICATION_REQUIRED,
            DecisionFailureCode.LEASE_FENCED,
            DecisionFailureCode.TRANSITION_INPUT_INVALID,
        ]
    ],
    *,
    include_worker_lease_recovery: bool,
) -> str:
    return (
        failure.message
        + " Follow next_step_tool with next_step_input in observed to inspect the current subject. This rejection grants no authority; do not borrow a conflicting owner's lease or revoke it without authorization."
        + (
            " " + common.ATTEMPT_LEASE_RECOVERY
            if include_worker_lease_recovery and failure.code in _ATTEMPT_LEASE_CODES
            else ""
        )
    )


def _authority_rejection_observations(
    details: FailureDetails | None,
    inspection_tool: str,
    inspection_input: dict[str, JsonValue],
) -> tuple[contracts.FailureObservation, ...]:
    return (
        *_observations(details),
        contracts.FailureObservation("next_step_tool", inspection_tool),
        contracts.FailureObservation("next_step_input", msgspec.json.encode(inspection_input, order="sorted").decode()),
    )


@overload
def _committed_authority(
    durable: DurableRoots,
    store: ports.WorkStore,
    committed: PreparationAuthorityMutationResult,
    now: datetime,
) -> execution.TypedOperationResult[contracts.PreparationAuthorityResult]: ...


@overload
def _committed_authority(
    durable: DurableRoots,
    store: ports.WorkStore,
    committed: AttemptAuthorityMutationResult,
    now: datetime,
) -> execution.TypedOperationResult[contracts.AttemptAuthorityResult]: ...


def _committed_authority(
    durable: DurableRoots,
    store: ports.WorkStore,
    committed: PreparationAuthorityMutationResult | AttemptAuthorityMutationResult,
    now: datetime,
) -> (
    execution.TypedOperationResult[contracts.PreparationAuthorityResult]
    | execution.TypedOperationResult[contracts.AttemptAuthorityResult]
):
    effect = committed.effect
    warning = common._refresh_affected_views(
        durable,
        store,
        affected_views_for_effect(effect),
        now,
    ).warning
    revision = effect.receipt.project_revision
    receipt: tuple[int, int, Literal[True], Literal["committed"], Literal["do-not-retry"], contracts.LedgerSurface] = (
        revision,
        int(effect.receipt.history_id),
        True,
        "committed",
        "do-not-retry",
        ("ledger",),
    )
    warned = None if warning is None else contracts.WarningResult(warning.message, warning.repair)
    match committed:
        case PreparationAuthorityMutationResult(authority=authority):
            preparation = (
                "pinboard-mcp-preparation-authority-result/v1",
                authority.work_item_id,
                authority.definition_revision,
                authority.definition_digest,
                authority.task_id,
                authority.host_id,
                authority.lease_id,
                authority.generation,
                authority.expires_at.isoformat(),
                authority.status,
                authority.acquired_at.isoformat(),
            )
            if warned is None:
                return execution.TypedOperationResult[contracts.PreparationAuthorityResult](
                    contracts.PreparationAuthorityCommitted(*preparation, "committed", *receipt, None),
                    "committed",
                    str(revision),
                )
            return execution.TypedOperationResult[contracts.PreparationAuthorityResult](
                contracts.PreparationAuthorityCommittedWithWarning(
                    *preparation, "committed-with-warning", *receipt, warned
                ),
                "committed-warning",
                str(revision),
            )
        case AttemptAuthorityMutationResult(authority=authority, work_item_id=item_id):
            attempt = (
                "pinboard-mcp-attempt-authority-result/v1",
                authority.attempt_id,
                item_id,
                authority.task_id,
                authority.host_id,
                authority.lease_id,
                authority.generation,
                authority.expires_at.isoformat(),
                authority.status,
                authority.acquired_at.isoformat(),
            )
            if warned is None:
                return execution.TypedOperationResult[contracts.AttemptAuthorityResult](
                    contracts.AttemptAuthorityCommitted(*attempt, "committed", *receipt, None),
                    "committed",
                    str(revision),
                )
            return execution.TypedOperationResult[contracts.AttemptAuthorityResult](
                contracts.AttemptAuthorityCommittedWithWarning(*attempt, "committed-with-warning", *receipt, warned),
                "committed-warning",
                str(revision),
            )
        case _ as unreachable:
            assert_never(unreachable)


def _preparation_authority(
    raw: Mapping[str, JsonValue],
    token: execution.CancellationToken,
) -> execution.TypedOperationResult[contracts.PreparationAuthorityResult]:
    token.checkpoint()
    schema = "pinboard-mcp-preparation-authority-result/v1"
    try:
        request = msgspec.convert(raw, type=contracts.PreparationAuthorityEnvelope, strict=True).request
        durable = common._resolve_durable(request.project_root, request.work_root)
    except (msgspec.ValidationError, ValueError, OSError) as error:
        inner = raw.get("request")
        subject = inner.get("item_id") if isinstance(inner, dict) else None
        return execution.TypedOperationResult(
            contracts.PreparationAuthorityRejected(
                schema,
                "rejected",
                _fallback_subject(subject),
                DecisionFailureCode.TRANSITION_INPUT_INVALID,
                f"Cannot perform preparation authority operation: {error}",
                None,
                False,
                "unchanged",
                RetryDisposition.CORRECT_INPUT,
                (),
                (),
                (),
            ),
            "rejected",
            None,
        )
    store = common.compose_store(durable)
    now = datetime.now(UTC)
    if isinstance(request, contracts.PreparationAuthorityStatusRequest):
        selected = authority_operations.preparation_authority_status(store, WorkItemId(request.item_id), now)
        token.checkpoint()
        if selected is None:
            return execution.TypedOperationResult(
                contracts.PreparationAuthorityStatusAbsent(
                    schema, request.item_id, "absent", False, "unchanged", "safe-to-repeat", ()
                ),
                "ok",
                None,
            )
        return execution.TypedOperationResult(
            contracts.PreparationAuthorityStatusPresent(
                schema,
                request.item_id,
                "present",
                selected.task_id,
                selected.host_id,
                selected.lease_id,
                selected.generation,
                selected.expires_at.isoformat(),
                selected.status,
                selected.acquired_at.isoformat(),
                False,
                "unchanged",
                "safe-to-repeat",
                (),
                selected.definition_revision,
                selected.definition_digest,
            ),
            "ok",
            None,
        )
    token.checkpoint()
    work_item_id = WorkItemId(request.item_id)
    match request:
        case contracts.PreparationAuthorityStartRequest():
            result = authority_operations.start_preparation_authority(
                store,
                work_item_id=work_item_id,
                task_id=TaskId(request.task_id),
                host_id=HostId(request.host_id),
                lease_id=LeaseId(uuid4().hex),
                acquired_at=now,
                expires_at=now + timedelta(seconds=request.ttl_seconds),
            )
        case contracts.PreparationAuthorityRenewRequest():
            result = authority_operations.renew_preparation_authority(
                store,
                work_item_id=work_item_id,
                lease_id=LeaseId(request.lease_id),
                generation=request.generation,
                renewed_at=now,
                expires_at=now + timedelta(seconds=request.ttl_seconds),
            )
        case contracts.PreparationAuthorityReleaseRequest():
            result = authority_operations.release_preparation_authority(
                store,
                work_item_id=work_item_id,
                lease_id=LeaseId(request.lease_id),
                generation=request.generation,
                released_at=now,
            )
        case contracts.PreparationAuthorityRevokeRequest():
            result = authority_operations.revoke_preparation_authority(
                store,
                work_item_id=work_item_id,
                lease_id=LeaseId(request.lease_id),
                generation=request.generation,
                revoked_at=now,
                actor_task_id=TaskId(request.actor_task_id),
                actor_host_id=HostId(request.actor_host_id),
            )
        case _ as unreachable:
            assert_never(unreachable)
    if isinstance(result, DecisionFailure):
        retained = authority_operations.preparation_authority_status(store, work_item_id, now)
        conflict = (
            None
            if retained is None
            else contracts.PreparationAuthorityConflict(
                retained.task_id,
                retained.host_id,
                retained.lease_id,
                retained.generation,
                retained.expires_at.isoformat(),
                retained.status,
            )
        )
        return execution.TypedOperationResult(
            contracts.PreparationAuthorityRejected(
                schema,
                "rejected",
                request.item_id,
                result.code,
                _authority_rejection_message(result, include_worker_lease_recovery=False),
                conflict,
                False,
                "unchanged",
                _rejection_retry(result),
                (),
                _authority_rejection_observations(
                    result.details,
                    tool_names.ITEM_STATUS_TOOL,
                    {
                        "request": {
                            "project_root": request.project_root,
                            "work_root": request.work_root,
                            "operation": "item",
                            "item_id": request.item_id,
                        }
                    },
                ),
                _mismatches(result.details),
            ),
            "rejected",
            None,
        )
    return _committed_authority(durable, store, result, now)


def _attempt_authority(
    raw: Mapping[str, JsonValue],
    token: execution.CancellationToken,
) -> execution.TypedOperationResult[contracts.AttemptAuthorityResult]:
    token.checkpoint()
    schema = "pinboard-mcp-attempt-authority-result/v1"
    try:
        request = msgspec.convert(raw, type=contracts.AttemptAuthorityEnvelope, strict=True).request
        durable = common._resolve_durable(request.project_root, request.work_root)
    except (msgspec.ValidationError, ValueError, OSError) as error:
        inner = raw.get("request")
        subject = inner.get("attempt_id") if isinstance(inner, dict) else None
        return execution.TypedOperationResult(
            contracts.AttemptAuthorityRejected(
                schema,
                "rejected",
                _fallback_subject(subject),
                DecisionFailureCode.TRANSITION_INPUT_INVALID,
                f"Cannot perform attempt authority operation: {error}",
                None,
                False,
                "unchanged",
                RetryDisposition.CORRECT_INPUT,
                (),
                (),
                (),
            ),
            "rejected",
            None,
        )
    store = common.compose_store(durable)
    now = datetime.now(UTC)
    if isinstance(request, contracts.AttemptAuthorityStatusRequest):
        selected = authority_operations.attempt_authority_status(store, AttemptId(request.attempt_id), now)
        token.checkpoint()
        if selected is None:
            return execution.TypedOperationResult(
                contracts.AttemptAuthorityStatusAbsent(
                    schema, request.attempt_id, "absent", False, "unchanged", "safe-to-repeat", ()
                ),
                "ok",
                None,
            )
        return execution.TypedOperationResult(
            contracts.AttemptAuthorityStatusPresent(
                schema,
                request.attempt_id,
                "present",
                selected.task_id,
                selected.host_id,
                selected.lease_id,
                selected.generation,
                selected.expires_at.isoformat(),
                selected.status,
                selected.acquired_at.isoformat(),
                False,
                "unchanged",
                "safe-to-repeat",
                (),
            ),
            "ok",
            None,
        )
    token.checkpoint()
    match request:
        case contracts.AttemptAuthorityAcquireRequest():
            result = authority_operations.acquire_attempt_authority(
                store,
                attempt_id=AttemptId(request.attempt_id),
                task_id=TaskId(request.task_id),
                host_id=HostId(request.host_id),
                lease_id=LeaseId(uuid4().hex),
                acquired_at=now,
                expires_at=now + timedelta(seconds=request.ttl_seconds),
            )
        case contracts.AttemptAuthorityRenewRequest():
            result = authority_operations.renew_attempt_authority(
                store,
                attempt_id=AttemptId(request.attempt_id),
                lease_id=LeaseId(request.lease_id),
                generation=request.generation,
                renewed_at=now,
                expires_at=now + timedelta(seconds=request.ttl_seconds),
            )
        case contracts.AttemptAuthorityReleaseRequest():
            result = authority_operations.release_attempt_authority(
                store,
                attempt_id=AttemptId(request.attempt_id),
                lease_id=LeaseId(request.lease_id),
                generation=request.generation,
                released_at=now,
            )
        case contracts.AttemptAuthorityRevokeRequest():
            result = authority_operations.revoke_attempt_authority(
                store,
                attempt_id=AttemptId(request.attempt_id),
                lease_id=LeaseId(request.lease_id),
                generation=request.generation,
                revoked_at=now,
                actor_task_id=TaskId(request.actor_task_id),
                actor_host_id=HostId(request.actor_host_id),
            )
        case _ as unreachable:
            assert_never(unreachable)
    if isinstance(result, DecisionFailure):
        retained = authority_operations.attempt_authority_status(store, AttemptId(request.attempt_id), now)
        conflict = (
            None
            if retained is None
            else contracts.AttemptAuthorityConflict(
                retained.task_id,
                retained.host_id,
                retained.lease_id,
                retained.generation,
                retained.expires_at.isoformat(),
                retained.status,
            )
        )
        return execution.TypedOperationResult(
            contracts.AttemptAuthorityRejected(
                schema,
                "rejected",
                request.attempt_id,
                result.code,
                _authority_rejection_message(
                    result,
                    include_worker_lease_recovery=not isinstance(request, contracts.AttemptAuthorityRevokeRequest),
                ),
                conflict,
                False,
                "unchanged",
                _rejection_retry(result),
                (),
                _authority_rejection_observations(
                    result.details,
                    tool_names.ATTEMPT_INSPECT_TOOL,
                    {
                        "project_root": request.project_root,
                        "work_root": request.work_root,
                        "attempt_id": request.attempt_id,
                        "reconciliation": None,
                    },
                ),
                _mismatches(result.details),
            ),
            "rejected",
            None,
        )
    return _committed_authority(durable, store, result, now)
