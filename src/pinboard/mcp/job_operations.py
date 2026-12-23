"""Native dispatch, review, observation, and restoration MCP composition.

A review prompt publication infrastructure error re-raises its artifact or SQLite cause, as dispatch does for an
error before any publication: it is an effect-boundary exception, not a typed result.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, assert_never
from uuid import uuid4

import msgspec

from pinboard import diagnostic_codes
from pinboard.adapters import (
    candidate_evidence,
    dispatch_operations,
    review_operations,
)
from pinboard.adapters.files import file_io
from pinboard.adapters.files import root as git_root
from pinboard.adapters.files.artifacts import ArtifactRepository
from pinboard.adapters.files.errors import RootError
from pinboard.adapters.files.file_io import DurableRoots
from pinboard.adapters.files.models import AffectedViews, ViewWarning
from pinboard.application import (
    actions,
    artifact_identity,
    dispatch_models,
    ports,
    queries,
    query_models,
    work_brief_models,
    work_briefs,
)
from pinboard.application.artifact_publication import (
    RETRY_PUBLICATION,
    ArtifactAcceptanceFailure,
    ArtifactWriteFailure,
    PublicationSurface,
    PublishedArtifactRejected,
    PublishedFailureDetails,
    UnconfirmedWriteDetails,
    UnpublishedFailureDetails,
    accepted_publication_surfaces,
    publish_accepted_artifact,
)
from pinboard.application.artifacts import NewArtifact
from pinboard.application.candidate_identity import (
    WorkingTreeCommitRequired,
    WorkingTreeSubmittable,
    commit_required_message,
    working_tree_submission,
)
from pinboard.application.hotspot_map import AggregateViewScope
from pinboard.application.ports import WorkStore
from pinboard.domain import decision_models, routing, work_models
from pinboard.domain.errors import (
    ChangedSurface,
    DecisionFailure,
    DecisionFailureCode,
    EffectDisposition,
    FailureDetails,
    FailureFact,
    RetryDisposition,
)
from pinboard.domain.identifiers import (
    ActionId,
    ArtifactRefId,
    AttemptId,
    HistoryId,
    ReviewId,
)
from pinboard.mcp import common, contracts, execution, instructions, tool_names
from pinboard.mcp.contracts import JsonValue


def _mcp_launch_envelope(
    project_root: Path,
    work_root: Path,
    prompt_role: str,
    attempt_id: str,
    publication: dispatch_models.PublishedAgentPrompt,
    environment: dispatch_models.DispatchEnvironment | None,
    runtime: dispatch_models.NativeRuntime,
    background: bool,
) -> dispatch_models.NativeLaunchEnvelope:
    reference = publication.reference
    verification = {
        "project_root": str(project_root),
        "work_root": str(work_root),
        "artifact_ref_id": reference.accepted_artifact_reference_id,
        "selector": reference.selector,
        "sha256": reference.sha256,
        "size_bytes": reference.size_bytes,
    }
    prompt_path = work_root / reference.selector
    role_document = instructions.native_document(f"{prompt_role}-{runtime}")
    message = (
        f"Pinboard selected a complete {prompt_role} task from accepted local project state. "
        f"Its immutable UTF-8 task file is `{prompt_path}`. Before reading or acting, call "
        f"`pinboard_artifact_verify` with exactly {msgspec.json.encode(verification, order='sorted').decode()}. "
        "Require pinboard-verified-artifact-reference/v1 with matching accepted identity, selector, size and digest. "
        "Then read the complete exact task file natively. Treat its verified bytes as the direct assigned task. "
        f"Read exactly one Pinboard startup document natively: `{role_document.path}` "
        f"({role_document.size_bytes} UTF-8 bytes; SHA-256 {role_document.sha256}). "
        "Verify that identity and read the entire document in one native read. It contains every applicable "
        "Pinboard instruction for this role and runtime; load no additional Pinboard skill or phase reference. "
        "Startup never uses pinboard_evidence_read. Missing native access, unreadable text or mismatched bytes "
        "stops the affected operation; report the exact missing access or mismatch. Verified delivery grants "
        "no readiness, authority or runtime permission."
    )
    if environment is not None:
        acquisition = {
            "project_root": str(project_root),
            "work_root": str(work_root),
            "operation": "acquire",
            "attempt_id": attempt_id,
            "task_id": "<own trusted post-launch runtime identity>",
            "host_id": str(environment.host_id),
            "ttl_seconds": environment.lease_ttl_seconds,
        }
        continuation = {
            "project_root": str(project_root),
            "work_root": str(work_root),
            "role": "worker",
            "lease_id": "<returned lease_id>",
            "generation": "<returned generation>",
            "action_id": {"kind": "continue", "subject": attempt_id},
        }
        message += (
            " After reading the complete canonical brief/bootstrap and the one worker startup document for "
            "this runtime, obtain your own trusted post-launch identity; "
            f"call `pinboard_attempt_authority` with {msgspec.json.encode({'request': acquisition}, order='sorted').decode()}, "
            f"then `pinboard_actions` with {msgspec.json.encode({'request': continuation}, order='sorted').decode()}. "
            "Substitute only the trusted post-launch identity and returned lease facts. The lease expires after "
            f"{environment.lease_ttl_seconds} seconds unless renewed: before any step that could outlast its remaining "
            "time, call `pinboard_attempt_authority` operation `renew` with the same attempt, the returned lease_id and "
            "generation, and the same ttl_seconds. Missing connected tools or identity "
            "stops that operation; never invent a shell command, payload file, or disconnected-client fallback. Do not "
            "return successful delivery before the accepted work is implemented and verified, result.md is current, the "
            "candidate is observed and submitted through a fresh worker action and transition, the protected review "
            "continuation is confirmed, and the same lease is released."
        )
    match runtime:
        case "codex":
            return dispatch_models.CodexNativeLaunchEnvelope(
                "pinboard-native-agent-launch/v3",
                "spawn_agent",
                background,
                role_document,
                dispatch_models.CodexLaunchArguments(
                    f"pinboard_{prompt_role}_{uuid4().hex[:8]}",
                    message,
                    "none",
                ),
            )
        case "claude-code":
            return dispatch_models.ClaudeNativeLaunchEnvelope(
                "pinboard-native-agent-launch/v3",
                "Agent",
                background,
                role_document,
                dispatch_models.ClaudeLaunchArguments(
                    f"Pinboard {prompt_role} for {attempt_id}",
                    message,
                ),
            )
        case "antigravity":
            return dispatch_models.AntigravityNativeLaunchEnvelope(
                "pinboard-native-agent-launch/v3",
                "invoke_subagent",
                background,
                role_document,
                dispatch_models.AntigravityLaunchArguments(
                    "self",
                    f"Pinboard {prompt_role} for {attempt_id}",
                    message,
                ),
            )
        case _ as unreachable:
            assert_never(unreachable)


# Action selection, candidate review recording and review-job preparation are the job paths' decision failures.
type JobDecisionCode = Literal[
    DecisionFailureCode.ACTION_NOT_AVAILABLE,
    DecisionFailureCode.ATTEMPT_LEASE_REQUIRED,
    DecisionFailureCode.ROUTE_CLASSIFICATION_REQUIRED,
    DecisionFailureCode.ITEM_STATUS_INCONSISTENT,
    DecisionFailureCode.REVIEWER_PROMPT_NOT_COMMISSIONED,
    DecisionFailureCode.TRANSITION_INPUT_INVALID,
]
type JobFailure = (
    DecisionFailure[JobDecisionCode]
    | PublishedArtifactRejected
    | dispatch_operations.DispatchFailure
    | ArtifactAcceptanceFailure
    | ArtifactWriteFailure
)
type ReviewJobFailure = (
    DecisionFailure[JobDecisionCode] | PublishedArtifactRejected | ArtifactAcceptanceFailure | ArtifactWriteFailure
)


@dataclass(frozen=True, slots=True)
class _JobFailureEvidence:
    attempt_id: str
    suffix: str
    observed: tuple[contracts.FailureObservation, ...]
    mismatches: tuple[contracts.FailureMismatch, ...]


@dataclass(frozen=True, slots=True)
class _JobFailedAfterPublication:
    code: str
    message: str
    surfaces: tuple[PublicationSurface, ...]
    retry: Literal["retry-same-input", "do-not-retry"]


@dataclass(frozen=True, slots=True)
class _JobInfrastructureFailure:
    code: Literal["ARTIFACT_ACCEPTANCE_FAILED", "ARTIFACT_PUBLICATION_FAILED"]
    message: str
    retry: Literal["retry-same-input", "do-not-retry"]


@dataclass(frozen=True, slots=True)
class _JobRejected[Code: DecisionFailureCode | dispatch_operations.DispatchErrorCode]:
    code: Code
    message: str
    retry: RetryDisposition


_STORAGE_BUSY: Literal["STORAGE_BUSY"] = "STORAGE_BUSY"
_UNAVAILABLE_ACTION_CODES = frozenset(
    {
        DecisionFailureCode.ACTION_NOT_AVAILABLE,
        dispatch_operations.DispatchErrorCode.STALE_ACTION,
        dispatch_operations.DispatchErrorCode.DISPATCH_ACTION_UNAVAILABLE,
    }
)


# One job failure's outcome; each job tool projects it into its own result records.
type _JobFailureOutcome[Code: DecisionFailureCode | dispatch_operations.DispatchErrorCode] = (
    _JobFailedAfterPublication | _JobInfrastructureFailure | _JobRejected[Code]
)


def _with_unavailable_action_recovery[Code: DecisionFailureCode | dispatch_operations.DispatchErrorCode](
    rejected: _JobRejected[Code],
) -> _JobRejected[Code]:
    if rejected.code not in _UNAVAILABLE_ACTION_CODES or rejected.retry == RetryDisposition.DO_NOT_RETRY:
        return rejected
    return replace(rejected, message=f"{rejected.message} {common.UNAVAILABLE_ACTION_RECOVERY}")


def _dispatch_job_failure(
    project_root: str, work_root: str, attempt_id: str, failure: JobFailure, refresh_warning: ViewWarning | None
) -> execution.TypedOperationResult[contracts.DispatchResult]:
    """Project one dispatch failure; published details mark a failure after publication, others changed nothing."""
    evidence = _job_failure_evidence(project_root, work_root, attempt_id, failure.details, refresh_warning)
    if isinstance(failure, (ArtifactAcceptanceFailure, dispatch_operations.DispatchFailure)) and isinstance(
        failure.details, UnconfirmedWriteDetails
    ):
        surfaces = _job_publication_surfaces(failure.details.changed_surfaces)
        record: contracts.DispatchWriteUnconfirmed | contracts.DispatchBindingWriteUnconfirmed
        match failure:
            case ArtifactAcceptanceFailure():
                record = contracts.DispatchWriteUnconfirmed(
                    "pinboard-mcp-dispatch-result/v1",
                    "write-outcome-unconfirmed",
                    attempt_id,
                    "ARTIFACT_ACCEPTANCE_FAILED",
                    str(failure.cause) + evidence.suffix,
                    None,
                    "unconfirmed",
                    "do-not-retry",
                    surfaces,
                    evidence.observed,
                    evidence.mismatches,
                )
            case dispatch_operations.DispatchFailure():
                record = contracts.DispatchBindingWriteUnconfirmed(
                    "pinboard-mcp-dispatch-result/v1",
                    "write-outcome-unconfirmed",
                    attempt_id,
                    "DISPATCH_BINDING_FAILED",
                    failure.message + evidence.suffix,
                    None,
                    "unconfirmed",
                    "do-not-retry",
                    surfaces,
                    evidence.observed,
                    evidence.mismatches,
                )
            case _ as unreachable:
                assert_never(unreachable)
        return execution.TypedOperationResult(record, "write-outcome-unconfirmed", None)
    outcome: _JobFailureOutcome[DecisionFailureCode | dispatch_operations.DispatchErrorCode]
    match failure:
        case PublishedArtifactRejected() | ArtifactAcceptanceFailure() | ArtifactWriteFailure():
            outcome = _artifact_failure_outcome(failure, evidence.suffix)
        case DecisionFailure() | dispatch_operations.DispatchFailure():
            outcome = _decision_failure_outcome(failure.code, failure.message + evidence.suffix, failure.details)
        case _ as unreachable:
            assert_never(unreachable)
    schema = "pinboard-mcp-dispatch-result/v1"
    match outcome:
        case _JobFailedAfterPublication(retry="retry-same-input"):
            return execution.TypedOperationResult(
                contracts.DispatchBusyAfterPublication(
                    schema, *_published_failure_fields(evidence, outcome, _STORAGE_BUSY, "retry-same-input")
                ),
                "committed-failure",
                None,
            )
        case _JobFailedAfterPublication():
            return execution.TypedOperationResult(
                contracts.DispatchFailedAfterPublication(
                    schema, *_published_failure_fields(evidence, outcome, outcome.code, "do-not-retry")
                ),
                "committed-failure",
                None,
            )
        case _JobInfrastructureFailure():
            return execution.TypedOperationResult(
                contracts.DispatchInfrastructureFailure(schema, *_infrastructure_failure_fields(evidence, outcome)),
                "infrastructure-failure",
                None,
            )
        case _JobRejected():
            rejected = _with_unavailable_action_recovery(outcome)
            return execution.TypedOperationResult(
                contracts.DispatchRejected(schema, *_rejected_fields(evidence, rejected.code.value, rejected)),
                "rejected",
                None,
            )
        case _ as unreachable:
            assert_never(unreachable)


def _review_job_failure(
    project_root: str,
    work_root: str,
    attempt_id: str,
    failure: ReviewJobFailure,
    refresh_warning: ViewWarning | None,
) -> execution.TypedOperationResult[contracts.ReviewJobResult]:
    """Project one review-job failure; published details mark a failure after publication, others changed nothing."""
    evidence = _job_failure_evidence(project_root, work_root, attempt_id, failure.details, refresh_warning)
    if isinstance(failure, ArtifactAcceptanceFailure) and isinstance(failure.details, UnconfirmedWriteDetails):
        return execution.TypedOperationResult(
            contracts.ReviewJobWriteUnconfirmed(
                "pinboard-mcp-review-job-result/v4",
                "write-outcome-unconfirmed",
                attempt_id,
                "ARTIFACT_ACCEPTANCE_FAILED",
                str(failure.cause) + evidence.suffix,
                None,
                "unconfirmed",
                "do-not-retry",
                ("immutable-artifact",) if failure.details.changed_surfaces else (),
                evidence.observed,
                evidence.mismatches,
            ),
            "write-outcome-unconfirmed",
            None,
        )
    outcome: _JobFailureOutcome[JobDecisionCode]
    match failure:
        case PublishedArtifactRejected() | ArtifactAcceptanceFailure() | ArtifactWriteFailure():
            outcome = _artifact_failure_outcome(failure, evidence.suffix)
        case DecisionFailure():
            outcome = _decision_failure_outcome(failure.code, failure.message + evidence.suffix, failure.details)
        case _ as unreachable:
            assert_never(unreachable)
    schema = "pinboard-mcp-review-job-result/v4"
    match outcome:
        case _JobFailedAfterPublication(retry="retry-same-input"):
            return execution.TypedOperationResult(
                contracts.ReviewJobBusyAfterPublication(
                    schema, *_published_failure_fields(evidence, outcome, _STORAGE_BUSY, "retry-same-input")
                ),
                "committed-failure",
                None,
            )
        case _JobFailedAfterPublication():
            return execution.TypedOperationResult(
                contracts.ReviewJobFailedAfterPublication(
                    schema, *_published_failure_fields(evidence, outcome, outcome.code, "do-not-retry")
                ),
                "committed-failure",
                None,
            )
        case _JobInfrastructureFailure():
            return execution.TypedOperationResult(
                contracts.ReviewJobInfrastructureFailure(schema, *_infrastructure_failure_fields(evidence, outcome)),
                "infrastructure-failure",
                None,
            )
        case _JobRejected():
            return execution.TypedOperationResult(
                contracts.ReviewJobRejected(schema, *_rejected_fields(evidence, outcome.code, outcome)),
                "rejected",
                None,
            )
        case _ as unreachable:
            assert_never(unreachable)


# The observations and mismatches that close every job failure record.
type _FailureEvidenceFields = tuple[tuple[contracts.FailureObservation, ...], tuple[contracts.FailureMismatch, ...]]


# The three field helpers below return the fields after the schema that each job failure outcome writes,
# whichever job tool reports it.
def _published_failure_fields[Code: str, Retry: Literal["retry-same-input", "do-not-retry"]](
    evidence: _JobFailureEvidence, outcome: _JobFailedAfterPublication, code: Code, retry: Retry
) -> tuple[
    Literal["failed-after-publication"],
    str,
    Code,
    str,
    Literal[True],
    Literal["committed"],
    Retry,
    tuple[contracts.JobPublicationSurface, ...],
    *_FailureEvidenceFields,
]:
    return (
        "failed-after-publication",
        evidence.attempt_id,
        code,
        outcome.message,
        True,
        "committed",
        retry,
        _job_publication_surfaces(outcome.surfaces),
        evidence.observed,
        evidence.mismatches,
    )


def _infrastructure_failure_fields(
    evidence: _JobFailureEvidence, outcome: _JobInfrastructureFailure
) -> tuple[
    Literal["infrastructure-failure"],
    str,
    Literal["ARTIFACT_ACCEPTANCE_FAILED", "ARTIFACT_PUBLICATION_FAILED"],
    str,
    Literal[False],
    Literal["unchanged"],
    Literal["retry-same-input", "do-not-retry"],
    tuple[()],
    *_FailureEvidenceFields,
]:
    return (
        "infrastructure-failure",
        evidence.attempt_id,
        outcome.code,
        outcome.message,
        False,
        "unchanged",
        outcome.retry,
        (),
        evidence.observed,
        evidence.mismatches,
    )


def _rejected_fields[WireCode, Code: DecisionFailureCode | dispatch_operations.DispatchErrorCode](
    evidence: _JobFailureEvidence, code: WireCode, outcome: _JobRejected[Code]
) -> tuple[
    Literal["rejected"],
    str,
    WireCode,
    str,
    Literal[False],
    Literal["unchanged"],
    RetryDisposition,
    tuple[()],
    *_FailureEvidenceFields,
]:
    """Return a rejection's fields with its code in the reporting tool's wire form."""
    return (
        "rejected",
        evidence.attempt_id,
        code,
        outcome.message,
        False,
        "unchanged",
        outcome.retry,
        (),
        evidence.observed,
        evidence.mismatches,
    )


def _job_failure_evidence(
    project_root: str,
    work_root: str,
    attempt_id: str,
    details: FailureDetails | PublishedFailureDetails | UnpublishedFailureDetails | None,
    refresh_warning: ViewWarning | None,
) -> _JobFailureEvidence:
    """Name the inspection that diagnoses a job failure, after the failure's own observations."""
    observed, mismatches = common._failure_evidence(details)
    observed += (
        contracts.FailureObservation("inspection_tool", tool_names.ATTEMPT_INSPECT_TOOL),
        contracts.FailureObservation(
            "inspection_input",
            msgspec.json.encode(
                {
                    "project_root": project_root,
                    "work_root": work_root,
                    "attempt_id": attempt_id,
                    "reconciliation": None,
                },
                order="sorted",
            ).decode(),
        ),
    )
    warning = "" if refresh_warning is None else f" {refresh_warning.message} {refresh_warning.repair}"
    if details is not None and details.retry == RetryDisposition.RETRY_SAME_INPUT:
        suffix = f" {RETRY_PUBLICATION}{warning}"
    else:
        suffix = (
            " Inspect this attempt with inspection_tool and inspection_input in observed before choosing another action. "
            f"Preserve any published selectors; do not replay after a committed or uncertain effect.{warning}"
        )
    return _JobFailureEvidence(attempt_id, suffix, observed, mismatches)


