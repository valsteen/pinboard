"""Persist one accepted application mutation inside one SQLite write transaction.

A SQLite error while closing the transaction is a SQLite effect-boundary exception and propagates as a translated
storage error with its database path.
"""

import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from types import MappingProxyType, TracebackType
from typing import Literal, Self, assert_never

from pinboard.adapters.files.artifacts import read_reference
from pinboard.adapters.files.errors import ArtifactError, ArtifactErrorCode
from pinboard.adapters.sqlite import cancellation
from pinboard.adapters.sqlite import consolidation as consolidation_storage
from pinboard.adapters.sqlite import initiatives as initiative_storage
from pinboard.adapters.sqlite import obligation_coverage as obligation_storage
from pinboard.adapters.sqlite import state as sqlite_state
from pinboard.adapters.sqlite.amendments import insert_amendment, insert_supersessions
from pinboard.adapters.sqlite.artifacts import (
    accept_artifact_reference as write_artifact_reference,
)
from pinboard.adapters.sqlite.artifacts import (
    accept_checkpoint_artifact,
    decode_reference_rows,
    read_artifact_reference_by_id,
)
from pinboard.adapters.sqlite.authority import (
    consume_preparation_authority,
    fence_attempt_authority,
    read_attempt_authority_status,
    read_preparation_authority_status,
    write_attempt_authority,
    write_preparation_authority,
)
from pinboard.adapters.sqlite.brief_lineage import insert_brief_derivation, upsert_brief_review_binding
from pinboard.adapters.sqlite.database import (
    decode_row,
    open_database,
    require_one_changed_row,
    rollback_write_failure,
    select_by_ids,
    stale_write,
    translate_database_error,
)
from pinboard.adapters.sqlite.decision_reads import read_selected_decision_facts
from pinboard.adapters.sqlite.errors import StorageError, StorageErrorCode
from pinboard.adapters.sqlite.lifecycle import (
    insert_attempt,
    insert_definition_revision,
    persist_released_holds,
    read_brief_definitions,
    read_current_definitions,
    read_held_attempt_ids,
    rebind_attempt,
    refresh_base_attempt,
    replace_dependencies,
    set_attempt_state,
    set_item_state,
    write_item_unblocker,
)
from pinboard.adapters.sqlite.models import (
    ArtifactIdAllocationRow,
    AttemptIdRow,
    GenerationRow,
    ItemIdRow,
    LiveItemCountRow,
    MutationAllocationRow,
    OpenMode,
    PersistedAllocationRow,
)
from pinboard.adapters.sqlite.proposals import (
    create_proposal,
    insert_planned_replacement,
    set_proposal_disposition,
)
from pinboard.application import (
    artifact_identity,
    cancellation_models,
    candidate_snapshots,
    consolidation_models,
    hotspot_map,
    query_models,
    stored_state,
    work_brief_models,
    work_briefs,
)
from pinboard.application.artifacts import ArtifactRef, EvidenceArtifactRef, ResultArtifactRef
from pinboard.application.mutation_models import (
    AttemptAuthorityMutation,
    CancellationMutation,
    CheckpointAcceptanceMutation,
    CheckpointMutationAllocation,
    CommittedEffect,
    CompletionAcceptanceMutation,
    CompletionArtifactChanges,
    ConsolidationMutation,
    MutationAllocation,
    OrderMutation,
    PreparationAuthorityMutation,
    ProposalCreationMutation,
    RefreshBaseMutation,
    ReviewSubmissionMutation,
    StoredStateMutation,
    TransitionMutation,
)
from pinboard.application.mutations import stored_transition_receipt
from pinboard.application.ports import ArtifactReferenceAcceptance, CommitFailureCode, StaleWriteCode
from pinboard.domain import consolidation, decision_models, work_models
from pinboard.domain import initiatives as initiative_models
from pinboard.domain.definition_decisions import DefinitionRevisionDecision
from pinboard.domain.errors import DecisionFailure, DecisionFailureCode, DecisionResult
from pinboard.domain.identifiers import ArtifactRefId, AttemptId, HistoryId, WorkItemId
from pinboard.domain.ordering import OrderChange
from pinboard.domain.proposal_models import ProposalCreationDecision


@dataclass(frozen=True, slots=True)
class _PersistenceFacts:
    items: Mapping[WorkItemId, stored_state.StoredWorkItem]
    attempts: Mapping[AttemptId, stored_state.StoredAttempt]
    definitions: Mapping[WorkItemId, stored_state.ItemDefinitionRevision]

    def work_item(self, work_item_id: WorkItemId) -> stored_state.StoredWorkItem:
        try:
            return self.items[work_item_id]
        except KeyError:
            raise StorageError(StorageErrorCode.INVARIANT_VIOLATION, "The targeted mutation item is missing.") from None

    def attempt(self, attempt_id: AttemptId) -> stored_state.StoredAttempt:
        try:
            return self.attempts[attempt_id]
        except KeyError:
            raise StorageError(
                StorageErrorCode.INVARIANT_VIOLATION, "The targeted mutation attempt is missing."
            ) from None

    def definition(self, item_id: WorkItemId) -> stored_state.ItemDefinitionRevision:
        try:
            return self.definitions[item_id]
        except KeyError:
            raise StorageError(
                StorageErrorCode.INVARIANT_VIOLATION, "The targeted mutation definition is missing."
            ) from None


def _transition_subjects(
    change: decision_models.NonCheckpointDecisionChange,
) -> tuple[tuple[WorkItemId, ...], tuple[AttemptId, ...]]:
    match change:
        case (
            decision_models.WorkItemStateChange(work_item_id=item)
            | decision_models.BlockWorkItemChange(work_item_id=item)
            | decision_models.ActivationChange(work_item_id=item)
            | DefinitionRevisionDecision(work_item_id=item)
        ):
            return (item,), ()
        case decision_models.WorkItemClosureChange(work_item_id=item, attempt_closure=closure):
            return (item,), (() if closure is None else (closure.attempt,))
        case decision_models.PlannedReplacementChange(relation=relation):
            return (relation.affected_item,), ()
        case decision_models.ReplacementDispositionChange(disposition=disposition):
            return (disposition.affected_item,), ()
        case (
            decision_models.AttemptStateChange(work_item_id=item, attempt=attempt)
            | decision_models.BlockAttemptChange(work_item_id=item, attempt=attempt)
            | decision_models.ResumeAttemptChange(work_item_id=item, attempt=attempt)
            | decision_models.ReviewSubmissionChange(work_item_id=item, attempt=attempt)
            | decision_models.RefreshBaseChange(work_item_id=item, attempt=attempt)
            | decision_models.ReviewAcceptanceChange(work_item_id=item, attempt=attempt)
            | decision_models.ReviewReturnChange(work_item_id=item, attempt=attempt)
            | decision_models.AmendmentChange(work_item_id=item, attempt=attempt)
            | decision_models.CompletionChange(work_item_id=item, attempt=attempt)
            | decision_models.RebindAttemptChange(work_item_id=item, attempt=attempt)
        ):
            return (item,), (attempt,)
        case (
            decision_models.MergedProposalChange(proposal=proposal)
            | decision_models.RejectedProposalChange(proposal=proposal)
        ):
            return (WorkItemId(proposal),), ()
        case _ as unreachable:
            assert_never(unreachable)


