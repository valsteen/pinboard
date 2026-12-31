"""Compose initialization and read-only integrity validation.

Initialization may publish SQLite state and rebuild generated views from exact
projection facts. Validation reads one complete SQLite snapshot, verifies accepted
artifacts, and only classifies replaceable view drift; it never repairs state.

Initialization propagates a storage invariant violation as corrupt storage, and an infrastructure error before any
initialization effect changed nothing and propagates; after an effect it returns
`InitializationAfterCommittedEffects`.
"""

from collections.abc import Mapping
from datetime import UTC, datetime
from itertools import chain
from pathlib import Path

import msgspec

from pinboard.adapters.artifact_repository import SnapshotArtifactReader
from pinboard.adapters.files.artifact_projections import prune_stale_projections
from pinboard.adapters.files.errors import ArtifactError, FileIOError, ViewRefreshErrorCode
from pinboard.adapters.files.file_io import DurableRoots, ensure_directory_chain
from pinboard.adapters.files.root import ensure_git_exclude
from pinboard.adapters.files.views import ViewInputs, derive_expected_view_bytes, rebuild_facts
from pinboard.adapters.generated_views import ComposedBoardReader, archive_attempt_views, materialize_current_briefs
from pinboard.adapters.sqlite.database import initialize_database, open_database, reconcile_database_publication
from pinboard.adapters.sqlite.errors import StorageError
from pinboard.adapters.sqlite.models import InitReceipt, OpenMode
from pinboard.application import (
    base_advances,
    cancellation,
    candidate_snapshots,
    close_compatibility,
    design_notes,
    history_archives,
    hotspot_map,
    lifecycle_packages,
    ports,
    queries,
    query_models,
    stored_state,
    work_brief_models,
    work_brief_views,
    work_briefs,
)
from pinboard.application.artifacts import ArtifactPayloadFailure, VerifiedArtifactContents
from pinboard.cli.errors import (
    CliEffectFailure,
    InitializationAfterCommittedEffects,
    ViewRefreshFailure,
)
from pinboard.cli.work_state_models import Diagnostic, Severity, ValidationDiagnosticCode, ValidationReport
from pinboard.domain import decision_models, work_models
from pinboard.domain.identifiers import ArtifactRefId, AttemptId


def initialize_work_state(
    shared_repository_root: Path,
    roots: DurableRoots,
    *,
    default_work_root: bool,
    store: ports.GeneratedViewSetReader,
    now: datetime | None = None,
) -> work_brief_models.BriefEvidenceResult[InitReceipt | InitializationAfterCommittedEffects] | ViewRefreshFailure:
    git_exclude_path = ensure_git_exclude(shared_repository_root) if default_work_root else None
    database_path: Path | None = None
    try:
        database_already_exists = roots.database_path.exists()
        operation_time = now or datetime.now(UTC)
        if database_already_exists:
            open_database(roots.database_path, OpenMode.READ_ONLY).close()
            reconcile_database_publication(roots.database_path)
            ensure_directory_chain(roots)
        else:
            initialize_database(roots, operation_time)
            database_path = roots.database_path

        def load() -> work_brief_models.BriefEvidenceResult[ViewInputs]:
            prune_stale_projections(
                roots.work_root, store.read_available_artifact_digests(), store.read_available_sibling_digests
            )
            snapshot = store.read_all_generated_view_snapshot(operation_time)
            artifacts = SnapshotArtifactReader.from_references(snapshot.references, snapshot.payloads.available)
            briefs = work_brief_views.build_selected_attempt_brief_views(snapshot.facts.attempts, artifacts)
            if isinstance(briefs, work_brief_models.WorkBriefFailure):
                return briefs
            archived = archive_attempt_views(snapshot, briefs)
            if isinstance(archived, (work_brief_models.WorkBriefFailure, work_brief_models.ReviewEvidenceFailure)):
                return archived
            materialize_current_briefs(roots, snapshot)
            return ViewInputs(snapshot.facts, archived, snapshot.payloads)

        rebuild_result = rebuild_facts(load, roots.work_root, ComposedBoardReader(roots, store), operation_time)
        if isinstance(rebuild_result, (work_brief_models.WorkBriefFailure, work_brief_models.ReviewEvidenceFailure)):
            return (
                rebuild_result
                if git_exclude_path is None and database_path is None
                else InitializationAfterCommittedEffects(git_exclude_path, database_path, rebuild_result)
            )
        if rebuild_result.warning is not None:
            failure: ViewRefreshFailure = CliEffectFailure(
                ViewRefreshErrorCode.VIEW_REFRESH_FAILED,
                f"{rebuild_result.warning.message} {rebuild_result.warning.repair}",
            )
            return (
                failure
                if git_exclude_path is None and database_path is None
                else InitializationAfterCommittedEffects(git_exclude_path, database_path, failure)
            )
    except (StorageError, ArtifactError, FileIOError) as error:
        if isinstance(error, StorageError) and error.invariant_violation:
            raise
        if git_exclude_path is None and database_path is None:
            raise
        return InitializationAfterCommittedEffects(git_exclude_path, database_path, error)
    return InitReceipt(
        roots.work_root,
        roots.database_path,
        rebuild_result.database_revision,
        database_already_exists,
    )