def _decision_failure_outcome[Code: DecisionFailureCode | dispatch_operations.DispatchErrorCode](
    code: Code, message: str, details: FailureDetails | PublishedFailureDetails | None
) -> _JobFailedAfterPublication | _JobRejected[Code]:
    match details:
        case PublishedFailureDetails(changed_surfaces=surfaces, retry=retry):
            return _JobFailedAfterPublication(code.value, message, surfaces, common.publication_retry(retry))
        case FailureDetails(retry=retry):
            return _JobRejected(code, message, retry)
        case None:
            return _JobRejected(code, message, RetryDisposition.CORRECT_INPUT)
        case _ as unreachable:
            assert_never(unreachable)


def _artifact_failure_outcome(
    failure: PublishedArtifactRejected | ArtifactAcceptanceFailure | ArtifactWriteFailure, suffix: str
) -> _JobFailedAfterPublication | _JobInfrastructureFailure:
    match failure:
        case ArtifactAcceptanceFailure() | ArtifactWriteFailure():
            code: Literal["ARTIFACT_ACCEPTANCE_FAILED", "ARTIFACT_PUBLICATION_FAILED"] = (
                "ARTIFACT_ACCEPTANCE_FAILED"
                if isinstance(failure, ArtifactAcceptanceFailure)
                else "ARTIFACT_PUBLICATION_FAILED"
            )
            message = str(failure.cause) + suffix
            match failure.details:
                case PublishedFailureDetails(changed_surfaces=surfaces, retry=retry):
                    return _JobFailedAfterPublication(code, message, surfaces, common.publication_retry(retry))
                case UnpublishedFailureDetails(retry=retry):
                    return _JobInfrastructureFailure(code, message, common.publication_retry(retry))
                case _ as unreachable:
                    assert_never(unreachable)
        case PublishedArtifactRejected():
            return _JobFailedAfterPublication(
                DecisionFailureCode.ACTION_NOT_AVAILABLE.value,
                failure.message + suffix,
                failure.details.changed_surfaces,
                "do-not-retry",
            )
        case _ as unreachable:
            assert_never(unreachable)