def _mutation_subjects(
    mutation: StoredStateMutation,
) -> tuple[tuple[WorkItemId, ...], tuple[AttemptId, ...]]:
    match mutation:
        case ConsolidationMutation(change=change):
            campaign_id = mutation.receipt.transition.work_item_id
            assert campaign_id is not None
            return (
                tuple(
                    dict.fromkeys(
                        (
                            *(() if isinstance(change.campaign, ProposalCreationDecision) else (campaign_id,)),
                            *(value.work_item_id for value in change.dependent_revisions),
                            *(value.work_item_id for value in change.source_closures),
                            *(value.work_item_id for value in change.released_holds),
                        )
                    )
                ),
                tuple(
                    value.attempt_closure.attempt
                    for value in change.source_closures
                    if value.attempt_closure is not None
                ),
            )
        case CancellationMutation(preview=preview):
            return (preview.item_id,), (() if preview.attempt is None else (preview.attempt.attempt_id,))
        case (
            TransitionMutation(decision=decision)
            | ReviewSubmissionMutation(decision=decision)
            | RefreshBaseMutation(decision=decision)
        ):
            items, attempts = _transition_subjects(decision.change)
            return tuple(dict.fromkeys((*items, *(value.work_item_id for value in decision.released_holds)))), attempts
        case CheckpointAcceptanceMutation(decision=decision) | CompletionAcceptanceMutation(decision=decision):
            return (
                tuple(
                    dict.fromkeys(
                        (decision.change.work_item_id, *(value.work_item_id for value in decision.released_holds))
                    )
                ),
                (decision.change.attempt,),
            )
        case ProposalCreationMutation() | AttemptAuthorityMutation() | PreparationAuthorityMutation() | OrderMutation():
            return (), ()
        case _ as unreachable:
            assert_never(unreachable)


def _read_persistence_facts(connection: sqlite3.Connection, mutation: StoredStateMutation) -> _PersistenceFacts:
    item_ids, attempt_ids = _mutation_subjects(mutation)
    items: dict[WorkItemId, stored_state.StoredWorkItem] = {}
    for row in select_by_ids(
        connection,
        """
            SELECT item_id, state, timing, source, outcome_evidence, next_action, notes,
                   subject_revision, recorded_at, updated_at, queue_position
            FROM work_items WHERE item_id IN ({ids})
            """,
        item_ids,
    ):
        item = decode_row(row, stored_state.StoredWorkItem)
        items[item.item_id] = item
    attempts: dict[AttemptId, stored_state.StoredAttempt] = {}
    for row in select_by_ids(
        connection,
        """
            SELECT attempt_id, item_id, state, branch, base_revision, provenance,
                   brief_artifact_ref_id, result_artifact_ref_id, candidate_revision,
                   candidate_recorded_at, accepted_scope_revision, accepted_scope_digest,
                   subject_revision, recorded_at, updated_at
            FROM attempts WHERE attempt_id IN ({ids})
            """,
        attempt_ids,
    ):
        attempt = decode_row(row, stored_state.StoredAttempt)
        attempts[attempt.attempt_id] = attempt
    definitions = read_current_definitions(connection, item_ids)
    return _PersistenceFacts(MappingProxyType(items), MappingProxyType(attempts), MappingProxyType(definitions))


def _committed_effect_ids(  # noqa: C901, PLR0912 - exhaustively projects every closed mutation effect
    connection: sqlite3.Connection, mutation: StoredStateMutation
) -> tuple[tuple[WorkItemId, ...], tuple[AttemptId, ...]]:
    item_ids, attempt_ids = _mutation_subjects(mutation)
    affected_items = list(item_ids)
    liveness_flip_roots: list[WorkItemId] = []
    match mutation:
        case ConsolidationMutation(queue_changes=queue):
            affected_items.extend(value.item_id for value in queue)
            campaign_id = mutation.receipt.transition.work_item_id
            assert campaign_id is not None
            affected_items.append(campaign_id)
        case CancellationMutation(preview=preview):
            affected_items.extend(
                decode_row(row, ItemIdRow).item_id
                for row in connection.execute(
                    "SELECT item_id FROM work_items WHERE queue_position > (SELECT queue_position FROM work_items WHERE item_id = ?) ORDER BY queue_position",
                    (preview.item_id,),
                )
            )
            liveness_flip_roots.append(preview.item_id)
        case OrderMutation(change=change):
            affected_items.extend(item for _position, item in change.changed_positions)
        case ProposalCreationMutation(decision=decision):
            affected_items.append(decision.ready_item.work_item_id)
            if decision.planned_replacement is not None:
                affected_items.append(decision.planned_replacement.affected_item)
            if decision.prerequisite_change is not None:
                affected_items.append(decision.prerequisite_change.work_item_id)
            affected_items.extend(
                decode_row(row, ItemIdRow).item_id
                for row in connection.execute(
                    "SELECT item_id FROM work_items WHERE queue_position >= ? ORDER BY queue_position",
                    (decision.ready_item.position,),
                ).fetchall()
            )
        case PreparationAuthorityMutation(decision=decision):
            affected_items.append(decision.proposed_replacement.work_item_id)
        case AttemptAuthorityMutation():
            pass
        case (
            TransitionMutation(decision=decision)
            | ReviewSubmissionMutation(decision=decision)
            | RefreshBaseMutation(decision=decision)
            | CheckpointAcceptanceMutation(decision=decision)
            | CompletionAcceptanceMutation(decision=decision)
        ):
            change = decision.change
            if not isinstance(change, decision_models.LOCAL_STATE_CHANGE_TYPES):
                match change:
                    case decision_models.ActivationChange(attempt=attempt):
                        attempt_ids = (*attempt_ids, attempt)
                    case decision_models.CheckpointAcceptanceChange(work_item_id=item, checkpoint=checkpoint):
                        affected_items.extend(
                            decode_row(row, ItemIdRow).item_id
                            for row in connection.execute(
                                """SELECT dependency.item_id FROM item_dependencies AS dependency
                                   INDEXED BY item_dependencies_by_dependency
                                   JOIN work_items AS owner ON owner.item_id = dependency.item_id
                                   WHERE dependency.dependency_id = ? AND dependency.checkpoint_id = ?
                                   AND owner.queue_position IS NOT NULL ORDER BY owner.queue_position""",
                                (item, checkpoint),
                            )
                        )
                    case (
                        decision_models.CompletionChange(work_item_id=item)
                        | decision_models.CoveredCompletionChange(work_item_id=item)
                        | decision_models.WorkItemClosureChange(work_item_id=item)
                        | decision_models.MergedProposalChange(proposal=item)
                        | decision_models.RejectedProposalChange(proposal=item)
                    ):
                        selected_item = WorkItemId(item)
                        liveness_flip_roots.append(selected_item)
                        selected = connection.execute(
                            "SELECT queue_position FROM work_items WHERE item_id = ?", (selected_item,)
                        ).fetchone()
                        if selected is not None and selected["queue_position"] is not None:
                            affected_items.extend(
                                decode_row(row, ItemIdRow).item_id
                                for row in connection.execute(
                                    "SELECT item_id FROM work_items WHERE queue_position > ? ORDER BY queue_position",
                                    (selected["queue_position"],),
                                ).fetchall()
                            )
                    case (
                        DefinitionRevisionDecision()
                        | decision_models.PlannedReplacementChange()
                        | decision_models.ReplacementDispositionChange()
                    ):
                        pass
                    case _ as unreachable:
                        assert_never(unreachable)
        case _ as unreachable:
            assert_never(unreachable)
    for item_id in dict.fromkeys(liveness_flip_roots):
        affected_items.extend(
            decode_row(row, ItemIdRow).item_id
            for row in connection.execute(
                """
                SELECT owner.item_id
                FROM item_dependencies AS dependency INDEXED BY item_dependencies_by_dependency
                JOIN work_items AS owner ON owner.item_id = dependency.item_id
                WHERE dependency.dependency_id = ?
                  AND owner.queue_position IS NOT NULL
                ORDER BY owner.queue_position, owner.item_id
                """,
                (item_id,),
            ).fetchall()
        )
    return tuple(dict.fromkeys(affected_items)), tuple(dict.fromkeys(attempt_ids))


