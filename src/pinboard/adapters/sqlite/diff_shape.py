"""SQLite reads for the current checkpoint's correction returns and diff-shape submission windows."""

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from typing import Final

import msgspec

from pinboard.adapters.sqlite import state as sqlite_state
from pinboard.adapters.sqlite.amendments import REVIEW_BASIS_PREDICATE_SQL
from pinboard.adapters.sqlite.artifacts import decode_reference_rows, read_artifact_reference_by_id
from pinboard.adapters.sqlite.database import decode_row
from pinboard.adapters.sqlite.errors import StorageError, StorageErrorCode
from pinboard.adapters.sqlite.lifecycle import (
    TRANSITION_RECEIPT_COLUMNS_SQL,
    TransitionHistoryRow,
    stored_receipt_from_row,
)
from pinboard.adapters.sqlite.models import HistoryActionRow, HistoryIdRow, ItemIdRow
from pinboard.application import candidate_snapshots, ports, query_models, stored_state
from pinboard.domain import decision_models
from pinboard.domain.identifiers import AttemptId, HistoryId, WorkItemId

PRIOR_SUBMISSION_LIMIT = 5
SQLITE_MAX_ROWID: Final = 2**63 - 1
SNAPSHOT_SUBMISSION_PREDICATE_SQL: Final = (
    f"action_kind IN ({', '.join(f"'{kind.value}'" for kind in candidate_snapshots.SNAPSHOT_SUBMISSION_KINDS)})"
)


