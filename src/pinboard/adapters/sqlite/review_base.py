"""Read the base reconciliation relevant to an exact protected submission."""

import sqlite3
from typing import assert_never

import msgspec

from pinboard.adapters.sqlite import state
from pinboard.adapters.sqlite.amendments import REVIEW_BASIS_PREDICATE_SQL
from pinboard.adapters.sqlite.database import decode_row
from pinboard.adapters.sqlite.diff_shape import SNAPSHOT_SUBMISSION_PREDICATE_SQL
from pinboard.adapters.sqlite.errors import StorageError, StorageErrorCode
from pinboard.application import base_advances, decision_batches
from pinboard.domain import decision_models, work_models
from pinboard.domain.identifiers import ArtifactRefId, AttemptId, HistoryId, WorkItemId


class _BaseHistoryRow(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    history_id: HistoryId
    project_revision: int
    action_kind: decision_models.ActionKind
    input_schema: str
    input_json: str


class _BindingAnchor(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    item_id: WorkItemId
    project_revision: int


class _ResumeHistoryRow(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    history_id: HistoryId


class _RebindEvidenceRow(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    artifact_ref_id: ArtifactRefId | None


def read_current_rebind_evidence(
    connection: sqlite3.Connection, attempt_id: AttemptId, subject_revision: int
) -> ArtifactRefId | None:
    row = connection.execute(
        f"""
        SELECT artifact_ref_id
        FROM transition_history INDEXED BY review_basis_history_by_subject
        WHERE subject_id = ? AND (action_kind = 'resume') = 0 AND project_revision <= ?
          AND action_kind IN ('rebind-attempt', 'refresh-base') AND {REVIEW_BASIS_PREDICATE_SQL}
        ORDER BY history_id DESC LIMIT 1
        """,
        (attempt_id, subject_revision),
    ).fetchone()
    return None if row is None else decode_row(row, _RebindEvidenceRow).artifact_ref_id


type _RebindReceipt = base_advances.RebindReceipt | base_advances.EarlyRebindReceipt
type _BaseReceipt = _RebindReceipt | base_advances.RefreshBaseReceipt


def _decode_base_receipt(event: _BaseHistoryRow) -> _BaseReceipt | None:
    schema = event.input_schema
    if (
        schema in {base_advances.REBIND_RECEIPT_SCHEMA, base_advances.EARLY_REBIND_RECEIPT_SCHEMA}
        and event.action_kind != decision_models.ActionKind.REBIND_ATTEMPT
    ) or (
        schema == base_advances.REFRESH_RECEIPT_SCHEMA and event.action_kind != decision_models.ActionKind.REFRESH_BASE
    ):
        raise StorageError(
            StorageErrorCode.INVALID_STATE,
            f"Base reconciliation history {event.history_id} records a different action.",
        )
    payload = work_models.CanonicalJson(event.input_json.encode())
    try:
        if schema == base_advances.EARLY_REBIND_RECEIPT_SCHEMA:
            return base_advances.decode_early_rebind_receipt(payload)
        if schema == base_advances.REBIND_RECEIPT_SCHEMA:
            return base_advances.decode_rebind_receipt(payload)
        if schema == base_advances.REFRESH_RECEIPT_SCHEMA:
            return base_advances.decode_refresh_receipt(payload)
    except msgspec.DecodeError as error:
        raise StorageError(
            StorageErrorCode.INVALID_STATE,
            f"Base reconciliation history {event.history_id} has invalid typed evidence.",
        ) from error
    return None


def _receipt_accepted_commit(receipt: _BaseReceipt) -> work_models.GitCommitId | None:
    match receipt:
        case base_advances.EarlyRebindReceipt(early_continuation=early):
            return early.trusted_base_commit
        case base_advances.RebindReceipt(commit_ids=commits, accepted_base_revision=revision):
            return base_advances.full_base_commit(revision) if commits is None else commits.accepted
        case base_advances.RefreshBaseReceipt(accepted_base_revision=revision):
            return base_advances.full_base_commit(revision)
        case _ as unreachable:
            assert_never(unreachable)


def _bound_resume_brief(
    connection: sqlite3.Connection, anchor: _BindingAnchor, after_revision: int
) -> ArtifactRefId | None:
    """A revised resume can change the brief while keeping the attempt's base binding."""
    row = connection.execute(
        """
        SELECT history_id FROM transition_history
        WHERE subject_id = ? AND action_kind = 'resume' AND input_schema = 'pinboard-revised-resume/v1'
          AND project_revision > ? AND project_revision <= ?
        ORDER BY project_revision DESC LIMIT 1
        """,
        (anchor.item_id, after_revision, anchor.project_revision),
    ).fetchone()
    if row is None:
        return None
    receipt = state.read_history_receipt(connection, decode_row(row, _ResumeHistoryRow).history_id)
    if receipt is None:
        return None
    try:
        return ArtifactRefId(decision_batches.read_bound_resume(receipt).brief_artifact_ref_id)
    except ValueError as error:
        raise StorageError(
            StorageErrorCode.INVALID_STATE, "The selected base binding has an invalid resume."
        ) from error


def _read_rebind_binding(
    connection: sqlite3.Connection,
    attempt_id: AttemptId,
    brief_ref_id: ArtifactRefId,
    base_revision: str,
    snapshot_ref_id: ArtifactRefId | None,
) -> _RebindReceipt | work_models.GitCommitId | None:
    """Read the rebind in effect at the selected attempt or exact candidate snapshot."""
    if snapshot_ref_id is None:
        row = connection.execute(
            """
            SELECT item_id, subject_revision AS project_revision FROM attempts
            WHERE attempt_id = ? AND brief_artifact_ref_id = ? AND base_revision = ?
            """,
            (attempt_id, brief_ref_id, base_revision),
        ).fetchone()
    else:
        row = connection.execute(
            f"""
            SELECT a.item_id, h.project_revision FROM transition_history AS h
            JOIN attempts AS a ON a.attempt_id = h.subject_id
            JOIN artifact_refs AS s ON s.artifact_ref_id = h.artifact_ref_id AND s.accepted_revision = h.project_revision
            JOIN artifact_refs AS b ON b.artifact_ref_id = ? AND b.kind = 'brief' AND b.artifact_key = a.attempt_id
            WHERE h.subject_id = ? AND s.artifact_ref_id = ? AND b.accepted_revision <= h.project_revision
              AND {SNAPSHOT_SUBMISSION_PREDICATE_SQL}
            """,
            (brief_ref_id, attempt_id, snapshot_ref_id),
        ).fetchone()
    if row is None:
        return None
    anchor = decode_row(row, _BindingAnchor)
    event_row = connection.execute(
        f"""
        SELECT history_id, project_revision, action_kind, input_schema, input_json
        FROM transition_history INDEXED BY review_basis_history_by_subject
        WHERE subject_id = ? AND (action_kind = 'resume') = 0 AND project_revision <= ?
          AND action_kind IN ('rebind-attempt', 'refresh-base') AND {REVIEW_BASIS_PREDICATE_SQL}
        ORDER BY history_id DESC LIMIT 1
        """,
        (attempt_id, anchor.project_revision),
    ).fetchone()
    if event_row is None:
        return base_advances.full_base_commit(base_revision)
    event = decode_row(event_row, _BaseHistoryRow)
    match _decode_base_receipt(event):
        case base_advances.RefreshBaseReceipt() | None:
            return base_advances.full_base_commit(base_revision)
        case base_advances.RebindReceipt() | base_advances.EarlyRebindReceipt() as binding:
            effective_brief = (
                _bound_resume_brief(connection, anchor, event.project_revision) or binding.brief_artifact_ref_id
            )
            if binding.accepted_base_revision != base_revision or effective_brief != brief_ref_id:
                return None
            return binding
        case _ as unreachable:
            assert_never(unreachable)


def read_bound_base_commit(
    connection: sqlite3.Connection,
    attempt_id: AttemptId,
    brief_ref_id: ArtifactRefId,
    base_revision: str,
    snapshot_ref_id: ArtifactRefId | None,
) -> work_models.GitCommitId | None:
    binding = _read_rebind_binding(connection, attempt_id, brief_ref_id, base_revision, snapshot_ref_id)
    if isinstance(binding, (base_advances.RebindReceipt, base_advances.EarlyRebindReceipt)):
        return _receipt_accepted_commit(binding)
    return binding


def read_early_continuation(
    connection: sqlite3.Connection,
    attempt_id: AttemptId,
    brief_ref_id: ArtifactRefId,
    base_revision: str,
    snapshot_ref_id: ArtifactRefId | None,
) -> work_models.ObservedEarlyContinuation | None:
    binding = _read_rebind_binding(connection, attempt_id, brief_ref_id, base_revision, snapshot_ref_id)
    return binding.early_continuation if isinstance(binding, base_advances.EarlyRebindReceipt) else None


def read_review_base_context(
    connection: sqlite3.Connection, attempt_id: AttemptId, through: HistoryId, review_base_revision: str
) -> base_advances.ReviewBaseContext | None:
    """Skip same-base rebinds and stop at an accepted review or a base change."""
    review_base_commit = base_advances.full_base_commit(review_base_revision)
    for row in connection.execute(
        f"""
        SELECT history_id, project_revision, action_kind, input_schema, input_json
        FROM transition_history INDEXED BY review_basis_history_by_subject
        WHERE subject_id = ? AND (action_kind = 'resume') = 0 AND history_id <= ?
          AND action_kind IN ('rebind-attempt', 'refresh-base', 'accept-review-and-continue', 'accept-checkpoint')
          AND {REVIEW_BASIS_PREDICATE_SQL}
        ORDER BY history_id DESC
        """,
        (attempt_id, through),
    ):
        event = decode_row(row, _BaseHistoryRow)
        if event.action_kind in {
            decision_models.ActionKind.ACCEPT_REVIEW_AND_CONTINUE,
            decision_models.ActionKind.ACCEPT_CHECKPOINT,
        }:
            return None
        source = "rebind-attempt" if event.action_kind == decision_models.ActionKind.REBIND_ATTEMPT else "refresh-base"
        historical = base_advances.HistoricalBaseReconciliation(source, event.history_id)
        receipt = _decode_base_receipt(event)
        if receipt is None:
            return historical
        accepted_commit = _receipt_accepted_commit(receipt)
        matches_review_base = (
            accepted_commit == review_base_commit
            if accepted_commit is not None and review_base_commit is not None
            else receipt.accepted_base_revision == review_base_revision
        )
        if not matches_review_base:
            return historical
        if isinstance(receipt, base_advances.RefreshBaseReceipt):
            return base_advances.refresh_base_advance(receipt) or historical
        if isinstance(receipt, base_advances.EarlyRebindReceipt):
            review_base_commit = receipt.early_continuation.trusted_base_commit
            continue
        match base_advances.classify_rebind_base(receipt):
            case base_advances.BaseAdvance() as advance:
                return advance
            case base_advances.SameRebindBase(commit_id=commit_id):
                review_base_commit = commit_id
                review_base_revision = receipt.previous_base_revision
            case base_advances.UncertainRebindBase():
                return historical
            case _ as unreachable:
                assert_never(unreachable)
    return None