def _held_attempt_ids(
    connection: sqlite3.Connection, item_ids: tuple[WorkItemId, ...], attempt_ids: tuple[AttemptId, ...]
) -> tuple[AttemptId, ...]:
    """Append each affected item's paused or blocked attempt, whose view repeats that item's hold sentence.

    The effect's own attempt ids keep their order, so its continuation attempt is unchanged.
    """

    return tuple(dict.fromkeys((*attempt_ids, *read_held_attempt_ids(connection, item_ids))))


def _persist_definition_revision(
    connection: sqlite3.Connection,
    facts: _PersistenceFacts,
    decision: DefinitionRevisionDecision,
    project_revision: int,
) -> (
    DecisionFailure[Literal[DecisionFailureCode.ACTION_NOT_AVAILABLE, DecisionFailureCode.ITEM_DEFINITION_STALE]] | None
):
    stored = stored_state.ItemDefinitionRevision(
        decision.work_item_id,
        decision.revision,
        decision.after_digest,
        decision.definition,
        decision.reason,
        decision.source_task,
        decision.before_digest,
        decision.after_digest,
        project_revision,
        decision.decided_at,
    )
    if (
        failure := insert_definition_revision(
            connection, facts.work_item(decision.work_item_id), facts.definition(decision.work_item_id), stored
        )
    ) is not None:
        return failure
    replace_dependencies(connection, decision.work_item_id, decision.definition.dependencies)
    return None


def _persist_closure(
    connection: sqlite3.Connection,
    facts: _PersistenceFacts,
    change: decision_models.WorkItemClosureChange,
    revision: int,
    now: datetime,
) -> DecisionFailure[StaleWriteCode] | None:
    if (
        failure := set_item_state(
            connection,
            facts.work_item(change.work_item_id),
            change.item_before,
            stored_state.stored_close_outcome(change.terminal_state),
            revision,
            now,
            change.evidence,
            unblocker=None,
        )
    ) is not None:
        return failure
    closure = change.attempt_closure
    if closure is not None:
        if (
            failure := set_attempt_state(
                connection,
                facts.attempt(closure.attempt),
                closure.attempt_before,
                work_models.AttemptState.DONE,
                revision,
                now,
            )
        ) is not None:
            return failure
        if (
            closure.authority_change is not None
            and (failure := fence_attempt_authority(connection, closure.authority_change, now)) is not None
        ):
            return failure
    return None


def _persist_amendment_lifecycle(
    connection: sqlite3.Connection,
    facts: _PersistenceFacts,
    change: decision_models.AmendmentChange,
    revision: int,
    now: datetime,
) -> DecisionFailure[StaleWriteCode] | None:
    """Advance the amended attempt's revision; an attempt in review returns to active with its candidate cleared."""

    attempt = facts.attempt(change.attempt)
    match change.attempt_before:
        case work_models.AttemptState.ACTIVE:
            return set_attempt_state(
                connection, attempt, work_models.AttemptState.ACTIVE, work_models.AttemptState.ACTIVE, revision, now
            )
        case work_models.AttemptState.REVIEW:
            cleared = change.amendment.cleared_snapshot_artifact_ref_id
            if (
                change.amendment.cleared_candidate is None
                or attempt.candidate_revision is None
                or str(change.amendment.cleared_candidate) != attempt.candidate_revision
                or cleared is None
                or (reference := read_artifact_reference_by_id(connection, cleared)) is None
                or attempt.candidate_recorded_at is None
                or reference.key
                != candidate_snapshots.candidate_snapshot_artifact_key(
                    str(attempt.attempt_id), attempt.candidate_revision, attempt.candidate_recorded_at.isoformat()
                )
            ):
                return DecisionFailure(
                    DecisionFailureCode.ACTION_NOT_AVAILABLE,
                    "The amendment's cleared submission is not the attempt's current protected candidate snapshot.",
                    None,
                )
            if (
                failure := set_item_state(
                    connection,
                    facts.work_item(change.work_item_id),
                    work_models.WorkState.REVIEW,
                    stored_state.StoredWorkItemState.ACTIVE,
                    revision,
                    now,
                    unblocker=None,
                )
            ) is not None:
                return failure
            return set_attempt_state(
                connection, attempt, work_models.AttemptState.REVIEW, work_models.AttemptState.ACTIVE, revision, now
            )
        case _ as unreachable:
            assert_never(unreachable)