class _CorrectionReturnCountRow(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    correction_return_count: int


def read_attempt_item_id(connection: sqlite3.Connection, attempt_id: AttemptId) -> WorkItemId | None:
    row = connection.execute("SELECT item_id FROM attempts WHERE attempt_id = ?", (attempt_id,)).fetchone()
    return None if row is None else decode_row(row, ItemIdRow).item_id


@dataclass(frozen=True, slots=True)
class _ReturnWindow:
    """The review events of one checkpoint: after its opening acceptance and before the examined receipt.

    ``after`` is None when no acceptance opened the checkpoint. ``before`` is None when the window ends now.
    """

    after: HistoryId | None
    before: HistoryId | None

    def sql_bounds(self) -> tuple[int, int]:
        return (0 if self.after is None else self.after, SQLITE_MAX_ROWID if self.before is None else self.before)


def _read_return_window(
    connection: sqlite3.Connection, attempt_id: AttemptId, before: HistoryId | None
) -> _ReturnWindow:
    """Open the window at the latest acceptance that proves its submission was favorably reviewed."""

    acceptances = connection.execute(
        f"""
        SELECT history_id, action_kind FROM transition_history INDEXED BY review_basis_history_by_subject
        WHERE subject_id = ? AND (action_kind = 'resume') = 0 AND history_id < ?
          AND action_kind IN ('accept-checkpoint', 'accept-review-and-continue')
          AND {REVIEW_BASIS_PREDICATE_SQL}
        ORDER BY history_id DESC
        """,
        (attempt_id, _ReturnWindow(None, before).sql_bounds()[1]),
    )
    for row in acceptances:
        acceptance = decode_row(row, HistoryActionRow)
        # Checkpoint acceptance verifies ready review itself; a plain continuation needs the recorded review.
        if acceptance.action_kind == decision_models.ActionKind.ACCEPT_CHECKPOINT or _continuation_had_ready_review(
            connection, attempt_id, acceptance.history_id
        ):
            return _ReturnWindow(acceptance.history_id, before)
    return _ReturnWindow(None, before)


def _continuation_had_ready_review(
    connection: sqlite3.Connection, attempt_id: AttemptId, acceptance_id: HistoryId
) -> bool:
    """Find the ready review recorded for the exact submission that a plain continuation accepted."""

    acceptance = sqlite_state.read_history_receipt(connection, acceptance_id)
    if acceptance is None:
        return False
    submission_row = connection.execute(
        f"""
        SELECT history_id FROM transition_history INDEXED BY review_basis_history_by_subject
        WHERE subject_id = ? AND (action_kind = 'resume') = 0 AND history_id < ? AND {REVIEW_BASIS_PREDICATE_SQL}
        ORDER BY history_id DESC LIMIT 1
        """,
        (attempt_id, acceptance_id),
    ).fetchone()
    if submission_row is None:
        return False
    submission = sqlite_state.read_history_receipt(connection, decode_row(submission_row, HistoryIdRow).history_id)
    return (
        submission is not None
        and submission.action_kind in candidate_snapshots.SNAPSHOT_SUBMISSION_KINDS
        and read_recorded_ready_review(connection, attempt_id, submission, acceptance) is not None
    )


def read_recorded_ready_review(
    connection: sqlite3.Connection,
    attempt_id: AttemptId,
    submission: stored_state.StoredTransitionReceipt,
    acceptance: stored_state.StoredTransitionReceipt,
) -> stored_state.ArtifactReference | None:
    """Read the ready candidate review recorded while the accepted submission was protected."""

    row = connection.execute(
        """
        SELECT artifact_ref_id, artifact_key AS key, artifact_revision AS revision, kind,
               relative_path AS selector, content_sha256, size_bytes, accepted_revision, created_at
        FROM artifact_ownership INDEXED BY artifact_ownership_by_attempt
        JOIN artifact_refs USING (artifact_ref_id)
        WHERE attempt_id = ? AND artifact_refs.kind = 'evidence'
          AND artifact_key GLOB 'candidate-review-*' AND accepted_revision > ? AND accepted_revision < ?
        ORDER BY artifact_ref_id DESC LIMIT 1
        """,
        (attempt_id, submission.project_revision, acceptance.project_revision),
    ).fetchone()
    return None if row is None else decode_reference_rows(connection, [row])[0]


def count_correction_returns(connection: sqlite3.Connection, attempt_id: AttemptId) -> int:
    """Count the correction returns recorded in the attempt's current checkpoint."""

    return _count_returns(connection, attempt_id, _read_return_window(connection, attempt_id, None))


def _count_returns(connection: sqlite3.Connection, attempt_id: AttemptId, window: _ReturnWindow) -> int:
    row = connection.execute(
        f"""
        SELECT COUNT(*) AS correction_return_count
        FROM transition_history INDEXED BY review_basis_history_by_subject
        WHERE subject_id = ? AND (action_kind = 'resume') = 0 AND history_id > ? AND history_id < ?
          AND action_kind = 'return-for-correction'
          AND {REVIEW_BASIS_PREDICATE_SQL}
        """,
        (attempt_id, *window.sql_bounds()),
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
    window: _ReturnWindow,
    limit: int | None,
) -> tuple[stored_state.StoredTransitionReceipt, ...]:
    rows = connection.execute(
        f"""
        SELECT {TRANSITION_RECEIPT_COLUMNS_SQL}
        FROM transition_history INDEXED BY review_basis_history_by_subject
        WHERE subject_id = ? AND (action_kind = 'resume') = 0 AND history_id > ? AND history_id < ?
          AND action_kind = 'return-for-correction'
          AND {REVIEW_BASIS_PREDICATE_SQL}
        ORDER BY history_id DESC LIMIT ?
        """,
        (attempt_id, *window.sql_bounds(), -1 if limit is None else limit),
    )
    return tuple(stored_receipt_from_row(decode_row(row, TransitionHistoryRow)) for row in rows)


def read_review_submission_window(
    connection: sqlite3.Connection,
    attempt_id: AttemptId,
    item_id: WorkItemId,
    before: stored_state.StoredTransitionReceipt,
    limit: int,
) -> tuple[query_models.HistoricalCandidateSnapshotFacts, ...] | None:
    """Read earlier submissions from the checkpoint that contains the examined receipt."""

    newest_first = connection.execute(
        f"""
        SELECT history_id FROM transition_history INDEXED BY review_basis_history_by_subject
        WHERE subject_id = ? AND (action_kind = 'resume') = 0 AND history_id > ? AND history_id < ?
          AND {SNAPSHOT_SUBMISSION_PREDICATE_SQL} AND {REVIEW_BASIS_PREDICATE_SQL}
        ORDER BY history_id DESC LIMIT ?
        """,
        (attempt_id, *_read_return_window(connection, attempt_id, before.history_id).sql_bounds(), limit),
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
    correction_receipt = sqlite_state.read_history_receipt(connection, correction_history_id)
    if (
        correction_receipt is None
        or str(correction_receipt.subject_id) != str(attempt_id)
        or correction_receipt.action_kind != decision_models.ActionKind.RETURN_FOR_CORRECTION
    ):
        return ports.DiffShapeContextFacts(None, None, None, count_correction_returns(connection, attempt_id))
    window = _read_return_window(connection, attempt_id, correction_receipt.history_id)
    # The window ends before the selected return, which is itself the next return of that checkpoint.
    correction_return_count = _count_returns(connection, attempt_id, window) + 1
    candidate = read_returned_candidate_snapshot(connection, attempt_id, item_id, correction_receipt)
    if candidate is None:
        return ports.DiffShapeContextFacts(None, None, None, correction_return_count)
    prior_submissions = read_review_submission_window(
        connection, attempt_id, item_id, candidate.receipt, PRIOR_SUBMISSION_LIMIT
    )
    prior_returns = _read_correction_receipts(connection, attempt_id, window, 1)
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
    window = _read_return_window(connection, attempt_id, None)
    try:
        candidate = read_candidate_snapshot(connection, attempt_id)
    except StorageError as error:
        if error.code != StorageErrorCode.INVALID_STATE:
            raise
        candidate = None
    receipts = _read_correction_receipts(connection, attempt_id, window, None)
    returned_rounds = tuple(
        ports.ReturnedRoundFacts(
            receipt,
            read_returned_candidate_snapshot(connection, attempt_id, item_id, receipt)
            if index < 2 and candidate is not None and receipt.project_revision < candidate.receipt.project_revision
            else None,
        )
        for index, receipt in enumerate(receipts)
    )
    prior_submissions = (
        None
        if candidate is None
        else read_review_submission_window(connection, attempt_id, item_id, candidate.receipt, PRIOR_SUBMISSION_LIMIT)
    )
    returned = returned_rounds[0].snapshot if returned_rounds else None
    return ports.ProposedCorrectionReturnFacts(
        ports.DiffShapeContextFacts(candidate, prior_submissions, returned, len(receipts)),
        returned_rounds,
    )
