"""Persist a rebound attempt with its fenced authority, carried unblocker and superseded approvals."""

import sqlite3
from datetime import datetime

from pinboard.adapters.sqlite.amendments import insert_supersessions
from pinboard.adapters.sqlite.authority import fence_attempt_authority
from pinboard.adapters.sqlite.database import require_one_changed_row
from pinboard.adapters.sqlite.lifecycle import set_item_state, write_item_unblocker
from pinboard.application import stored_state
from pinboard.application.ports import StaleWriteCode
from pinboard.domain import decision_models, work_models
from pinboard.domain.errors import DecisionFailure
from pinboard.domain.identifiers import HistoryId


def reopen_reviewed_item(
    connection: sqlite3.Connection, current: stored_state.StoredWorkItem, revision: int, now: datetime
) -> DecisionFailure[StaleWriteCode] | None:
    """Move the item of a base sync from review to active with its state counts."""

    return set_item_state(
        connection,
        current,
        work_models.WorkState.REVIEW,
        stored_state.StoredWorkItemState.ACTIVE,
        revision,
        now,
        unblocker=None,
    )


def persist_rebind(
    connection: sqlite3.Connection,
    current: stored_state.StoredAttempt,
    change: decision_models.RebindAttemptChange,
    history_id: HistoryId,
    revision: int,
    now: datetime,
) -> DecisionFailure[StaleWriteCode] | None:
    """Write the attempt side of a rebind, clearing any protected candidate held in review or paused state."""

    if (
        failure := require_one_changed_row(
            connection.execute(
                """
                UPDATE attempts
                SET state = ?, candidate_revision = NULL, candidate_recorded_at = NULL,
                    branch = ?, base_revision = ?, brief_artifact_ref_id = ?,
                    accepted_scope_revision = ?, accepted_scope_digest = ?, subject_revision = ?, updated_at = ?
                WHERE attempt_id = ? AND item_id = ? AND state = ? AND candidate_revision IS ? AND subject_revision = ?
                    AND accepted_scope_revision = ? AND accepted_scope_digest = ?
                """,
                (
                    change.attempt_after.value,
                    change.branch,
                    change.base_revision,
                    change.brief_artifact_ref_id,
                    change.accepted_scope_revision,
                    change.accepted_scope_digest,
                    revision,
                    now.isoformat(),
                    change.attempt,
                    change.work_item_id,
                    change.attempt_before.value,
                    change.cleared_candidate,
                    current.subject_revision,
                    current.accepted_scope_revision,
                    current.accepted_scope_digest,
                ),
            ),
            "The targeted attempt rebind is stale.",
        )
    ) is not None:
        return failure
    if change.carried_unblocker is not None:
        write_item_unblocker(connection, change.work_item_id, change.carried_unblocker)
    if (
        change.authority_change is not None
        and (failure := fence_attempt_authority(connection, change.authority_change, now)) is not None
    ):
        return failure
    insert_supersessions(connection, history_id, change.supersessions)
    return None
