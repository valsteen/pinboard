"""Shared MCP root composition and transport projection helpers."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Literal, assert_never

from pinboard.adapters import dispatch_operations
from pinboard.adapters.files.file_io import DurableRoots, resolve_durable_roots
from pinboard.adapters.files.models import AffectedViews, ViewWarning
from pinboard.adapters.files.root import resolve_checkout_roots
from pinboard.adapters.generated_views import refresh as _refresh_affected_views
from pinboard.adapters.sqlite.store import SQLiteWorkStore
from pinboard.application import (
    candidate_snapshots,
    stored_state,
)
from pinboard.application.artifact_publication import (
    RETRY_PUBLICATION,
    ArtifactAcceptanceFailure,
    PublishedFailureDetails,
    UnconfirmedWriteDetails,
    UnpublishedFailureDetails,
)
from pinboard.application.artifacts import PreparedArtifactIdentity
from pinboard.application.ports import GeneratedViewReader
from pinboard.domain.errors import (
    ChangedSurface,
    FailureDetails,
    RetryDisposition,
)
from pinboard.domain.identifiers import AttemptId
from pinboard.mcp import contracts, tool_names
from pinboard.mcp.contracts import JsonValue

# Shared by every lease-protected worker rejection so an expired lease is never replaced over another owner.
ATTEMPT_LEASE_RECOVERY = (
    "Read pinboard_attempt_authority operation status for this attempt_id. Reacquire with operation acquire, using "
    "your own trusted task and host and the dispatched ttl_seconds, only when that status shows your own lease "
    "expired; then reinspect the attempt and discover a fresh action through pinboard_actions with the new lease and "
    "generation. If another owner holds live authority, or the lease was released or revoked, stop and report it; "
    "never revoke it or reuse the old lease."
)

# Returned with an unchanged rejection whose action is stale or gone. The failure message precedes it.
UNAVAILABLE_ACTION_RECOVERY = (
    "If the message names another condition or route, such as a different review binding or an unresolved "
    "replacement, follow that. Otherwise discard this receipt and reselect only the same exact action through "
    "pinboard_actions. Apply its fresh receipt once, without a report, while its semantics, role and payload are "
    "unchanged and existing authorization can refresh or reacquire authority. Never switch role or skip to another "
    "lifecycle state. Stop when the action is gone or changed, authority cannot be refreshed, state is invalid, or "
    "the lease or turn deadline cannot fit another try. Report that only when it changes the human's outcome, next "
    "action or a required decision. Preserve the evidence and report a contradiction only when a freshly selected "
    "receipt is refused, no project revision intervened and the message names no other condition."
)


def _resolve_durable(project_root: str, work_root: str) -> DurableRoots:
    return resolve_mcp_roots(project_root, work_root)[1]


def resolve_mcp_roots(project_root: str, work_root: str) -> tuple[Path, DurableRoots]:
    source_checkout, shared_repository = resolve_checkout_roots(Path(project_root))
    return source_checkout, _require_initialized_durable(shared_repository, Path(work_root))


_resolve_source_and_durable = resolve_mcp_roots


def compose_store(durable: DurableRoots) -> SQLiteWorkStore:
    return SQLiteWorkStore(durable.database_path)


def select_capture_item(  # noqa: C901 - one MCP boundary interprets its supported item and attempt selectors
    shared_repository: Path, work_root: str | None, arguments: Mapping[str, JsonValue]
) -> str | None:
    request = arguments.get("request")
    selected = request if isinstance(request, dict) else arguments
    item_id = selected.get("item_id")
    if isinstance(item_id, str):
        return item_id
    for field in ("brief", "proposal"):
        value = arguments.get(field)
        if isinstance(value, dict):
            item_id = value.get("item_id")
            if isinstance(item_id, str):
                return item_id
            relation = value.get("relation")
            if isinstance(relation, dict) and isinstance(related_item := relation.get("item"), str):
                return related_item
    attempt_id = selected.get("attempt_id")
    if not isinstance(attempt_id, str):
        review = arguments.get("review")
        if isinstance(review, dict):
            attempt_id = review.get("attempt_id")
    action = selected.get("action_id") or selected.get("receipt")
    dispatch = arguments.get("dispatch")
    if action is None and isinstance(dispatch, dict):
        action = dispatch.get("receipt")
    subject: str | None = None
    if isinstance(action, dict):
        nested_action = action.get("action_id")
        action_id = nested_action if isinstance(nested_action, dict) else action
        subject_value = action_id.get("subject")
        if isinstance(subject_value, str):
            subject = subject_value
            attempt_id = subject_value
    if isinstance(attempt_id, str) and work_root is not None:
        durable = resolve_durable_roots(shared_repository, Path(work_root))
        context = compose_store(durable).read_attempt_context(AttemptId(attempt_id))
        if context is not None:
            return str(context.work_item_id)
    return subject


def _candidate_recovery_view(
    durable: DurableRoots,
    evidence: candidate_snapshots.CandidateSnapshotEvidence,
) -> contracts.CandidateRecoveryPresent:
    snapshot = evidence.snapshot
    return contracts.CandidateRecoveryPresent(
        candidate_snapshots.candidate_kind(snapshot),
        snapshot.candidate,
        snapshot.branch,
        snapshot.preimage_revision,
        int(evidence.reference.artifact_ref_id),
        evidence.reference.selector,
        evidence.reference.content_sha256,
        evidence.reference.size_bytes,
        contracts.CandidateRestoreInvocation(
            tool_names.CANDIDATE_RESTORE_TOOL,
            contracts.CandidateRestoreArguments(None, str(durable.work_root), snapshot.attempt_id, snapshot.candidate),
            ("project_root",),
        ),
    )


def _failure_evidence(
    details: FailureDetails
    | PublishedFailureDetails
    | UnpublishedFailureDetails
    | dispatch_operations.CorrectionReadDetails
    | None,
) -> tuple[tuple[contracts.FailureObservation, ...], tuple[contracts.FailureMismatch, ...]]:
    if details is None:
        return (), ()
    return (
        tuple(contracts.FailureObservation(fact.field, fact.value) for fact in details.observed),
        tuple(contracts.FailureMismatch(fact.field, fact.expected, fact.observed) for fact in details.mismatches),
    )


def publication_retry(
    retry: Literal[RetryDisposition.RETRY_SAME_INPUT, RetryDisposition.DO_NOT_RETRY],
) -> Literal["retry-same-input", "do-not-retry"]:
    match retry:
        case RetryDisposition.RETRY_SAME_INPUT:
            return "retry-same-input"
        case RetryDisposition.DO_NOT_RETRY:
            return "do-not-retry"
        case _ as unreachable:
            assert_never(unreachable)


UNCONFIRMED_PUBLICATION_RECOVERY = (
    "Call evidence_read to check whether this exact artifact was accepted. Do not replay the uncertain write."
)


def publication_evidence_read(
    project_root: str, work_root: str, identity: PreparedArtifactIdentity
) -> contracts.EvidenceReadInvocation:
    source = contracts.EvidenceReadPublicationSource(identity.selector, identity.content_sha256, identity.size_bytes)
    request = contracts.EvidenceReadArtifactStart(project_root, work_root, source, "host-profile")
    return contracts.EvidenceReadInvocation(contracts.EvidenceReadEnvelope(request))


def brief_acceptance_failure[
    Unchanged: contracts._InfrastructureUnchangedFailure,
    Unconfirmed: contracts._ArtifactAcceptanceUnconfirmed,
](
    failure: ArtifactAcceptanceFailure,
    schema: str,
    unchanged_result: type[Unchanged],
    unconfirmed_result: type[Unconfirmed],
    recovery: str,
) -> Unchanged | Unconfirmed:
    """Project a brief's single SQLite acceptance transaction."""
    if isinstance(failure.details, UnconfirmedWriteDetails):
        return unconfirmed_result(
            schema,
            "write-outcome-unconfirmed",
            "ARTIFACT_ACCEPTANCE_FAILED",
            str(failure.cause),
            None,
            "unconfirmed",
            "do-not-retry",
            (),
            (),
            (),
            failure.identity.selector,
            recovery,
        )
    return brief_acceptance_unchanged(failure, schema, unchanged_result)