def _error_diagnostic(code: str, path: Path, message: str, hint: str | None = None) -> Diagnostic:
    return Diagnostic(code=code, severity=Severity.ERROR, path=path, message=message, hint=hint)


def read_state_for_validation(
    database_path: Path, store: ports.ValidatedStateReader
) -> tuple[stored_state.StoredWorkState, VerifiedArtifactContents | ArtifactPayloadFailure] | ValidationReport:
    """Read and verify the authoritative SQLite data in a single snapshot."""

    try:
        return store.read_validation_snapshot()
    except (ArtifactError, StorageError) as error:
        return ValidationReport((_error_diagnostic(error.code.value, database_path, str(error)),))


def _close_decision_failure(receipt: stored_state.StoredTransitionReceipt) -> str | None:
    """Strictly decode one close receipt's stored decision input; retained decision/v1 closes carry none.

    Stored pinboard-close-decision/v1 inputs keep the released outcome vocabulary, including dropped.
    """

    match receipt.input_schema:
        case "decision/v1":
            if bytes(receipt.input_payload) != b"{}":
                return f"Close history {int(receipt.history_id)} has a retained decision/v1 input that is not empty."
            return None
        case "pinboard-close-decision/v1":
            try:
                value = msgspec.json.decode(
                    bytes(receipt.input_payload), type=close_compatibility.StoredCloseDecisionInput
                )
            except (msgspec.DecodeError, ValueError) as error:
                return f"Close history {int(receipt.history_id)} has an invalid close decision: {error}"
            if msgspec.json.encode(value, order="sorted") != bytes(receipt.input_payload):
                return f"Close history {int(receipt.history_id)} has a noncanonical close decision."
            return None
        case _:
            return f"Close history {int(receipt.history_id)} has unsupported input schema {receipt.input_schema!r}."


def _rebind_receipt_failure(
    receipt: stored_state.StoredTransitionReceipt,
    brief_bytes: Mapping[ArtifactRefId, bytes],
    purged: frozenset[ArtifactRefId],
) -> str | None:
    """Validate a versioned rebind against the exact replacement brief named in its receipt."""
    prefix = f"Rebind history {int(receipt.history_id)}"
    if receipt.input_schema == "decision/v1" and bytes(receipt.input_payload) == b"{}":
        return None
    try:
        match receipt.input_schema:
            case base_advances.REBIND_RECEIPT_SCHEMA:
                binding = base_advances.decode_rebind_receipt(receipt.input_payload)
            case base_advances.EARLY_REBIND_RECEIPT_SCHEMA:
                binding = base_advances.decode_early_rebind_receipt(receipt.input_payload)
            case _:
                return f"{prefix} has unsupported input schema {receipt.input_schema!r}."
    except msgspec.DecodeError as error:
        return f"{prefix} has invalid typed evidence: {error}"
    if binding.brief_artifact_ref_id in purged:
        return None
    content = brief_bytes.get(binding.brief_artifact_ref_id)
    if content is None:
        return f"{prefix} does not name verified replacement brief bytes."
    brief = work_briefs.decode_canonical_accepted_brief(content)
    if (
        isinstance(brief, work_brief_models.WorkBriefFailure)
        or brief.attempt_id != receipt.subject_id
        or brief.base_revision != binding.accepted_base_revision
        or (isinstance(binding, base_advances.EarlyRebindReceipt) and brief.branch != binding.branch)
    ):
        return f"{prefix} does not match the replacement brief's attempt, branch and base."
    return None


def _apply_attempt_history_views(
    state: stored_state.StoredWorkState,
    archive_views: Mapping[AttemptId, history_archives.HistoryArchive],
    purged: frozenset[ArtifactRefId],
    all_attempt_briefs: dict[AttemptId, bytes],
) -> None:
    item_states = {item.item_id: item.state for item in state.lifecycle.work_items}
    purged_archives = frozenset(
        owner.attempt_id
        for reference in state.artifact_references
        if reference.artifact_ref_id in purged
        for owner in history_archives.archive_memberships(reference)
    )
    for attempt in state.lifecycle.attempts:
        archive_view: work_brief_views.AttemptArchiveView
        if (verified_archive := archive_views.get(attempt.attempt_id)) is not None:
            archive_view = verified_archive
        else:
            archive_view = "purged" if attempt.attempt_id in purged_archives else "absent"
        view = work_brief_views.render_attempt_history(
            attempt, item_states[attempt.item_id], archive_view, purged, state.transition_receipts
        )
        if view is not None:
            all_attempt_briefs[attempt.attempt_id] = view