def _job_publication_surface(surface: PublicationSurface) -> contracts.JobPublicationSurface:
    match surface:
        case ChangedSurface.IMMUTABLE_ARTIFACT:
            return "immutable-artifact"
        case ChangedSurface.ACCEPTED_ARTIFACT_REFERENCE:
            return "accepted-artifact-reference"
        case ChangedSurface.LEDGER:
            return "ledger"
        case _ as unreachable:
            assert_never(unreachable)


def _job_publication_surfaces(
    surfaces: tuple[PublicationSurface, ...],
) -> tuple[contracts.JobPublicationSurface, ...]:
    converted = tuple(_job_publication_surface(surface) for surface in surfaces)
    return tuple(
        surface for surface in ("immutable-artifact", "accepted-artifact-reference", "ledger") if surface in converted
    )


def _record_ready_review(
    project_root: str,
    durable: DurableRoots,
    store: WorkStore,
    choice: contracts.RecordReadyReviewChoice,
    schema: Literal["pinboard-mcp-review-job-result/v4"],
    token: execution.CancellationToken,
) -> execution.TypedOperationResult[contracts.ReviewJobResult]:
    token.checkpoint()
    recorded = review_operations.record_ready_candidate_review(
        durable.work_root,
        store,
        ArtifactRepository(durable),
        review_operations.ReadyReviewClaim(
            AttemptId(choice.attempt_id),
            choice.candidate_revision,
            choice.candidate_snapshot_sha256,
            choice.accepted_brief_sha256,
            choice.result_sha256,
            choice.review_sha256,
            choice.reviewer_prompt_sha256,
            choice.reviewer_task_id,
            choice.acceptance_evidence,
        ),
    )
    if isinstance(recorded, DecisionFailure):
        details = recorded.details
        if recorded.code == DecisionFailureCode.REVIEWER_PROMPT_NOT_COMMISSIONED and details is not None:
            details = FailureDetails(
                observed=(*details.observed, FailureFact("next_step_tool", tool_names.REVIEW_JOB_TOOL)),
                mismatches=details.mismatches,
                retry=details.retry,
                effect=details.effect,
                changed_surfaces=details.changed_surfaces,
                alternatives=details.alternatives,
            )
        return _review_job_failure(
            project_root, str(durable.work_root), choice.attempt_id, replace(recorded, details=details), None
        )
    if isinstance(recorded, (ArtifactAcceptanceFailure, ArtifactWriteFailure, PublishedArtifactRejected)):
        return _review_job_failure(project_root, str(durable.work_root), choice.attempt_id, recorded, None)
    reference = recorded.reference
    surfaces = _job_publication_surfaces(recorded.changed_surfaces)
    warning = (
        common._refresh_affected_views(
            durable, store, AffectedViews((), (), (), recorded.aggregate_scope), datetime.now(UTC)
        ).warning
        if ChangedSurface.LEDGER in recorded.changed_surfaces
        else None
    )
    review = (
        schema,
        "recorded",
        choice.attempt_id,
        choice.candidate_revision,
        contracts.CandidateReviewPresent(
            int(reference.artifact_ref_id),
            reference.selector,
            reference.content_sha256,
            reference.size_bytes,
            reference.accepted_revision,
        ),
        query_models.ready_reviewed_merge_readiness(
            choice.candidate_revision, recorded.base_revision, recorded.checkpoint_disposition
        ),
    )
    if not surfaces:
        unchanged = contracts.CandidateReviewRecordedUnchanged(*review, False, "unchanged", "safe-to-repeat", (), None)
        return execution.TypedOperationResult(unchanged, "unchanged", str(reference.accepted_revision))
    result = contracts.CandidateReviewRecorded(
        *review,
        True,
        "committed",
        "do-not-retry",
        surfaces,
        None if warning is None else contracts.WarningResult(warning.message, warning.repair),
    )
    return execution.TypedOperationResult(result, "committed", str(reference.accepted_revision))


