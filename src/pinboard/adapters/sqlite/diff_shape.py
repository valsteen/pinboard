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


def read_latest_correction_receipt(
    connection: sqlite3.Connection,
    attempt_id: AttemptId,
    before_history_id: HistoryId,
) -> stored_state.StoredTransitionReceipt | None:
    row = connection.execute(
        f"""
        SELECT history_id FROM transition_history INDEXED BY review_basis_history_by_subject
        WHERE subject_id = ? AND (action_kind = 'resume') = 0 AND history_id < ?
          AND action_kind = 'return-for-correction'
          AND {REVIEW_BASIS_PREDICATE_SQL}
        ORDER BY history_id DESC LIMIT 1
        """,
        (attempt_id, before_history_id),
    ).fetchone()
    if row is None:
        return None
    return sqlite_state.read_history_receipt(connection, decode_row(row, HistoryIdRow).history_id)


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
    correction_history_id: HistoryId | None,
    read_candidate_snapshot: Callable[
        [sqlite3.Connection, AttemptId], query_models.CandidateSnapshotContextFacts | None
    ],
) -> ports.DiffShapeContextFacts | None:
    row = connection.execute("SELECT item_id FROM attempts WHERE attempt_id = ?", (attempt_id,)).fetchone()
    if row is None:
        return None
    item_id = decode_row(row, ItemIdRow).item_id
    correction_return_count = count_correction_returns(connection, attempt_id)
    candidate_snapshot: (
        query_models.CandidateSnapshotContextFacts | query_models.HistoricalCandidateSnapshotFacts | None
    )
    prior_submission_snapshots: tuple[query_models.HistoricalCandidateSnapshotFacts, ...] | None = None
    returned_candidate_snapshot: query_models.HistoricalCandidateSnapshotFacts | None = None
    if correction_history_id is not None:
        correction_receipt = sqlite_state.read_history_receipt(connection, correction_history_id)
        if (
            correction_receipt is not None
            and str(correction_receipt.subject_id) == str(attempt_id)
            and correction_receipt.action_kind == decision_models.ActionKind.RETURN_FOR_CORRECTION
        ):
            candidate_snapshot = read_returned_candidate_snapshot(connection, attempt_id, item_id, correction_receipt)
            if candidate_snapshot is not None:
                prior_submission_snapshots = read_review_submission_window(
                    connection, attempt_id, item_id, candidate_snapshot.receipt, PRIOR_SUBMISSION_LIMIT
                )
                prior_return = read_latest_correction_receipt(connection, attempt_id, correction_receipt.history_id)
                if (
                    prior_return is not None
                    and prior_return.project_revision < candidate_snapshot.receipt.project_revision
                ):
                    returned_candidate_snapshot = read_returned_candidate_snapshot(
                        connection, attempt_id, item_id, prior_return
                    )
        else:
            candidate_snapshot = None
    else:
        try:
            candidate_snapshot = read_candidate_snapshot(connection, attempt_id)
        except StorageError as error:
            if error.code != StorageErrorCode.INVALID_STATE:
                raise
            candidate_snapshot = None
        if candidate_snapshot is not None:
            prior_submission_snapshots = read_review_submission_window(
                connection, attempt_id, item_id, candidate_snapshot.receipt, PRIOR_SUBMISSION_LIMIT
            )
            latest_return = read_latest_correction_receipt(
                connection, attempt_id, candidate_snapshot.receipt.history_id
            )
            if (
                latest_return is not None
                and latest_return.project_revision < candidate_snapshot.receipt.project_revision
            ):
                returned_candidate_snapshot = read_returned_candidate_snapshot(
                    connection, attempt_id, item_id, latest_return
                )
    return ports.DiffShapeContextFacts(
        candidate_snapshot,
        prior_submission_snapshots,
        returned_candidate_snapshot,
        correction_return_count,
    )