def validate_loaded_work_state(
    work_root: Path,
    state: stored_state.StoredWorkState,
    attempt_briefs: Mapping[AttemptId, bytes],
    board_history: query_models.BoardHistoryFacts,
    payloads: VerifiedArtifactContents,
    *,
    now: datetime,
) -> ValidationReport:
    """Verify accepted bytes, then classify replaceable generated-view drift against the decoded board facts."""

    diagnostics: list[Diagnostic] = []
    verified_artifacts = payloads.available
    diagnostics.extend(
        _error_diagnostic(ValidationDiagnosticCode.DESIGN_NOTE_INVALID.value, work_root / selector, message)
        for selector, message in design_notes.validate_notes(
            state.design_notes, state.artifact_references, verified_artifacts, payloads.purged
        )
    )
    all_attempt_briefs = dict(attempt_briefs)
    archived = history_archives.verify_archives(state, verified_artifacts, payloads.purged)
    if isinstance(archived, (work_brief_models.WorkBriefFailure, work_brief_models.ReviewEvidenceFailure)):
        diagnostics.append(_error_diagnostic(archived.code.value, work_root, archived.message))
        archive_views: Mapping[AttemptId, history_archives.HistoryArchive] = {}
    else:
        archive_views = archived
    try:
        candidate_snapshots.validate_candidate_snapshot_history(
            state,
            verified_artifacts,
            archive_views,
            payloads.purged,
        )
    except ValueError as error:
        diagnostics.append(
            _error_diagnostic(ValidationDiagnosticCode.CANDIDATE_SNAPSHOT_INVALID.value, work_root, str(error))
        )
    packages = lifecycle_packages.validate_checkpoint_review_packages(
        state.lifecycle,
        state.artifact_references,
        state.transition_receipts,
        verified_artifacts,
        archive_views,
        payloads.purged,
    )
    if isinstance(packages, work_brief_models.ReviewEvidenceFailure):
        diagnostics.append(_error_diagnostic(packages.code.value, work_root, packages.message))
    else:
        completion_packages = lifecycle_packages.validate_completion_review_packages(
            state.lifecycle,
            state.artifact_references,
            state.transition_receipts,
            verified_artifacts,
            packages,
            archive_views,
            payloads.purged,
        )
        if isinstance(completion_packages, work_brief_models.ReviewEvidenceFailure):
            diagnostics.append(
                _error_diagnostic(completion_packages.code.value, work_root, completion_packages.message)
            )
    diagnostics.extend(
        _error_diagnostic(ValidationDiagnosticCode.CLOSE_DECISION_INVALID.value, work_root, message)
        for receipt in state.transition_receipts
        if receipt.action_kind == decision_models.ActionKind.CLOSE
        and (message := _close_decision_failure(receipt)) is not None
    )
    diagnostics.extend(
        _error_diagnostic(ValidationDiagnosticCode.TRANSITION_RECEIPT_DAMAGED.value, work_root, message)
        for receipt in state.transition_receipts
        if receipt.action_kind == decision_models.ActionKind.CANCEL
        and (message := cancellation.receipt_failure(receipt)) is not None
    )
    brief_bytes = {
        reference.artifact_ref_id: verified_artifacts[reference.artifact_ref_id]
        for reference in state.artifact_references
        if reference.kind == work_models.ArtifactKind.BRIEF and reference.artifact_ref_id in verified_artifacts
    }
    diagnostics.extend(
        _error_diagnostic(ValidationDiagnosticCode.TRANSITION_RECEIPT_DAMAGED.value, work_root, message)
        for receipt in state.transition_receipts
        if receipt.action_kind == decision_models.ActionKind.REBIND_ATTEMPT
        and (message := _rebind_receipt_failure(receipt, brief_bytes, payloads.purged)) is not None
    )
    view_root = work_root / "views"
    _apply_attempt_history_views(state, archive_views, payloads.purged, all_attempt_briefs)
    try:
        expected_views = derive_expected_view_bytes(
            state, all_attempt_briefs, board_history, artifact_contents=payloads, now=now
        )
    except hotspot_map.DeliveryReceiptDecodeError as error:
        diagnostics.append(
            _error_diagnostic(
                ValidationDiagnosticCode.TRANSITION_RECEIPT_DAMAGED.value,
                view_root / "map.html",
                f"The map could not derive delivery chronology. {error}",
            )
        )
        return ValidationReport(tuple(diagnostics))
    diagnostics.extend(
        _error_diagnostic(
            ValidationDiagnosticCode.TRANSITION_RECEIPT_DAMAGED.value,
            view_root / "history" / f"{damaged.history_id}.md",
            queries.damaged_receipt_message(damaged),
            queries.damaged_receipt_validation_recovery(damaged),
        )
        for damaged in expected_views.damaged
    )
    for selector, expected in chain(
        expected_views.views.items(), ((value, None) for value in expected_views.absent_notes)
    ):
        path = view_root / selector
        try:
            actual_view_bytes = path.read_bytes()
        except OSError:
            actual_view_bytes = None
        if actual_view_bytes != expected:
            diagnostics.append(
                Diagnostic(
                    ValidationDiagnosticCode.VIEW_REFRESH_REQUIRED.value,
                    Severity.WARNING,
                    path,
                    "Generated view is absent or stale; SQLite remains authoritative.",
                    "Run 'pinboard views rebuild'.",
                )
            )
    return ValidationReport(tuple(diagnostics))