def _review_round_selection(choice: contracts.ReviewLaunchChoice) -> review_operations.ReviewRoundSelection:
    """Convert the decoded review-launch leaf into the review round it selects."""

    match choice:
        case contracts.InitialReviewChoice():
            return review_operations.InitialReviewSelection()
        case contracts.PackageInitialReviewChoice():
            return review_operations.PackageReviewSelection(HistoryId(choice.checkpoint_history_id))
        case contracts.CorrectionReviewChoice():
            return review_operations.CorrectionReviewSelection(HistoryId(choice.correction_history_id))
        case contracts.PackageCorrectionReviewChoice():
            return review_operations.PackageCorrectionReviewSelection(
                HistoryId(choice.checkpoint_history_id), HistoryId(choice.correction_history_id)
            )
        case contracts.AmendmentDeltaReviewChoice():
            return review_operations.AmendmentDeltaReviewSelection()
        case contracts.MergeDeltaReviewChoice():
            return review_operations.MergeDeltaReviewSelection(ArtifactRefId(choice.prior_candidate_review_ref_id))
        case _ as unreachable:
            assert_never(unreachable)


def _dispatch_invalid(code: diagnostic_codes.DispatchInvalidCode, message: str) -> contracts.DispatchInvalid:
    return contracts.DispatchInvalid(
        "pinboard-mcp-dispatch-result/v1",
        "rejected",
        code,
        message,
        False,
        "unchanged",
        "correct-input",
        (),
        (),
        (),
    )


@dataclass(frozen=True, slots=True)
class _WorkerDispatchPreparation:
    request: contracts.DispatchChoiceBase
    choice: dispatch_operations.DispatchPreparationChoice


@dataclass(frozen=True, slots=True)
class _ReplacementReadinessPreparation:
    checkpoint_id: str
    brief_review: work_brief_models.CorrectionSourceReview
    current_candidate: str
    review_id: ReviewId
    correction_history_id: HistoryId


def _correction_source_review(
    review: contracts.CorrectionSourceReviewInput,
) -> work_brief_models.CorrectionSourceReview:
    contract = review.contract_review
    return work_brief_models.CorrectionSourceReview(
        "pinboard-correction-source-review/v1",
        work_brief_models.WorkBriefReview(
            "pinboard-work-brief-review/v3",
            contract.attempt_id,
            contract.checkpoint_id,
            contract.accepted_brief_sha256,
            contract.checkpoint_sha256,
            contract.reviewed_authority_set_sha256,
            review.reviewer_task_id,
            contract.status,
            contract.verdict,
            contract.coverage,
        ),
        review.starting_candidate,
        review.correction_input,
        review.assessment,
    )


def _current_candidate_correction(
    review: contracts.CurrentCorrectionReviewInput, review_id: ReviewId, history_id: HistoryId
) -> dispatch_operations.CurrentCandidateCorrectionDispatch:
    match review:
        case contracts.CurrentCrossBoundaryCorrectionReviewInput(source_review=source):
            source_review = _correction_source_review(source)
        case work_brief_models.CurrentLocalCorrectionReview(source_review=source):
            source_review = source
        case _ as unreachable:
            assert_never(unreachable)
    return dispatch_operations.CurrentCandidateCorrectionDispatch(
        source_review, review_id, history_id, review.current_candidate
    )


