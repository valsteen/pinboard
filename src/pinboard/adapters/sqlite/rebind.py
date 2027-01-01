"""Persist a rebound attempt with its fenced authority, carried unblocker and superseded approvals."""

import sqlite3
from datetime import datetime
from typing import assert_never

from pinboard.adapters.sqlite.amendments import insert_supersessions
from pinboard.adapters.sqlite.artifacts import (
    accept_checkpoint_artifact,
    read_artifact_reference_by_id,
    read_latest_evidence_reference,
)
from pinboard.adapters.sqlite.authority import fence_attempt_authority
from pinboard.adapters.sqlite.brief_lineage import read_brief_review_binding
from pinboard.adapters.sqlite.database import require_one_changed_row, stale_write
from pinboard.adapters.sqlite.lifecycle import set_item_state, write_item_unblocker
from pinboard.application import artifact_identity, brief_review_lineage, stored_state
from pinboard.application.mutation_models import TransitionMutation
from pinboard.application.ports import StaleWriteCode
from pinboard.domain import decision_models, work_models
from pinboard.domain.errors import DecisionFailure
from pinboard.domain.identifiers import HistoryId


def _revalidate_review_evidence(
    connection: sqlite3.Connection,
    current: stored_state.StoredAttempt,
    change: decision_models.RebindAttemptChange,
    witness: brief_review_lineage.BaseSyncReviewEvidence,
) -> DecisionFailure[StaleWriteCode] | None:
    """Recheck the observed mutable binding or exact negative review inside the rebind write."""
    commits = change.base_commits
    if commits is None or (witness.attempt_id, witness.replacement_brief.artifact_ref_id) != (
        change.attempt,
        change.brief_artifact_ref_id,
    ):
        return stale_write("The observed rebind evidence no longer names the selected brief and commits.")
    binding = read_brief_review_binding(connection, current.brief_artifact_ref_id)
    match witness.origin:
        case brief_review_lineage.BaseSyncReviewMove(previous_commit=previous, accepted_commit=accepted):
            if (
                change.attempt_before != work_models.AttemptState.REVIEW
                or change.cleared_candidate is None
                or (commits.previous_commit_id, commits.accepted_commit_id) != (previous, accepted)
                or binding
                != work_models.BriefReviewBinding(
                    witness.prior_brief.artifact_ref_id,
                    change.attempt,
                    witness.prior_review.artifact_ref_id,
                    witness.reviewed_brief.artifact_ref_id,
                    witness.binding_kind,
                )
            ):
                return stale_write("The ready predecessor review binding changed before the base-sync rebind.")
        case brief_review_lineage.BaseSyncReviewCorrection(
            corrected_brief=brief, negative_review=negative, base_commit=base
        ):
            reference = read_artifact_reference_by_id(connection, negative.artifact_ref_id)
            latest = None if reference is None else read_latest_evidence_reference(connection, reference.key)
            if (
                change.attempt_before != work_models.AttemptState.ACTIVE
                or (commits.previous_commit_id, commits.accepted_commit_id) != (base, base)
                or current.brief_artifact_ref_id != brief.artifact_ref_id
                or binding is not None
                or latest is None
                or brief_review_lineage.pin(latest) != negative
            ):
                return stale_write("The selected negative brief review changed before the corrected rebind.")
        case _ as unreachable:
            assert_never(unreachable)
    return None


def accept_rebind_review_evidence(
    connection: sqlite3.Connection,
    current: stored_state.StoredAttempt,
    change: decision_models.RebindAttemptChange,
    mutation: TransitionMutation,
) -> DecisionFailure[StaleWriteCode] | None:
    prepared = mutation.rebind_review_evidence
    if prepared is None:
        return None
    artifact_id = mutation.receipt.artifact_ref_id
    assert artifact_id is not None
    if (failure := _revalidate_review_evidence(connection, current, change, prepared.witness)) is not None:
        return failure
    if read_artifact_reference_by_id(connection, artifact_id) is not None:
        return stale_write("The replacement brief already has base-sync review evidence.")
    accept_checkpoint_artifact(
        connection,
        prepared.artifact,
        artifact_id,
        mutation.receipt.project_revision,
        mutation.receipt.transition.decided_at,
        artifact_identity.source_artifact_owner(current.item_id, change.attempt),
    )
    return None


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
