"""Select the indexed accepted-and-continued submission and its ready review."""

import sqlite3

import msgspec

from pinboard.adapters.sqlite import state as sqlite_state
from pinboard.adapters.sqlite.amendments import REVIEW_BASIS_PREDICATE_SQL
from pinboard.adapters.sqlite.artifacts import decode_reference_rows, read_artifact_reference_by_id
from pinboard.adapters.sqlite.database import decode_row
from pinboard.application import query_models, stored_state
from pinboard.domain import decision_models, work_models
from pinboard.domain.identifiers import AttemptId, HistoryId


class _ReviewActionAnchor(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    history_id: HistoryId
    action_kind: decision_models.ActionKind
    readable_json: int


def read_continued_completion_submission(
    connection: sqlite3.Connection, attempt: query_models.NonterminalAttemptContextFacts
) -> query_models.ContinuedCompletionSubmission | None:
    if attempt.state not in {work_models.AttemptState.ACTIVE, work_models.AttemptState.PAUSED}:
        return None
    receipts = tuple(
        decode_row(row, _ReviewActionAnchor)
        for row in connection.execute(
            f"""
            SELECT history_id, action_kind, (json_valid(input_json) AND json_valid(outcome_json)) AS readable_json
            FROM transition_history INDEXED BY review_basis_history_by_subject
            WHERE subject_id = ? AND (action_kind = 'resume') = 0
              AND {REVIEW_BASIS_PREDICATE_SQL}
            ORDER BY history_id DESC LIMIT 2
            """,
            (attempt.attempt_id,),
        )
    )
    if len(receipts) != 2:
        return None
    accepted, submitted = receipts
    # Malformed evidence cannot qualify a continued submission. Item status diagnoses the exact receipt.
    if not accepted.readable_json or not submitted.readable_json:
        return None
    if accepted.action_kind not in {
        decision_models.ActionKind.ACCEPT_REVIEW_AND_CONTINUE,
        decision_models.ActionKind.ACCEPT_CHECKPOINT,
    } or submitted.action_kind not in {
        decision_models.ActionKind.SUBMIT_REVIEW,
        decision_models.ActionKind.REFRESH_BASE,
    }:
        return None
    acceptance_id, submission_id = accepted.history_id, submitted.history_id
    if any(amendment.history_id > submission_id for amendment in attempt.amendments.current):
        return None
    changed_brief = connection.execute(
        f"""
        SELECT history_id FROM transition_history INDEXED BY review_basis_history_by_subject
        WHERE subject_id = ? AND (action_kind = 'resume') = 1 AND action_kind = 'resume'
          AND history_id > ?
          AND {REVIEW_BASIS_PREDICATE_SQL}
        LIMIT 1
        """,
        (attempt.work_item_id, submission_id),
    ).fetchone()
    if changed_brief is not None:
        return None
    acceptance = sqlite_state.read_history_receipt(connection, acceptance_id)
    if acceptance is None:
        return None
    submission = sqlite_state.read_history_receipt(connection, submission_id)
    if submission is None or submission.artifact_ref_id is None:
        return None
    reference = read_artifact_reference_by_id(connection, submission.artifact_ref_id)
    if reference is None:
        return None
    ready_review = read_recorded_ready_review(connection, attempt.attempt_id, submission, acceptance)
    return query_models.ContinuedCompletionSubmission(
        acceptance,
        query_models.HistoricalCandidateSnapshotFacts(attempt.attempt_id, attempt.work_item_id, submission, reference),
        ready_review,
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