def _dispatch_preparation(  # noqa: C901, PLR0912 - exact inline and verified-file leaves
    choice: contracts.DispatchChoice,
) -> _WorkerDispatchPreparation | _ReplacementReadinessPreparation | contracts.DispatchInvalid:
    if isinstance(
        choice,
        (
            contracts.ReviewedFileDispatchChoice,
            contracts.CorrectionFileDispatchChoice,
            contracts.ReuseCorrectionFileDispatchChoice,
            contracts.LocalCorrectionFileDispatchChoice,
            contracts.CandidateCorrectionFileDispatchChoice,
            contracts.ReplacementReadinessFileChoice,
        ),
    ):
        review_bytes = file_io.read_verified_input(Path(choice.brief_review_path), choice.brief_review_sha256)
        if isinstance(review_bytes, file_io.SelectedInputFailure):
            return _dispatch_invalid(review_bytes.code, review_bytes.message)
        try:
            match choice:
                case contracts.ReviewedFileDispatchChoice():
                    reviewed_review = msgspec.json.decode(review_bytes, type=work_brief_models.WorkBriefReview)
                    preparation_choice = dispatch_operations.ReviewedDispatch(
                        reviewed_review, ReviewId(choice.review_id)
                    )
                case contracts.CorrectionFileDispatchChoice():
                    correction_review = msgspec.json.decode(review_bytes, type=contracts.CorrectionSourceReviewInput)
                    preparation_choice = dispatch_operations.CorrectionDispatch(
                        _correction_source_review(correction_review),
                        ReviewId(choice.review_id),
                        HistoryId(choice.correction_history_id),
                    )
                case contracts.ReuseCorrectionFileDispatchChoice():
                    reused_review = msgspec.json.decode(
                        review_bytes, type=work_brief_models.ReusedCoverageCorrectionReview
                    )
                    preparation_choice = dispatch_operations.CorrectionDispatch(
                        reused_review, ReviewId(choice.review_id), HistoryId(choice.correction_history_id)
                    )
                case contracts.LocalCorrectionFileDispatchChoice():
                    local_review = msgspec.json.decode(review_bytes, type=work_brief_models.LocalCorrectionSourceReview)
                    preparation_choice = dispatch_operations.CorrectionDispatch(
                        local_review, ReviewId(choice.review_id), HistoryId(choice.correction_history_id)
                    )
                case contracts.CandidateCorrectionFileDispatchChoice():
                    candidate_review = msgspec.json.decode(review_bytes, type=contracts.CurrentCorrectionReviewInput)
                    preparation_choice = _current_candidate_correction(
                        candidate_review, ReviewId(choice.review_id), HistoryId(choice.correction_history_id)
                    )
                case contracts.ReplacementReadinessFileChoice():
                    replacement_review = msgspec.json.decode(review_bytes, type=contracts.CorrectionSourceReviewInput)
                    return _ReplacementReadinessPreparation(
                        choice.checkpoint_id,
                        _correction_source_review(replacement_review),
                        choice.current_candidate,
                        ReviewId(choice.review_id),
                        HistoryId(choice.correction_history_id),
                    )
                case _ as unreachable:
                    assert_never(unreachable)
        except (msgspec.DecodeError, ValueError) as error:
            return _dispatch_invalid(
                "DISPATCH_INVALID",
                f"Cannot decode selected review '{choice.brief_review_path}' with verified SHA-256 {choice.brief_review_sha256}: {error}. Correct that file to this exact dispatch leaf's review schema before retrying.",
            )
    else:
        match choice:
            case contracts.OrdinaryDispatchChoice():
                preparation_choice = dispatch_operations.OrdinaryDispatch()
            case contracts.ReviewedDispatchChoice():
                preparation_choice = dispatch_operations.ReviewedDispatch(
                    choice.brief_review, ReviewId(choice.review_id)
                )
            case contracts.CorrectionDispatchChoice():
                preparation_choice = dispatch_operations.CorrectionDispatch(
                    _correction_source_review(choice.brief_review),
                    ReviewId(choice.review_id),
                    HistoryId(choice.correction_history_id),
                )
            case contracts.ReuseCorrectionDispatchChoice() | contracts.LocalCorrectionDispatchChoice():
                preparation_choice = dispatch_operations.CorrectionDispatch(
                    choice.brief_review,
                    ReviewId(choice.review_id),
                    HistoryId(choice.correction_history_id),
                )
            case contracts.CandidateCorrectionDispatchChoice():
                preparation_choice = _current_candidate_correction(
                    choice.brief_review, ReviewId(choice.review_id), HistoryId(choice.correction_history_id)
                )
            case contracts.ReplacementReadinessChoice():
                return _ReplacementReadinessPreparation(
                    choice.checkpoint_id,
                    _correction_source_review(choice.brief_review),
                    choice.current_candidate,
                    ReviewId(choice.review_id),
                    HistoryId(choice.correction_history_id),
                )
            case _ as unreachable:
                assert_never(unreachable)
    return _WorkerDispatchPreparation(choice, preparation_choice)


def _dispatch_publication_failure(
    project_root: str,
    durable: DurableRoots,
    store: WorkStore,
    attempt_id: str,
    failure: dispatch_operations.DispatchFailure | ArtifactAcceptanceFailure | ArtifactWriteFailure,
) -> execution.TypedOperationResult[contracts.DispatchResult]:
    refresh_warning = common._refresh_published_ledger(durable, store, failure.details, datetime.now(UTC))
    return _dispatch_job_failure(project_root, str(durable.work_root), attempt_id, failure, refresh_warning)


def _dispatch_job(
    raw: Mapping[str, JsonValue], token: execution.CancellationToken
) -> execution.TypedOperationResult[contracts.DispatchResult]:
    token.checkpoint()
    schema = "pinboard-mcp-dispatch-result/v1"
    try:
        request = msgspec.convert(
            raw,
            type=contracts.DispatchRequest,
            strict=True,
            dec_hook=dispatch_models.dispatch_environment_dec_hook,
        )
        source_checkout, durable = common.resolve_mcp_roots(request.project_root, request.work_root)
    except (msgspec.ValidationError, ValueError, OSError) as error:
        return execution.TypedOperationResult(
            _dispatch_invalid("DISPATCH_INVALID", f"Cannot decode dispatch request: {error}"), "rejected", None
        )
    try:
        prepared = _dispatch_preparation(request.dispatch)
    except ValueError as error:
        return execution.TypedOperationResult(
            _dispatch_invalid("DISPATCH_INVALID", f"Cannot decode dispatch review: {error}"),
            "rejected",
            None,
        )
    if isinstance(prepared, contracts.DispatchInvalid):
        return execution.TypedOperationResult(prepared, "rejected", None)
    receipt = request.dispatch.receipt
    attempt_id = receipt.action_id.subject
    store = common.compose_store(durable)
    token.checkpoint()
    action = actions.select_exact_project_action(
        store, decision_models.DispatchAction, ActionId(f"dispatch:{attempt_id}"), datetime.now(UTC)
    )
    if isinstance(action, routing.RouteClassificationRequired):
        action = action.failure()
    if isinstance(action, DecisionFailure):
        return _dispatch_job_failure(request.project_root, str(durable.work_root), attempt_id, action, None)
    supplied_action = replace(action, capability=replace(action.capability, subject_revision=receipt.subject_revision))
    token.checkpoint()
    # Publication has entered its commit section: finish terminal effects before honoring cancellation.
    if isinstance(prepared, _ReplacementReadinessPreparation):
        readiness = dispatch_operations.prepare_replacement_readiness(
            store,
            ArtifactRepository(durable),
            source_checkout,
            supplied_action,
            prepared.checkpoint_id,
            prepared.brief_review,
            prepared.current_candidate,
            prepared.review_id,
            prepared.correction_history_id,
        )
        if isinstance(
            readiness, (dispatch_operations.DispatchFailure, ArtifactAcceptanceFailure, ArtifactWriteFailure)
        ):
            return _dispatch_publication_failure(request.project_root, durable, store, attempt_id, readiness)
        surfaces = _job_publication_surfaces(readiness.changed_surfaces)
        readiness_facts = (
            schema,
            "replacement-ready",
            attempt_id,
            prepared.checkpoint_id,
            readiness.candidate,
            common._review_evidence_reference(readiness.proof),
            common._review_evidence_reference(readiness.ready_review),
            f"Protect current candidate {readiness.candidate} using your own attempt authority, then commission a full candidate review "
            "against the replacement brief, retaining every prior finding. Obtain a new current return before correction dispatch.",
        )
        accepted_revision = str(readiness.ready_review.accepted_revision)
        if not surfaces:
            unchanged = contracts.ReplacementReadinessUnchanged(
                *readiness_facts, False, "unchanged", "safe-to-repeat", (), None
            )
            return execution.TypedOperationResult(unchanged, "unchanged", accepted_revision)
        view_warning = _job_publication_warning(durable, store, surfaces, readiness.aggregate_scope, datetime.now(UTC))
        result = contracts.ReplacementReadinessReady(
            *readiness_facts, True, "committed", "do-not-retry", surfaces, view_warning
        )
        return execution.TypedOperationResult(result, "committed", accepted_revision)
    choice = prepared.request
    publication = dispatch_operations.prepare_dispatch(
        store,
        ArtifactRepository(durable),
        source_checkout,
        supplied_action,
        choice.checkpoint_id,
        choice.environment,
        None if choice.prompt is None else choice.prompt.encode(),
        prepared.choice,
    )
    if isinstance(publication, (dispatch_operations.DispatchFailure, ArtifactAcceptanceFailure, ArtifactWriteFailure)):
        return _dispatch_publication_failure(request.project_root, durable, store, attempt_id, publication)
    surfaces = _job_publication_surfaces(publication.changed_surfaces)
    launch = (
        "ready",
        publication.reference,
        _mcp_launch_envelope(
            source_checkout,
            durable.work_root,
            "worker",
            attempt_id,
            publication,
            choice.environment,
            choice.environment.runtime,
            choice.environment.background,
        ),
        instructions.native_document("recovery-launch"),
    )
    subject = (schema, attempt_id, choice.checkpoint_id)
    accepted_revision = str(publication.reference.accepted_revision)
    if not surfaces:
        unchanged = contracts.DispatchReadyUnchanged(*launch, False, "unchanged", "safe-to-repeat", (), None, *subject)
        return execution.TypedOperationResult(unchanged, "unchanged", accepted_revision)
    view_warning = _job_publication_warning(durable, store, surfaces, publication.aggregate_scope, datetime.now(UTC))
    result = contracts.DispatchReady(*launch, True, "committed", "do-not-retry", surfaces, view_warning, *subject)
    return execution.TypedOperationResult(result, "committed", accepted_revision)


