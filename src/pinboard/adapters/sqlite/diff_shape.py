"""SQLite reads for correction-return counts and diff-shape submission windows."""

import sqlite3
from collections.abc import Callable

import msgspec

from pinboard.adapters.sqlite import state as sqlite_state
from pinboard.adapters.sqlite.amendments import REVIEW_BASIS_PREDICATE_SQL
from pinboard.adapters.sqlite.artifacts import read_artifact_reference_by_id
from pinboard.adapters.sqlite.database import decode_row
from pinboard.adapters.sqlite.errors import StorageError, StorageErrorCode
from pinboard.adapters.sqlite.models import HistoryIdRow, ItemIdRow
from pinboard.application import ports, query_models, stored_state
from pinboard.domain import decision_models
from pinboard.domain.identifiers import AttemptId, HistoryId, WorkItemId

PRIOR_SUBMISSION_LIMIT = 5
SNAPSHOT_SUBMISSION_PREDICATE_SQL = "action_kind IN ('submit-review', 'refresh-base')"


class _CorrectionReturnCountRow(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    correction_return_count: int


def read_attempt_item_id(connection: sqlite3.Connection, attempt_id: AttemptId) -> WorkItemId | None:
    row = connection.execute("SELECT item_id FROM attempts WHERE attempt_id = ?", (attempt_id,)).fetchone()
    return None if row is None else decode_row(row, ItemIdRow).item_id


def count_correction_returns(connection: sqlite3.Connection, attempt_id: AttemptId) -> int:
    row = connection.execute(
        f"""
        SELECT COUNT(*) AS correction_return_count
        FROM transition_history INDEXED BY review_basis_history_by_subject
        WHERE subject_id = ? AND (action_kind = 'resume') = 0 AND action_kind = 'return-for-correction'
          AND {REVIEW_BASIS_PREDICATE_SQL}
        """,
        (attempt_id,),
    ).fetchone()
    return decode_row(row, _CorrectionReturnCountRow).correction_return_count


def read_historical_submission(
    connection: sqlite3.Connection, attempt_id: AttemptId, item_id: WorkItemId, history_id: HistoryId
) -> query_models.HistoricalCandidateSnapshotFacts | None:
    submission = sqlite_state.read_history_receipt(connection, history_id)
    if submission is None or submission.artifact_ref_id is None:
        return None
    reference = read_artifact_reference_by_id(connection, submission.artifact_ref_id)
    if reference is None:
        return None
    return query_models.HistoricalCandidateSnapshotFacts(attempt_id, item_id, submission, reference)


def read_returned_candidate_snapshot(
    connection: sqlite3.Connection,
    attempt_id: AttemptId,
    item_id: WorkItemId,
    correction_receipt: stored_state.StoredTransitionReceipt,
) -> query_models.HistoricalCandidateSnapshotFacts | None:
    # shortcut: v7 walks intervening revision-index entries; revisit when focused recovery is noticeably slow.
    submission_row = connection.execute(
        f"""SELECT history_id FROM transition_history
           WHERE subject_id = ? AND {SNAPSHOT_SUBMISSION_PREDICATE_SQL} AND project_revision < ?
           ORDER BY project_revision DESC LIMIT 1""",
        (attempt_id, correction_receipt.project_revision),
    ).fetchone()
    if submission_row is None:
        return None
    return read_historical_submission(
        connection, attempt_id, item_id, decode_row(submission_row, HistoryIdRow).history_id
    )


def _read_correction_receipts(
    connection: sqlite3.Connection,
    attempt_id: AttemptId,
    before_history_id: HistoryId | None,
    limit: int,
) -> tuple[stored_state.StoredTransitionReceipt, ...]:
    cutoff = "" if before_history_id is None else "AND history_id < ?"
    parameters = (attempt_id, limit) if before_history_id is None else (attempt_id, before_history_id, limit)
    rows = connection.execute(
        f"""
        SELECT history_id FROM transition_history INDEXED BY review_basis_history_by_subject
        WHERE subject_id = ? AND (action_kind = 'resume') = 0 {cutoff}
          AND action_kind = 'return-for-correction'
          AND {REVIEW_BASIS_PREDICATE_SQL}
        ORDER BY history_id DESC LIMIT ?
        """,
        parameters,
    ).fetchall()
    return tuple(
        receipt
        for row in rows
        if (receipt := sqlite_state.read_history_receipt(connection, decode_row(row, HistoryIdRow).history_id))
        is not None
    )


def read_review_submission_window(
    connection: sqlite3.Connection,
    attempt_id: AttemptId,
    item_id: WorkItemId,
    before: stored_state.StoredTransitionReceipt,
    limit: int,
) -> tuple[query_models.HistoricalCandidateSnapshotFacts, ...] | None:
    newest_first = connection.execute(
        f"""
        SELECT history_id FROM transition_history INDEXED BY review_basis_history_by_subject
        WHERE subject_id = ? AND (action_kind = 'resume') = 0 AND history_id < ?
          AND {SNAPSHOT_SUBMISSION_PREDICATE_SQL} AND {REVIEW_BASIS_PREDICATE_SQL}
        ORDER BY history_id DESC LIMIT ?
        """,
        (attempt_id, before.history_id, limit),
    ).fetchall()
    if not newest_first:
        return None
    selected: list[query_models.HistoricalCandidateSnapshotFacts] = []
    try:
        for row in reversed(newest_first):
            history_id = decode_row(row, HistoryIdRow).history_id
            facts = read_historical_submission(connection, attempt_id, item_id, history_id)
            if facts is None:
                return None
            selected.append(facts)
    except StorageError as error:
        if error.code == StorageErrorCode.INVALID_STATE:
            return None
        raise
    return tuple(selected)


def read_diff_shape_context_facts(
    connection: sqlite3.Connection,
    attempt_id: AttemptId,
    correction_history_id: HistoryId,
) -> ports.DiffShapeContextFacts | None:
    item_id = read_attempt_item_id(connection, attempt_id)
    if item_id is None:
        return None
    correction_return_count = count_correction_returns(connection, attempt_id)
    correction_receipt = sqlite_state.read_history_receipt(connection, correction_history_id)
    if (
        correction_receipt is None
        or str(correction_receipt.subject_id) != str(attempt_id)
        or correction_receipt.action_kind != decision_models.ActionKind.RETURN_FOR_CORRECTION
    ):
        return ports.DiffShapeContextFacts(None, None, None, correction_return_count)
    candidate = read_returned_candidate_snapshot(connection, attempt_id, item_id, correction_receipt)
    if candidate is None:
        return ports.DiffShapeContextFacts(None, None, None, correction_return_count)
    prior_submissions = read_review_submission_window(
        connection, attempt_id, item_id, candidate.receipt, PRIOR_SUBMISSION_LIMIT
    )
    prior_returns = _read_correction_receipts(connection, attempt_id, correction_receipt.history_id, 1)
    prior_return = prior_returns[0] if prior_returns else None
    returned = (
        read_returned_candidate_snapshot(connection, attempt_id, item_id, prior_return)
        if prior_return is not None and prior_return.project_revision < candidate.receipt.project_revision
        else None
    )
    return ports.DiffShapeContextFacts(candidate, prior_submissions, returned, correction_return_count)


def read_proposed_correction_return(
    connection: sqlite3.Connection,
    attempt_id: AttemptId,
    read_candidate_snapshot: Callable[
        [sqlite3.Connection, AttemptId], query_models.CandidateSnapshotContextFacts | None
    ],
) -> ports.ProposedCorrectionReturnFacts | None:
    item_id = read_attempt_item_id(connection, attempt_id)
    if item_id is None:
        return None
    correction_return_count = count_correction_returns(connection, attempt_id)
    try:
        candidate = read_candidate_snapshot(connection, attempt_id)
    except StorageError as error:
        if error.code != StorageErrorCode.INVALID_STATE:
            raise
        candidate = None
    recent = _read_correction_receipts(connection, attempt_id, None, 2)
    returned_rounds = tuple(
        ports.ReturnedRoundFacts(
            receipt,
            read_returned_candidate_snapshot(connection, attempt_id, item_id, receipt)
            if candidate is not None and receipt.project_revision < candidate.receipt.project_revision
            else None,
        )
        for receipt in recent
    )
    prior_submissions = (
        None
        if candidate is None
        else read_review_submission_window(connection, attempt_id, item_id, candidate.receipt, PRIOR_SUBMISSION_LIMIT)
    )
    returned = returned_rounds[0].snapshot if returned_rounds else None
    return ports.ProposedCorrectionReturnFacts(
        ports.DiffShapeContextFacts(candidate, prior_submissions, returned, correction_return_count), returned_rounds
    )