def brief_acceptance_unchanged[Unchanged: contracts._InfrastructureUnchangedFailure](
    failure: ArtifactAcceptanceFailure, schema: str, unchanged_result: type[Unchanged]
) -> Unchanged:
    retry = failure.details.retry
    return unchanged_result(
        schema,
        "infrastructure-failure",
        "ARTIFACT_ACCEPTANCE_FAILED",
        str(failure.cause),
        False,
        "unchanged",
        publication_retry(retry),
        (),
        (),
        (),
        failure.identity.selector,
        RETRY_PUBLICATION
        if retry == RetryDisposition.RETRY_SAME_INPUT
        else "Inspect the named SQLite acceptance failure before continuing.",
    )


def _refresh_published_ledger(
    durable: DurableRoots,
    store: GeneratedViewReader,
    details: FailureDetails | PublishedFailureDetails | UnpublishedFailureDetails | None,
    now: datetime,
) -> ViewWarning | None:
    """Refresh an earlier confirmed ledger commit even when later publication failed."""
    match details:
        case PublishedFailureDetails() if ChangedSurface.LEDGER in details.changed_surfaces:
            return _refresh_affected_views(
                durable, store, AffectedViews((), (), (), details.aggregate_scope, frozenset()), now
            ).warning
        case PublishedFailureDetails() | UnpublishedFailureDetails() | FailureDetails() | None:
            # Only a publication that changed durable surfaces can have committed the ledger.
            return None
        case _ as unreachable:
            assert_never(unreachable)


def _review_evidence_reference(reference: stored_state.EvidenceArtifactReference) -> contracts.ReviewEvidenceReference:
    return contracts.ReviewEvidenceReference(
        int(reference.artifact_ref_id),
        "evidence",
        reference.key,
        reference.revision,
        reference.selector,
        reference.content_sha256,
        reference.size_bytes,
        reference.accepted_revision,
    )


def _require_initialized_durable(shared_repository: Path, work_root: Path) -> DurableRoots:
    durable = resolve_durable_roots(shared_repository, work_root)
    if not durable.database_path.is_file():
        default_work_root = resolve_durable_roots(shared_repository).work_root
        raise ValueError(
            f"Pinboard work state is unavailable at {durable.work_root}; use the exact initialized work root. "
            f"The default for this repository is {default_work_root}."
        )
    return durable