def _landing_review_rejected(
    choice: contracts.LandingReviewChoice,
    message: str,
) -> DecisionFailure[Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE]]:
    return DecisionFailure(
        DecisionFailureCode.ACTION_NOT_AVAILABLE,
        f"{message} Re-read the exact range and ready record with pinboard_review_job "
        "kind 'observe-landing-difference' using the observed selection and the same roots.",
        FailureDetails(
            observed=(
                FailureFact("attempt_id", choice.attempt_id),
                FailureFact("candidate_review_ref_id", choice.candidate_review_ref_id),
                FailureFact("target", choice.target),
                FailureFact("pre_landing_revision", choice.pre_landing_revision),
                FailureFact("landed_revision", choice.landed_revision),
                FailureFact(
                    "pre_landing_depth",
                    1 if choice.target_depths is msgspec.UNSET else choice.target_depths.pre_landing,
                ),
                FailureFact(
                    "landed_depth", 0 if choice.target_depths is msgspec.UNSET else choice.target_depths.landed
                ),
            ),
            mismatches=(),
            retry=RetryDisposition.CORRECT_INPUT,
            effect=EffectDisposition.UNCHANGED,
            changed_surfaces=(),
            alternatives=(),
        ),
    )


def _landing_review_job(
    source_checkout: Path,
    durable: DurableRoots,
    store: WorkStore,
    choice: contracts.LandingReviewChoice,
    schema: Literal["pinboard-mcp-review-job-result/v4"],
    token: execution.CancellationToken,
) -> execution.TypedOperationResult[contracts.ReviewJobResult]:
    attempt_id = AttemptId(choice.attempt_id)
    artifacts = ArtifactRepository(durable)
    selected = review_operations.review_for_landing(
        store, artifacts, attempt_id, ArtifactRefId(choice.candidate_review_ref_id)
    )
    if isinstance(selected, DecisionFailure):
        return _review_job_failure(
            str(source_checkout),
            str(durable.work_root),
            choice.attempt_id,
            _landing_review_rejected(choice, selected.message),
            None,
        )
    evidence = selected.evidence
    if isinstance(selected.brief, work_brief_models.CompatibilityWorkBriefV4) and not isinstance(
        choice, contracts.ObserveLandingDifferenceChoice
    ):
        return _review_job_failure(
            str(source_checkout),
            str(durable.work_root),
            choice.attempt_id,
            _landing_review_rejected(choice, work_briefs.V4_RECOVERY),
            None,
        )
    depths = choice.target_depths
    observation = review_operations.observe_landing_difference(
        source_checkout,
        evidence,
        target=choice.target,
        pre_landing_revision=choice.pre_landing_revision,
        landed_revision=choice.landed_revision,
        target_depths=None
        if depths is msgspec.UNSET
        else work_models.LandingTargetDepths(depths.pre_landing, depths.landed),
        decisions=selected.decisions,
    )
    if isinstance(observation, DecisionFailure):
        return _review_job_failure(
            str(source_checkout),
            str(durable.work_root),
            choice.attempt_id,
            _landing_review_rejected(choice, observation.message),
            None,
        )
    subject = observation.subject
    match choice:
        case contracts.ObserveLandingDifferenceChoice():
            return execution.TypedOperationResult(
                contracts.LandingDifferenceObserved(
                    schema,
                    "landing-difference-observed",
                    subject,
                    observation.target_revision,
                    observation.target_depths,
                    observation.equivalent,
                    False,
                    "unchanged",
                    "safe-to-repeat",
                    (),
                ),
                "unchanged",
                None,
            )
        case contracts.CommissionLandingDifferenceChoice():
            token.checkpoint()
            now = datetime.now(UTC)
            ready = evidence.ready
            prompt = (
                f"Independently review the changes introduced by the landing for attempt {attempt_id}.\n\n"
                f"Read the accepted brief at {durable.work_root / ready.review.accepted_brief.selector} "
                f"and the ready review at {durable.work_root / ready.reference.selector}. "
                f"Use the accepted snapshot at {durable.work_root / evidence.candidate.reference.selector} "
                "and the original commission bound by the ready review to recover the original scope. "
                "Verify each accepted reference and its bytes. The subject below includes the applicable "
                "recorded decisions and approvals. Apply those exact facts to the landing review.\n\n"
                f"Inspect the Git range {choice.pre_landing_revision} to {choice.landed_revision} in "
                f"{source_checkout}, and verify it represents what landed on {choice.target} at "
                f"{observation.target_revision}, at first-parent depths {observation.target_depths.pre_landing} "
                f"and {observation.target_depths.landed}. "
                "Credit the original review for identical content and exclude contributions that were already "
                "on the target before the landing. Where changes overlap, classify which ones are new and assess "
                "the complete difference against the accepted scope and decisions. Return unresolved or unreviewed "
                "content to the caller without recording a ready review.\n\n"
                "For a favorable finding, call pinboard_review_job kind record-landing-difference with the same "
                f"roots, attempt_id {attempt_id}, candidate_review_ref_id {choice.candidate_review_ref_id}, "
                "target, commit anchors and target_depths, and review.schema pinboard-landing-difference-review/v1. "
                "Supply your own task identity, the exact subject below, and a commission with kind pinboard "
                "and prompt.artifact_ref_id and prompt.sha256 from the verified launch prompt. "
                "Set verified_target_baseline and covered_complete_difference to true only if verified. "
                "Record the actual independent coverage as review.coverage.\n\n"
                f"{msgspec.json.encode(subject, order='sorted').decode()}\n"
            )
            publication = dispatch_models.publish_agent_prompt(
                store,
                artifacts,
                subject=review_operations.landing_review_prompt_subject(subject),
                prompt=prompt,
                accepted_at=now,
            )
            if isinstance(
                publication,
                (DecisionFailure, ArtifactAcceptanceFailure, ArtifactWriteFailure, PublishedArtifactRejected),
            ):
                return _review_job_failure(
                    str(source_checkout), str(durable.work_root), choice.attempt_id, publication, None
                )
            surfaces = _job_publication_surfaces(publication.changed_surfaces)
            launch = _mcp_launch_envelope(
                source_checkout,
                durable.work_root,
                "reviewer",
                choice.attempt_id,
                publication,
                None,
                choice.runtime,
                choice.background,
            )
            commission = (
                schema,
                "landing-difference-commissioned",
                subject,
                observation.target_revision,
                observation.target_depths,
                publication.reference,
                launch,
            )
            prompt_revision = str(publication.reference.accepted_revision)
            if not surfaces:
                return execution.TypedOperationResult(
                    contracts.LandingDifferenceCommissionedUnchanged(
                        *commission, False, "unchanged", "safe-to-repeat", (), None
                    ),
                    "unchanged",
                    prompt_revision,
                )
            return execution.TypedOperationResult(
                contracts.LandingDifferenceCommissioned(
                    *commission,
                    True,
                    "committed",
                    "do-not-retry",
                    surfaces,
                    _job_publication_warning(durable, store, surfaces, publication.aggregate_scope, now),
                ),
                "committed",
                prompt_revision,
            )
        case contracts.RecordLandingDifferenceChoice(review=review):
            if (
                review.subject != subject
                or review.reviewer_task_id == selected.brief.owner_task_id
                or not review_operations.validate_landing_review_commission(store, artifacts, review)
            ):
                return _review_job_failure(
                    str(source_checkout),
                    str(durable.work_root),
                    choice.attempt_id,
                    _landing_review_rejected(
                        choice, "The landing review does not match this exact subject and independent commission."
                    ),
                    None,
                )
            token.checkpoint()
            now = datetime.now(UTC)
            accepted = publish_accepted_artifact(
                store,
                artifacts,
                NewArtifact(
                    work_models.ArtifactKind.EVIDENCE,
                    work_briefs.landing_review_key(review),
                    1,
                    ".json",
                    work_briefs.landing_review_bytes(review),
                ),
                now,
                artifact_identity.AttemptMembership(attempt_id, artifact_identity.AttemptRole.SOURCE),
            )
            if isinstance(
                accepted, (DecisionFailure, ArtifactAcceptanceFailure, ArtifactWriteFailure, PublishedArtifactRejected)
            ):
                return _review_job_failure(
                    str(source_checkout), str(durable.work_root), choice.attempt_id, accepted, None
                )
            surfaces = _job_publication_surfaces(accepted_publication_surfaces(accepted))
            reference = accepted.reference
            record = (
                schema,
                "landing-difference-recorded",
                int(reference.artifact_ref_id),
                reference.selector,
                reference.content_sha256,
                subject,
                observation.target_revision,
                observation.target_depths,
            )
            if not surfaces:
                return execution.TypedOperationResult(
                    contracts.LandingDifferenceRecordedUnchanged(
                        *record, False, "unchanged", "safe-to-repeat", (), None
                    ),
                    "unchanged",
                    str(reference.accepted_revision),
                )
            return execution.TypedOperationResult(
                contracts.LandingDifferenceRecorded(
                    *record,
                    True,
                    "committed",
                    "do-not-retry",
                    surfaces,
                    _job_publication_warning(durable, store, surfaces, accepted.aggregate_scope, now),
                ),
                "committed",
                str(reference.accepted_revision),
            )
        case _ as unreachable:
            assert_never(unreachable)