def _persist_transition(  # noqa: C901, PLR0912, PLR0915
    connection: sqlite3.Connection,
    facts: _PersistenceFacts,
    mutation: TransitionMutation,
    *,
    refreshed_brief_id: ArtifactRefId | None,
) -> DecisionFailure[CommitFailureCode] | None:
    change = mutation.decision.change
    revision = mutation.receipt.project_revision
    now = mutation.decision.receipt.decided_at

    def advance_item_revision(
        item: WorkItemId,
    ) -> DecisionFailure[StaleWriteCode] | None:
        current = facts.work_item(item)
        return require_one_changed_row(
            connection.execute(
                """
                UPDATE work_items
                SET subject_revision = ?, updated_at = ?
                WHERE item_id = ? AND subject_revision = ?
                """,
                (revision, now.isoformat(), item, current.subject_revision),
            ),
            "The replacement subject changed before targeted persistence.",
        )

    match change:
        case decision_models.WorkItemStateChange(work_item_id=item, before=before, after=after):
            if (
                failure := set_item_state(
                    connection,
                    facts.work_item(item),
                    before,
                    stored_state.stored_live_work_state(after),
                    revision,
                    now,
                    unblocker=None,
                )
            ) is not None:
                return failure
        case decision_models.ActivationChange(work_item_id=item, item_before=before):
            if (
                failure := set_item_state(
                    connection,
                    facts.work_item(item),
                    before,
                    stored_state.StoredWorkItemState.ACTIVE,
                    revision,
                    now,
                    unblocker=None,
                )
            ) is not None:
                return failure
            preparation = mutation.decision.action.capability.preparation_authority
            if preparation is None:
                return DecisionFailure(
                    DecisionFailureCode.ACTION_NOT_AVAILABLE,
                    "Activation requires exact preparation authority.",
                    None,
                )
            if (failure := consume_preparation_authority(connection, preparation, now)) is not None:
                return failure
            if (
                failure := insert_attempt(
                    connection, facts.work_item(item), facts.definition(item), change, revision, now
                )
            ) is not None:
                return failure
        case decision_models.AttemptStateChange(
            work_item_id=item,
            item_before=item_before,
            item_after=item_after,
            attempt=attempt,
            attempt_before=attempt_before,
            attempt_after=attempt_after,
            unblocker=unblocker,
        ):
            if (
                failure := set_item_state(
                    connection,
                    facts.work_item(item),
                    item_before,
                    stored_state.stored_live_work_state(item_after),
                    revision,
                    now,
                    unblocker=unblocker,
                )
            ) is not None:
                return failure
            if (
                failure := set_attempt_state(
                    connection, facts.attempt(attempt), attempt_before, attempt_after, revision, now
                )
            ) is not None:
                return failure
        case decision_models.BlockAttemptChange(
            work_item_id=item,
            item_before=item_before,
            attempt=attempt,
            attempt_before=attempt_before,
            unblocker=unblocker,
        ):
            if (
                failure := set_item_state(
                    connection,
                    facts.work_item(item),
                    item_before,
                    stored_state.StoredWorkItemState.BLOCKED,
                    revision,
                    now,
                    unblocker=unblocker,
                )
            ) is not None:
                return failure
            if (
                failure := set_attempt_state(
                    connection,
                    facts.attempt(attempt),
                    attempt_before,
                    work_models.AttemptState.BLOCKED,
                    revision,
                    now,
                )
            ) is not None:
                return failure
        case decision_models.BlockWorkItemChange(work_item_id=item, item_before=item_before, unblocker=unblocker):
            if (
                failure := set_item_state(
                    connection,
                    facts.work_item(item),
                    item_before,
                    stored_state.StoredWorkItemState.BLOCKED,
                    revision,
                    now,
                    unblocker=unblocker,
                )
            ) is not None:
                return failure
        case decision_models.RebindAttemptChange(authority_change=authority, carried_unblocker=carried):
            if (failure := advance_item_revision(change.work_item_id)) is not None:
                return failure
            if (
                failure := rebind_attempt(connection, facts.attempt(change.attempt), change, revision, now)
            ) is not None:
                return failure
            if carried is not None:
                write_item_unblocker(connection, change.work_item_id, carried)
            if authority is not None and (failure := fence_attempt_authority(connection, authority, now)) is not None:
                return failure
            insert_supersessions(connection, mutation.receipt.history_id, change.supersessions)
        case decision_models.RefreshBaseChange(authority_change=authority, carried_brief_review=carried_binding):
            assert refreshed_brief_id is not None
            prior_attempt = facts.attempt(change.attempt)
            if (failure := advance_item_revision(change.work_item_id)) is not None:
                return failure
            if (
                failure := refresh_base_attempt(connection, prior_attempt, change, refreshed_brief_id, revision, now)
            ) is not None:
                return failure
            insert_brief_derivation(
                connection,
                work_models.BriefDerivation(
                    refreshed_brief_id,
                    prior_attempt.brief_artifact_ref_id,
                    change.attempt,
                    mutation.receipt.history_id,
                ),
            )
            if carried_binding is not None:
                carried_kind = (
                    work_models.BriefReviewBindingKind.MIGRATED_CORRECTION
                    if carried_binding.binding_kind == work_models.BriefReviewBindingKind.MIGRATED_CORRECTION
                    else work_models.BriefReviewBindingKind.CARRIED
                )
                upsert_brief_review_binding(
                    connection,
                    work_models.BriefReviewBinding(
                        refreshed_brief_id,
                        change.attempt,
                        carried_binding.review_artifact_ref_id,
                        carried_binding.reviewed_brief_artifact_ref_id,
                        carried_kind,
                    ),
                )
            if authority is not None and (failure := fence_attempt_authority(connection, authority, now)) is not None:
                return failure
        case decision_models.ResumeAttemptChange(
            work_item_id=item,
            item_before=item_before,
            attempt=attempt,
            attempt_before=attempt_before,
            revised_brief=revised_brief,
        ):
            if (
                failure := set_item_state(
                    connection,
                    facts.work_item(item),
                    item_before,
                    stored_state.StoredWorkItemState.ACTIVE,
                    revision,
                    now,
                    unblocker=None,
                )
            ) is not None:
                return failure
            if (
                failure := set_attempt_state(
                    connection,
                    facts.attempt(attempt),
                    attempt_before,
                    work_models.AttemptState.ACTIVE,
                    revision,
                    now,
                    revised_brief=revised_brief,
                )
            ) is not None:
                return failure
            if revised_brief is not None:
                insert_supersessions(connection, mutation.receipt.history_id, revised_brief.supersessions)
        case decision_models.ReviewSubmissionChange(
            work_item_id=item,
            attempt=attempt,
            protected_candidate_after=candidate,
            candidate_observed_at=observed_at,
        ):
            if (
                failure := set_item_state(
                    connection,
                    facts.work_item(item),
                    work_models.WorkState.ACTIVE,
                    stored_state.StoredWorkItemState.REVIEW,
                    revision,
                    now,
                    unblocker=None,
                )
            ) is not None:
                return failure
            if (
                failure := set_attempt_state(
                    connection,
                    facts.attempt(attempt),
                    work_models.AttemptState.ACTIVE,
                    work_models.AttemptState.REVIEW,
                    revision,
                    now,
                    candidate_revision=str(candidate),
                    candidate_recorded_at=observed_at,
                )
            ) is not None:
                return failure
        case (
            decision_models.ReviewAcceptanceChange(work_item_id=item, attempt=attempt, authority_change=authority)
            | decision_models.ReviewReturnChange(work_item_id=item, attempt=attempt, authority_change=authority)
        ):
            if (
                failure := set_item_state(
                    connection,
                    facts.work_item(item),
                    work_models.WorkState.REVIEW,
                    stored_state.StoredWorkItemState.ACTIVE,
                    revision,
                    now,
                    unblocker=None,
                )
            ) is not None:
                return failure
            if (
                failure := set_attempt_state(
                    connection,
                    facts.attempt(attempt),
                    work_models.AttemptState.REVIEW,
                    work_models.AttemptState.ACTIVE,
                    revision,
                    now,
                )
            ) is not None:
                return failure
            if (failure := fence_attempt_authority(connection, authority, now)) is not None:
                return failure
        case decision_models.AmendmentChange(
            work_item_id=item, attempt=attempt, attempt_before=attempt_before, authority_change=authority
        ):
            current_attempt = facts.attempt(attempt)
            if (failure := _persist_amendment_lifecycle(connection, facts, change, revision, now)) is not None:
                return failure
            insert_amendment(
                connection,
                mutation.receipt.history_id,
                attempt,
                current_attempt.subject_revision,
                change.amendment,
            )
            if authority is not None and (failure := fence_attempt_authority(connection, authority, now)) is not None:
                return failure
        case decision_models.CompletionChange(
            work_item_id=item,
            item_before=item_before,
            attempt=attempt,
            attempt_before=attempt_before,
            evidence=evidence,
            authority_change=authority,
        ):
            if (
                failure := set_item_state(
                    connection,
                    facts.work_item(item),
                    item_before,
                    stored_state.StoredWorkItemState.DONE,
                    revision,
                    now,
                    evidence,
                    unblocker=None,
                )
            ) is not None:
                return failure
            if (
                failure := set_attempt_state(
                    connection,
                    facts.attempt(attempt),
                    attempt_before,
                    work_models.AttemptState.DONE,
                    revision,
                    now,
                )
            ) is not None:
                return failure
            if authority is not None and (failure := fence_attempt_authority(connection, authority, now)) is not None:
                return failure
        case decision_models.WorkItemClosureChange():
            return _persist_closure(connection, facts, change, revision, now)
        case DefinitionRevisionDecision():
            if (failure := _persist_definition_revision(connection, facts, change, revision)) is not None:
                return failure
        case decision_models.MergedProposalChange(
            proposal=proposal, target_item=target, disposed_at=disposed_at, item_before=item_before
        ):
            if (
                failure := set_item_state(
                    connection,
                    facts.work_item(WorkItemId(proposal)),
                    item_before,
                    stored_state.StoredWorkItemState.SUPERSEDED,
                    revision,
                    now,
                    f"Merged into {target}.",
                    unblocker=None,
                )
            ) is not None:
                return failure
            if (
                failure := set_proposal_disposition(
                    connection,
                    proposal,
                    work_models.MergedProposalDisposition(target, disposed_at),
                    revision,
                )
            ) is not None:
                return failure
        case decision_models.RejectedProposalChange(
            proposal=proposal, reason=reason, disposed_at=disposed_at, item_before=item_before
        ):
            if (
                failure := set_item_state(
                    connection,
                    facts.work_item(WorkItemId(proposal)),
                    item_before,
                    stored_state.StoredWorkItemState.DROPPED,
                    revision,
                    now,
                    reason,
                    unblocker=None,
                )
            ) is not None:
                return failure
            if (
                failure := set_proposal_disposition(
                    connection,
                    proposal,
                    work_models.RejectedProposalDisposition(reason, disposed_at),
                    revision,
                )
            ) is not None:
                return failure
        case decision_models.PlannedReplacementChange(relation=relation):
            if (failure := advance_item_revision(relation.affected_item)) is not None:
                return failure
            insert_planned_replacement(connection, relation, revision)
        case decision_models.ReplacementDispositionChange(disposition=disposition):
            if (failure := advance_item_revision(disposition.affected_item)) is not None:
                return failure
            connection.execute(
                """
                INSERT INTO replacement_dispositions (
                    affected_item_id, relation_revision, rationale, accepted_cost,
                    recorded_by, recorded_at, accepted_project_revision
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    disposition.affected_item,
                    disposition.relation_revision,
                    disposition.rationale,
                    disposition.accepted_cost,
                    disposition.recorded_by,
                    disposition.recorded_at.isoformat(),
                    revision,
                ),
            )
        case _ as unreachable:
            assert_never(unreachable)
    return None


def _persist_checkpoint_acceptance(
    connection: sqlite3.Connection,
    facts: _PersistenceFacts,
    mutation: CheckpointAcceptanceMutation,
) -> DecisionFailure[StaleWriteCode] | None:
    change = mutation.decision.change
    artifacts = mutation.checkpoint_artifacts
    revision = mutation.receipt.project_revision
    now = mutation.decision.receipt.decided_at
    accept_checkpoint_artifact(
        connection,
        artifacts.candidate,
        artifacts.candidate_id,
        revision,
        now,
        artifact_identity.CheckpointAddress(
            change.attempt, change.checkpoint, artifact_identity.CheckpointRole.CANDIDATE, artifacts.candidate.revision
        ),
    )
    accept_checkpoint_artifact(
        connection,
        artifacts.result,
        artifacts.result_id,
        revision,
        now,
        artifact_identity.CheckpointAddress(
            change.attempt, change.checkpoint, artifact_identity.CheckpointRole.RESULT, artifacts.result.revision
        ),
    )
    accept_checkpoint_artifact(
        connection,
        artifacts.review,
        artifacts.review_id,
        revision,
        now,
        artifact_identity.CheckpointAddress(
            change.attempt, change.checkpoint, artifact_identity.CheckpointRole.REVIEW, artifacts.review.revision
        ),
    )
    accept_checkpoint_artifact(
        connection,
        artifacts.package,
        artifacts.package_id,
        revision,
        now,
        artifact_identity.CheckpointAddress(
            change.attempt, change.checkpoint, artifact_identity.CheckpointRole.PACKAGE, artifacts.package.revision
        ),
    )
    if (
        failure := set_item_state(
            connection,
            facts.work_item(change.work_item_id),
            work_models.WorkState.REVIEW,
            stored_state.StoredWorkItemState.ACTIVE,
            revision,
            now,
            unblocker=None,
        )
    ) is not None:
        return failure
    if (
        failure := set_attempt_state(
            connection,
            facts.attempt(change.attempt),
            work_models.AttemptState.REVIEW,
            work_models.AttemptState.ACTIVE,
            revision,
            now,
            result_artifact_ref_id=artifacts.result_id,
        )
    ) is not None:
        return failure
    if (failure := fence_attempt_authority(connection, change.authority_change, now)) is not None:
        return failure
    return None


def _persist_completion_acceptance(
    connection: sqlite3.Connection,
    facts: _PersistenceFacts,
    mutation: CompletionAcceptanceMutation,
) -> DecisionFailure[StaleWriteCode] | None:
    change = mutation.decision.change
    artifacts = mutation.completion_artifacts
    revision = mutation.receipt.project_revision
    now = mutation.decision.receipt.decided_at
    reports = (
        (
            (artifacts.result, artifacts.result_id, artifact_identity.CompletionRole.RESULT),
            (artifacts.review, artifacts.review_id, artifact_identity.CompletionRole.REVIEW),
        )
        if isinstance(artifacts, CompletionArtifactChanges)
        else ()
    )
    for artifact, artifact_id, role in (
        *reports,
        (artifacts.package, artifacts.package_id, artifact_identity.CompletionRole.PACKAGE),
    ):
        accept_checkpoint_artifact(
            connection,
            artifact,
            artifact_id,
            revision,
            now,
            artifact_identity.CompletionAddress(change.attempt, role, artifact.revision),
        )
    if (
        failure := set_item_state(
            connection,
            facts.work_item(change.work_item_id),
            change.item_before,
            stored_state.StoredWorkItemState.DONE,
            revision,
            now,
            change.evidence,
            unblocker=None,
        )
    ) is not None:
        return failure
    if (
        failure := set_attempt_state(
            connection,
            facts.attempt(change.attempt),
            change.attempt_before,
            work_models.AttemptState.DONE,
            revision,
            now,
            result_artifact_ref_id=artifacts.result_id if isinstance(artifacts, CompletionArtifactChanges) else None,
            candidate_revision=None if isinstance(artifacts, CompletionArtifactChanges) else str(change.candidate),
            candidate_recorded_at=None
            if isinstance(artifacts, CompletionArtifactChanges)
            else artifacts.candidate_recorded_at,
        )
    ) is not None:
        return failure
    if (
        change.authority_change is not None
        and (failure := fence_attempt_authority(connection, change.authority_change, now)) is not None
    ):
        return failure
    return None


def _persist_order(connection: sqlite3.Connection, change: OrderChange) -> DecisionFailure[StaleWriteCode] | None:
    moved = change.changed_positions
    # Move changed entries above the live range before assigning unique final positions.
    for position, item in moved:
        if (
            failure := require_one_changed_row(
                connection.execute(
                    "UPDATE work_items SET queue_position = ? WHERE item_id = ? AND queue_position IS NOT NULL",
                    (len(change.before) + position, item),
                ),
                "A reordered live item disappeared.",
            )
        ) is not None:
            return failure
    for position, item in moved:
        if (
            failure := require_one_changed_row(
                connection.execute(
                    "UPDATE work_items SET queue_position = ? WHERE item_id = ? AND queue_position = ?",
                    (position, item, len(change.before) + position),
                ),
                "A reordered live item changed before final positioning.",
            )
        ) is not None:
            return failure
    return None


def _persist_state_change(  # noqa: C901, PLR0912 - exhaustive closed mutation persistence
    connection: sqlite3.Connection,
    facts: _PersistenceFacts,
    mutation: StoredStateMutation,
) -> DecisionFailure[CommitFailureCode] | None:
    match mutation:
        case ConsolidationMutation(change=change):
            match change.campaign:
                case ProposalCreationDecision():
                    if (
                        failure := create_proposal(
                            connection, ProposalCreationMutation(mutation.receipt, change.campaign)
                        )
                    ) is not None:
                        return failure
                case DefinitionRevisionDecision():
                    if (
                        failure := _persist_definition_revision(
                            connection, facts, change.campaign, mutation.receipt.project_revision
                        )
                    ) is not None:
                        return failure
                    actor_task_id = mutation.receipt.actor_task_id
                    actor_host_id = mutation.receipt.actor_host_id
                    if actor_task_id is None or actor_host_id is None:
                        raise StorageError(
                            StorageErrorCode.INVARIANT_VIOLATION,
                            "Consolidation membership intent requires actor attribution.",
                        )
                    initiative_storage.persist_membership_effect(
                        connection,
                        change.campaign.work_item_id,
                        change.campaign_membership,
                        actor_task_id,
                        actor_host_id,
                        mutation.receipt.transition.decided_at,
                        mutation.receipt.project_revision,
                    )
            for revision in change.dependent_revisions:
                if (
                    failure := _persist_definition_revision(
                        connection, facts, revision, mutation.receipt.project_revision
                    )
                ) is not None:
                    return failure
            for relation in change.replacements:
                insert_planned_replacement(connection, relation, mutation.receipt.project_revision)
            # Descending removals preserve the earlier sources' observed dense queue positions.
            closures = sorted(
                change.source_closures,
                key=lambda value: facts.work_item(value.work_item_id).queue_position or 0,
                reverse=True,
            )
            for closure in closures:
                if (
                    failure := _persist_closure(
                        connection,
                        facts,
                        closure,
                        mutation.receipt.project_revision,
                        mutation.receipt.transition.decided_at,
                    )
                ) is not None:
                    return failure
            return None
        case CancellationMutation():
            return cancellation.persist(
                connection,
                facts.work_item(mutation.preview.item_id),
                None if mutation.preview.attempt is None else facts.attempt(mutation.preview.attempt.attempt_id),
                mutation,
            )
        case OrderMutation(change=change):
            return _persist_order(connection, change)
        case TransitionMutation():
            return _persist_transition(connection, facts, mutation, refreshed_brief_id=None)
        case ReviewSubmissionMutation():
            accept_checkpoint_artifact(
                connection,
                mutation.candidate_snapshot,
                mutation.candidate_snapshot_id,
                mutation.receipt.project_revision,
                mutation.decision.receipt.decided_at,
                artifact_identity.AttemptMembership(
                    AttemptId(str(mutation.decision.action.capability.subject)), artifact_identity.AttemptRole.SOURCE
                ),
            )
            return _persist_transition(
                connection,
                facts,
                TransitionMutation(mutation.decision, mutation.receipt),
                refreshed_brief_id=None,
            )
        case RefreshBaseMutation():
            attempt_id = AttemptId(str(mutation.decision.action.capability.subject))
            accept_checkpoint_artifact(
                connection,
                mutation.refreshed_brief,
                mutation.refreshed_brief_id,
                mutation.receipt.project_revision,
                mutation.decision.receipt.decided_at,
                artifact_identity.AttemptMembership(attempt_id, artifact_identity.AttemptRole.SOURCE),
            )
            accept_checkpoint_artifact(
                connection,
                mutation.candidate_snapshot,
                mutation.candidate_snapshot_id,
                mutation.receipt.project_revision,
                mutation.decision.receipt.decided_at,
                artifact_identity.AttemptMembership(attempt_id, artifact_identity.AttemptRole.SOURCE),
            )
            return _persist_transition(
                connection,
                facts,
                TransitionMutation(mutation.decision, mutation.receipt),
                refreshed_brief_id=mutation.refreshed_brief_id,
            )
        case CheckpointAcceptanceMutation():
            return _persist_checkpoint_acceptance(connection, facts, mutation)
        case CompletionAcceptanceMutation():
            return _persist_completion_acceptance(connection, facts, mutation)
        case ProposalCreationMutation():
            return create_proposal(connection, mutation)
        case AttemptAuthorityMutation(decision=decision):
            return write_attempt_authority(connection, decision)
        case PreparationAuthorityMutation(decision=decision):
            return write_preparation_authority(connection, decision)
        case _ as unreachable:
            assert_never(unreachable)


def _changes_live_queue(mutation: StoredStateMutation) -> bool:
    match mutation:
        case (
            ProposalCreationMutation()
            | CancellationMutation()
            | ConsolidationMutation()
            | CompletionAcceptanceMutation()
        ):
            return True
        case OrderMutation(change=change):
            return bool(change.changed_positions)
        case TransitionMutation(decision=decision):
            return isinstance(
                decision.change,
                (
                    decision_models.CompletionChange,
                    decision_models.WorkItemClosureChange,
                    decision_models.MergedProposalChange,
                    decision_models.RejectedProposalChange,
                ),
            )
        case (
            AttemptAuthorityMutation()
            | PreparationAuthorityMutation()
            | CheckpointAcceptanceMutation()
            | ReviewSubmissionMutation()
            | RefreshBaseMutation()
        ):
            return False
        case _ as unreachable:
            assert_never(unreachable)


def _mutation_released_holds(mutation: StoredStateMutation) -> tuple[decision_models.ReleasedItemHold, ...]:
    match mutation:
        case ConsolidationMutation(change=change):
            return change.released_holds
        case (
            TransitionMutation(decision=decision)
            | ReviewSubmissionMutation(decision=decision)
            | RefreshBaseMutation(decision=decision)
            | CheckpointAcceptanceMutation(decision=decision)
            | CompletionAcceptanceMutation(decision=decision)
        ):
            return decision.released_holds
        case (
            CancellationMutation()
            | ProposalCreationMutation()
            | AttemptAuthorityMutation()
            | PreparationAuthorityMutation()
            | OrderMutation()
        ):
            return ()
        case _ as unreachable:
            assert_never(unreachable)


def _persist[Code: DecisionFailureCode](
    connection: sqlite3.Connection,
    mutation: StoredStateMutation,
    persist_change: Callable[[_PersistenceFacts], DecisionFailure[Code] | None],
) -> DecisionFailure[Code | StaleWriteCode] | None:
    """Persist one targeted accepted mutation without rebuilding unrelated relations.

    ``persist_change`` writes the mutation's own rows, so its declared failure range, joined with the stale
    project-revision refusal, is the range of the whole persistence step.
    """

    receipt = stored_transition_receipt(mutation)
    allocation = connection.execute(
        """
        SELECT project.revision,
               COALESCE((SELECT MAX(history_id) FROM transition_history), 0) AS history_id
        FROM project_meta AS project
        WHERE project.singleton = 1
        """
    ).fetchone()
    if allocation is None:
        raise StorageError(StorageErrorCode.INVALID_STATE, "Project metadata is missing.")
    selected_allocation = decode_row(allocation, PersistedAllocationRow)
    current_revision = selected_allocation.revision
    expected_history_id = selected_allocation.history_id + 1
    if int(receipt.history_id) != expected_history_id or receipt.project_revision != current_revision + 1:
        return DecisionFailure(
            DecisionFailureCode.ACTION_NOT_AVAILABLE,
            "The targeted mutation receipt does not identify the next project revision exactly.",
            None,
        )
    facts = _read_persistence_facts(connection, mutation)
    connection.execute("PRAGMA defer_foreign_keys = ON")
    if (failure := persist_change(facts)) is not None:
        return failure
    if (
        failure := require_one_changed_row(
            connection.execute(
                """
                UPDATE project_meta
                SET revision = ?, queue_revision = queue_revision + ?, updated_at = ?
                WHERE singleton = 1 AND revision = ?
                """,
                (
                    receipt.project_revision,
                    int(_changes_live_queue(mutation)),
                    receipt.committed_at.isoformat(),
                    current_revision,
                ),
            ),
            "The project revision changed before targeted persistence.",
        )
    ) is not None:
        return failure
    sqlite_state.append_history(connection, (receipt,))
    return persist_released_holds(
        connection,
        facts.items,
        _mutation_released_holds(mutation),
        receipt.history_id,
        receipt.project_revision,
        receipt.committed_at,
    )


class SQLiteWorkTransaction:
    def read_membership_intent_facts(
        self, related: initiative_models.RelatedDisposition
    ) -> initiative_models.MembershipIntentFacts:
        return initiative_storage.read_membership_intent_facts(self.connection, related)

    def read_consolidation_facts(self, plan: consolidation.Plan, now: datetime) -> consolidation_models.Facts:
        return consolidation_storage.read_facts(self.connection, self._path.parent, plan, now)

    def read_obligation_origins(
        self, origins: tuple[work_models.ObligationOrigin, ...]
    ) -> frozenset[work_models.ObligationOrigin]:
        return obligation_storage.read_origins(self.connection, origins)

    def read_initiative_facts(
        self, initiative_id: initiative_models.InitiativeId
    ) -> initiative_models.CurrentFacts | None:
        return initiative_storage.read_current(self.connection, initiative_id)

    def read_membership_condition(
        self,
        initiative_id: initiative_models.InitiativeId,
        change: initiative_models.AddMember | initiative_models.RemoveMember,
    ) -> tuple[bool, bool, bool]:
        return initiative_storage.membership_condition(self.connection, initiative_id, change)

    def read_disposition(self, item_id: WorkItemId) -> initiative_models.DispositionFacts:
        return initiative_storage.read_disposition(self.connection, item_id)

    def commit_initiative(
        self,
        initiative_id: initiative_models.InitiativeId,
        change: initiative_models.Change,
        accepted: initiative_models.Accepted,
        provenance: initiative_models.Provenance,
    ) -> int:
        return initiative_storage.persist(self.connection, initiative_id, change, accepted, provenance)

    def commit_disposition(
        self, change: initiative_models.DispositionChange, provenance: initiative_models.Provenance
    ) -> int:
        return initiative_storage.persist_disposition(self.connection, change, provenance)

    def __init__(self, path: Path) -> None:
        self._path = path
        self._connection: sqlite3.Connection | None = None
        self._rejected = False

    def __enter__(self) -> Self:
        connection = open_database(self._path, OpenMode.READ_WRITE)
        try:
            connection.execute("BEGIN IMMEDIATE")
        except sqlite3.Error as error:
            connection.close()
            raise translate_database_error(error, uncommitted=True).with_database_path(self._path) from error
        self._connection = connection
        return self

    def __exit__(
        self,
        error_type: type[BaseException] | None,
        error: BaseException | None,
        traceback: TracebackType | None,
    ) -> Literal[False]:
        del error_type, traceback
        connection = self._active_connection()
        try:
            if error is not None:
                if isinstance(error, sqlite3.Error):
                    raise rollback_write_failure(connection, error, during_commit=False).with_database_path(
                        self._path
                    ) from error
                connection.rollback()
                return False
            if not self._rejected:
                try:
                    connection.commit()
                except sqlite3.Error as commit_error:
                    raise rollback_write_failure(connection, commit_error, during_commit=True).with_database_path(
                        self._path
                    ) from commit_error
            return False
        finally:
            connection.close()
            self._connection = None

    def _active_connection(self) -> sqlite3.Connection:
        assert self._connection is not None
        return self._connection

    @property
    def connection(self) -> sqlite3.Connection:
        """Return the connection while this runtime transaction is active."""

        return self._active_connection()

    def _select[Value, Code: DecisionFailureCode](
        self, result: DecisionResult[Value, Code]
    ) -> DecisionResult[Value, Code]:
        if isinstance(result, DecisionFailure):
            self._active_connection().rollback()
            self._rejected = True
        return result

    def read_cancellation_preview(self, item_id: WorkItemId) -> cancellation_models.CancellationPreview | None:
        return cancellation.read_preview(self.connection, item_id)

    def read_brief_definitions(
        self, item_ids: tuple[WorkItemId, ...]
    ) -> Mapping[WorkItemId, stored_state.ItemDefinitionRevision]:
        return read_brief_definitions(self._active_connection(), item_ids)

    def read_decision_facts(self, scope: query_models.DecisionScope, now: datetime) -> query_models.DecisionFacts:
        return read_selected_decision_facts(self.connection, self._path.parent, scope, now)

    def read_mutation_allocation(self) -> MutationAllocation:
        allocation = self.connection.execute(
            """
            SELECT project.revision,
                   COALESCE((SELECT MAX(history_id) FROM transition_history), 0) + 1 AS next_history_id
            FROM project_meta AS project
            WHERE project.singleton = 1
            """
        ).fetchone()
        if allocation is None:
            raise StorageError(StorageErrorCode.INVALID_STATE, "Project metadata is missing.")
        selected = decode_row(allocation, MutationAllocationRow)
        return MutationAllocation(selected.revision, HistoryId(selected.next_history_id))

    def read_checkpoint_mutation_allocation(
        self, artifacts: tuple[ArtifactRef | ResultArtifactRef | EvidenceArtifactRef, ...]
    ) -> CheckpointMutationAllocation:
        allocation = self.read_mutation_allocation()
        artifact_allocation = self.connection.execute(
            "SELECT COALESCE(MAX(artifact_ref_id), 0) + 1 AS next_artifact_ref_id FROM artifact_refs"
        ).fetchone()
        if artifact_allocation is None:
            raise StorageError(StorageErrorCode.INVALID_STATE, "Artifact allocation is unavailable.")
        accepted: list[stored_state.ArtifactReference] = []
        for artifact in artifacts:
            row = self.connection.execute(
                """
                SELECT artifact_ref_id, artifact_key AS key, artifact_revision AS revision, kind,
                       relative_path AS selector, content_sha256, size_bytes, accepted_revision, created_at
                FROM artifact_refs
                WHERE kind = ? AND artifact_key = ? AND artifact_revision = ?
                """,
                (artifact.kind.value, artifact.key, artifact.revision),
            ).fetchone()
            if row is not None:
                accepted.extend(decode_reference_rows(self.connection, [row]))
        selected_artifact_allocation = decode_row(artifact_allocation, ArtifactIdAllocationRow)
        return CheckpointMutationAllocation(
            allocation.project_revision,
            allocation.next_history_id,
            ArtifactRefId(selected_artifact_allocation.next_artifact_ref_id),
            tuple(accepted),
        )

    def read_live_order(self) -> tuple[WorkItemId, ...]:
        return tuple(
            decode_row(row, ItemIdRow).item_id
            for row in self.connection.execute(
                "SELECT item_id FROM work_items WHERE queue_position IS NOT NULL ORDER BY queue_position"
            ).fetchall()
        )

    def read_live_item_count(self) -> int:
        row = self.connection.execute(
            "SELECT COALESCE(MAX(queue_position), 0) AS live_item_count FROM work_items"
        ).fetchone()
        if row is None:
            raise StorageError(StorageErrorCode.INVALID_STATE, "Live queue allocation is unavailable.")
        return decode_row(row, LiveItemCountRow).live_item_count

    def read_created_proposal_item(self, work_item_id: WorkItemId) -> query_models.CreatedProposalItem | None:
        row = self.connection.execute(
            "SELECT item_id, state, queue_position FROM work_items WHERE item_id = ?", (work_item_id,)
        ).fetchone()
        return None if row is None else decode_row(row, query_models.CreatedProposalItem)

    def read_attempt_authority_status(self, attempt_id: AttemptId) -> query_models.AttemptAuthorityStatus | None:
        return read_attempt_authority_status(self.connection, attempt_id)

    def read_preparation_authority_status(
        self, work_item_id: WorkItemId
    ) -> query_models.PreparationAuthorityStatus | None:
        return read_preparation_authority_status(self.connection, work_item_id)

    def read_attempt_generation(self, attempt_id: AttemptId) -> int:
        row = self.connection.execute(
            "SELECT generation_high_water FROM attempt_lease_counters WHERE attempt_id = ?",
            (attempt_id,),
        ).fetchone()
        return 0 if row is None else decode_row(row, GenerationRow).generation_high_water

    def read_preparation_generation(self, work_item_id: WorkItemId) -> int:
        row = self.connection.execute(
            "SELECT generation_high_water FROM preparation_lease_counters WHERE item_id = ?",
            (work_item_id,),
        ).fetchone()
        return 0 if row is None else decode_row(row, GenerationRow).generation_high_water

    def commit(self, mutation: StoredStateMutation) -> DecisionResult[CommittedEffect, CommitFailureCode]:
        return self._commit(mutation, lambda facts: _persist_state_change(self.connection, facts, mutation))

    def commit_proposal(self, mutation: ProposalCreationMutation) -> DecisionResult[CommittedEffect, StaleWriteCode]:
        return self._commit(mutation, lambda _facts: create_proposal(self.connection, mutation))

    def commit_order(self, mutation: OrderMutation) -> DecisionResult[CommittedEffect, StaleWriteCode]:
        return self._commit(mutation, lambda _facts: _persist_order(self.connection, mutation.change))

    def _commit[Code: DecisionFailureCode](
        self,
        mutation: StoredStateMutation,
        persist_change: Callable[[_PersistenceFacts], DecisionFailure[Code] | None],
    ) -> DecisionResult[CommittedEffect, Code | StaleWriteCode]:
        item_ids, own_attempt_ids = _committed_effect_ids(self.connection, mutation)
        continuation_attempt_id = own_attempt_ids[0] if own_attempt_ids else None
        attempt_ids = _held_attempt_ids(self.connection, item_ids, own_attempt_ids)
        if continuation_attempt_id is None and mutation.receipt.transition.work_item_id is not None:
            row = self.connection.execute(
                "SELECT attempt_id FROM attempts WHERE item_id = ? AND state != 'done'",
                (mutation.receipt.transition.work_item_id,),
            ).fetchone()
            if row is not None:
                continuation_attempt_id = decode_row(row, AttemptIdRow).attempt_id
        if (failure := _persist(self.connection, mutation, persist_change)) is not None:
            return self._select(failure)
        if (
            continuation_attempt_id is None
            and isinstance(mutation, TransitionMutation)
            and isinstance(mutation.decision.change, decision_models.ActivationChange)
        ):
            continuation_attempt_id = mutation.decision.change.attempt
        match mutation:
            case AttemptAuthorityMutation(aggregate_scope=scope) | PreparationAuthorityMutation(aggregate_scope=scope):
                pass
            case ProposalCreationMutation():
                scope = hotspot_map.AggregateViewScope.BOARD_AND_MAP
            case (
                CancellationMutation()
                | CheckpointAcceptanceMutation()
                | CompletionAcceptanceMutation()
                | ConsolidationMutation()
                | OrderMutation()
                | RefreshBaseMutation()
                | ReviewSubmissionMutation()
                | TransitionMutation()
            ):
                scope = hotspot_map.aggregate_scope_for_action(mutation.receipt.action_kind)
            case _ as unreachable:
                assert_never(unreachable)
        return self._select(CommittedEffect(mutation.receipt, item_ids, attempt_ids, continuation_attempt_id, scope))


def accept_artifact_reference(
    database_path: Path,
    work_root: Path,
    published: ArtifactRef,
    accepted_at: datetime,
    ownership: artifact_identity.Ownership | None,
) -> DecisionResult[ArtifactReferenceAcceptance, StaleWriteCode]:
    """Accept and exactly reload one immutable artifact inside one write transaction."""
    with SQLiteWorkTransaction(database_path) as transaction:
        try:
            data = read_reference(work_root, published)
            if published.kind == work_models.ArtifactKind.BRIEF:
                brief = work_briefs.decode_canonical_accepted_brief(data)
                if isinstance(brief, work_brief_models.WorkBrief) and brief.exclusions:
                    owners = work_briefs.phasing_owners(brief)
                    definitions = read_brief_definitions(
                        transaction.connection, work_briefs.brief_definition_ids(brief, owners)
                    )
                    if (failure := work_briefs.check_brief_definitions(brief, owners, definitions)) is not None:
                        return transaction._select(
                            stale_write(f"Brief sources changed before acceptance. {failure.message}")
                        )
            result = write_artifact_reference(transaction.connection, published, accepted_at, ownership)
        except ArtifactError as error:
            match error.code:
                case ArtifactErrorCode.STORAGE_INVARIANT_VIOLATION:
                    code = StorageErrorCode.INVARIANT_VIOLATION
                case ArtifactErrorCode.STORAGE_IO_ERROR:
                    code = StorageErrorCode.IO_ERROR
                case _ as unreachable:
                    assert_never(unreachable)
            raise StorageError(code, str(error), retryable=False) from error
        if isinstance(result, DecisionFailure):
            return transaction._select(result)
        reloaded = read_artifact_reference_by_id(transaction.connection, result.reference.artifact_ref_id)
        if reloaded != result.reference:
            raise StorageError(
                StorageErrorCode.INVARIANT_VIOLATION,
                "The accepted artifact reference did not reload exactly.",
            )
        return transaction._select(result)