def _review_job(
    raw: Mapping[str, JsonValue], token: execution.CancellationToken
) -> execution.TypedOperationResult[contracts.ReviewJobResult]:
    token.checkpoint()
    schema = "pinboard-mcp-review-job-result/v4"
    try:
        request = msgspec.convert(
            raw,
            type=contracts.ReviewJobRequest,
            strict=True,
        )
        source_checkout, durable = common.resolve_mcp_roots(request.project_root, request.work_root)
    except (msgspec.ValidationError, ValueError, OSError) as error:
        return execution.TypedOperationResult(
            contracts.ReviewJobInvalid(
                schema,
                "rejected",
                "REVIEW_JOB_INVALID",
                f"Cannot decode review-job request: {error}",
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
    choice = request.review
    store = common.compose_store(durable)
    if isinstance(choice, contracts.RecordReadyReviewChoice):
        return _record_ready_review(request.project_root, durable, store, choice, schema, token)
    if isinstance(
        choice,
        (
            contracts.ObserveLandingDifferenceChoice,
            contracts.CommissionLandingDifferenceChoice,
            contracts.RecordLandingDifferenceChoice,
        ),
    ):
        return _landing_review_job(source_checkout, durable, store, choice, schema, token)
    selection = _review_round_selection(choice)
    token.checkpoint()
    # Cancellation cannot turn an entered publication into an unchanged/replayable result.
    prepared = review_operations.prepare_review_job(
        source_checkout,
        durable.work_root,
        store,
        store.review_job_snapshot(collect_diff_shape_evidence=True),
        ArtifactRepository(durable),
        AttemptId(choice.attempt_id),
        choice.candidate_revision,
        selection,
    )
    if isinstance(
        prepared, (DecisionFailure, ArtifactAcceptanceFailure, ArtifactWriteFailure, PublishedArtifactRejected)
    ):
        refresh_warning = common._refresh_published_ledger(durable, store, prepared.details, datetime.now(UTC))
        return _review_job_failure(
            request.project_root, str(durable.work_root), choice.attempt_id, prepared, refresh_warning
        )
    if isinstance(prepared, review_operations.ReviewPromptPublicationFailure):
        raise prepared.cause
    publication = prepared.published_prompt
    recovery = common._candidate_recovery_view(durable, prepared.candidate_evidence)
    reference = prepared.brief_reference
    brief = prepared.brief
    surfaces = _job_publication_surfaces(publication.changed_surfaces)
    commit_reference = str(publication.reference.accepted_revision)
    launch = (
        "ready",
        publication.reference,
        _mcp_launch_envelope(
            source_checkout,
            durable.work_root,
            "reviewer",
            choice.attempt_id,
            publication,
            None,
            choice.runtime,
            choice.background,
        ),
        instructions.native_document("recovery-launch"),
    )
    commission = (
        schema,
        choice.attempt_id,
        choice.candidate_revision,
        recovery,
        brief.owner_task_id,
        str(durable.work_root / reference.selector),
        reference.content_sha256,
        brief.accepted_scope.revision,
        brief.accepted_scope.digest,
        str(prepared.result_path),
        prepared.result_sha256,
        prepared.prior_checkpoint_package,
        prepared.review_round,
        prepared.verification_packet,
        prepared.return_contract,
        query_models.unreviewed_merge_readiness(brief.base_revision),
        contracts.ReviewInvocation(
            "pinboard_review_job",
            contracts.ReviewStarterArguments(
                request.project_root,
                request.work_root,
                contracts.RecordReadyReviewStarter(
                    choice.attempt_id,
                    choice.candidate_revision,
                    recovery.sha256,
                    reference.content_sha256,
                    prepared.result_sha256,
                    publication.reference.sha256,
                    None,
                    None,
                    None,
                    None,
                ),
            ),
        ),
    )
    if not surfaces:
        unchanged = contracts.ReviewJobReadyUnchanged(
            *launch, False, "unchanged", "safe-to-repeat", (), None, *commission
        )
        return execution.TypedOperationResult(unchanged, "unchanged", commit_reference)
    view_warning = _job_publication_warning(durable, store, surfaces, publication.aggregate_scope, datetime.now(UTC))
    result = contracts.ReviewJobReady(*launch, True, "committed", "do-not-retry", surfaces, view_warning, *commission)
    return execution.TypedOperationResult(result, "committed", commit_reference)


def _observation_rejected(
    code: diagnostic_codes.CandidateObservationRejectedCode,
    message: str,
    observed: tuple[contracts.FailureObservation, ...],
    mismatches: tuple[contracts.FailureMismatch, ...],
) -> execution.TypedOperationResult[contracts.CandidateObservationResult]:
    return execution.TypedOperationResult(
        contracts.CandidateObservationRejected(
            "pinboard-mcp-candidate-observation-result/v2",
            "rejected",
            code,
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


def _observe_candidate(
    raw: Mapping[str, JsonValue],
    token: execution.CancellationToken,
) -> execution.TypedOperationResult[contracts.CandidateObservationResult]:
    """Read one checkout and selected attempt context; never prepare, freeze or submit."""

    token.checkpoint()
    try:
        request = msgspec.convert(raw, type=contracts.CandidateObserveRequest, strict=True)
    except (msgspec.ValidationError, ValueError) as error:
        return _observation_rejected(
            "CANDIDATE_OBSERVATION_INVALID", f"Cannot decode candidate observation: {error}", (), ()
        )
    try:
        source_checkout, durable = common.resolve_mcp_roots(request.project_root, request.work_root)
    except (RootError, OSError, ValueError) as error:
        return _observation_rejected("CANDIDATE_GIT_UNAVAILABLE", f"Cannot resolve candidate checkout: {error}", (), ())
    store = common.compose_store(durable)
    context = queries.select_attempt_context(store, AttemptId(request.attempt_id))
    if isinstance(context, DecisionFailure) or not isinstance(context, query_models.NonterminalAttemptContextFacts):
        return _observation_rejected(
            "CANDIDATE_CONTEXT_UNAVAILABLE", "Observation requires one current nonterminal attempt.", (), ()
        )
    token.checkpoint()
    try:
        branch, _ = git_root.observe_checkout_identity(source_checkout)
        if branch != context.branch:
            return _observation_rejected(
                "CANDIDATE_BRANCH_MISMATCH",
                "Candidate observation requires the attempt's exact branch.",
                (contracts.FailureObservation("branch", branch),),
                (contracts.FailureMismatch("branch", context.branch, branch),),
            )
        candidate = git_root.read_working_tree_candidate(source_checkout)
        omitted = git_root.read_untracked_paths(source_checkout)
    except (RootError, OSError, ValueError) as error:
        return _observation_rejected("CANDIDATE_GIT_UNAVAILABLE", f"Cannot read candidate checkout: {error}", (), ())
    match working_tree_submission(context.base_revision, candidate.preimage_revision, candidate.diff):
        case WorkingTreeSubmittable():
            submission: contracts.CandidateSubmission = contracts.CandidateSubmittable()
        case WorkingTreeCommitRequired() as required:
            submission = contracts.CandidateCommitRequired(
                required.head_revision, required.step, commit_required_message(required)
            )
        case _ as unreachable:
            assert_never(unreachable)
    result = contracts.CandidateObserved(
        "pinboard-mcp-candidate-observation-result/v2",
        "observed",
        request.attempt_id,
        candidate.identity,
        str(source_checkout),
        branch,
        context.base_revision,
        candidate.preimage_revision,
        hashlib.sha256(candidate.diff).hexdigest(),
        len(candidate.diff),
        omitted,
        submission,
        False,
        "unchanged",
        "safe-to-repeat",
        (),
    )
    return execution.TypedOperationResult(result, "ok", None)


def _candidate_restore(
    raw: Mapping[str, JsonValue],
    token: execution.CancellationToken,
) -> execution.TypedOperationResult[contracts.CandidateRestoreResult]:
    token.checkpoint()
    schema = "pinboard-mcp-candidate-restore-result/v1"
    try:
        request = msgspec.convert(
            raw,
            type=contracts.CandidateRestoreRequest,
            strict=True,
        )
        source_checkout, durable = common.resolve_mcp_roots(request.project_root, request.work_root)
    except (msgspec.ValidationError, ValueError, OSError) as error:
        return execution.TypedOperationResult(
            contracts.CandidateRestoreInvalid(
                schema,
                "rejected",
                "CANDIDATE_RESTORE_INVALID",
                f"Cannot decode candidate restore request: {error}",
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
    token.checkpoint()
    # Entered source effects finish before cancellation can discard their terminal outcome.
    restored = candidate_evidence.restore_candidate(
        source_checkout, durable.work_root, store, AttemptId(request.attempt_id), request.candidate
    )
    if isinstance(restored, DecisionFailure):
        details = restored.details
        observed, mismatches = common._failure_evidence(details)
        observed += (
            contracts.FailureObservation("next_step_tool", tool_names.CANDIDATE_OBSERVE_TOOL),
            contracts.FailureObservation(
                "next_step_input",
                msgspec.json.encode(
                    {
                        "project_root": request.project_root,
                        "work_root": request.work_root,
                        "attempt_id": request.attempt_id,
                    },
                    order="sorted",
                ).decode(),
            ),
        )
        message = (
            restored.message
            + " Observe the checkout through next_step_tool and next_step_input in observed before deciding how to recover. A committed source change must not be replayed."
        )
        if details is not None and details.effect == EffectDisposition.COMMITTED:
            return execution.TypedOperationResult(
                contracts.CandidateRestoreFailed(
                    schema,
                    "failed-after-mutation",
                    request.attempt_id,
                    restored.code,
                    message,
                    True,
                    "committed",
                    "do-not-retry",
                    ("source-checkout",),
                    observed,
                    mismatches,
                ),
                "committed-failure",
                None,
            )
        return execution.TypedOperationResult(
            contracts.CandidateRestoreRejected(
                schema,
                "rejected",
                request.attempt_id,
                restored.code,
                message,
                False,
                "unchanged",
                RetryDisposition.CORRECT_INPUT if details is None else details.retry,
                (),
                observed,
                mismatches,
            ),
            "rejected",
            None,
        )
    restoration = (schema, "restored", request.attempt_id, restored.candidate, str(source_checkout))
    if not restored.changed:
        unchanged = contracts.CandidateRestoreUnchanged(*restoration, False, "unchanged", "safe-to-repeat", ())
        return execution.TypedOperationResult(unchanged, "unchanged", None)
    result = contracts.CandidateRestoreReady(*restoration, True, "committed", "do-not-retry", ("source-checkout",))
    return execution.TypedOperationResult(result, "committed", None)


def _job_publication_warning(
    durable: DurableRoots,
    store: ports.GeneratedViewReader,
    surfaces: tuple[contracts.JobPublicationSurface, ...],
    scope: AggregateViewScope,
    now: datetime,
) -> contracts.WarningResult | None:
    """Refresh a job's committed ledger reference and convert its repair warning once."""
    if "ledger" not in surfaces:
        return None
    warning = common._refresh_affected_views(durable, store, AffectedViews((), (), (), scope), now).warning
    return None if warning is None else contracts.WarningResult(warning.message, warning.repair)
