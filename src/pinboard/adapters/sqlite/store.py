"""Compose the public SQLite store's read operations and write entry points.

Read methods own only their read connection. Write methods delegate to the
SQLite persistence owner, which owns transaction lifetime and effects. This
module never obtains time, reads artifact bytes directly, or invokes callbacks.
"""

import sqlite3
from collections.abc import Generator, Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import assert_never

import msgspec

from pinboard.adapters.sqlite import cancellation, design_notes, overview, pr_review
from pinboard.adapters.sqlite import consolidation as consolidation_storage
from pinboard.adapters.sqlite import hotspot_map as hotspot_map_storage
from pinboard.adapters.sqlite import initiatives as initiative_storage
from pinboard.adapters.sqlite import obligation_coverage as obligation_storage
from pinboard.adapters.sqlite import planning as planning_storage
from pinboard.adapters.sqlite import state as sqlite_state
from pinboard.adapters.sqlite.amendments import (
    REVIEW_BASIS_PREDICATE_SQL,
    read_amendment_facts,
    read_amendments_by_history,
    read_attempt_amendments,
)
from pinboard.adapters.sqlite.artifacts import (
    decode_reference_rows,
    read_artifact_reference,
    read_artifact_reference_by_id,
    read_artifact_references_by_ids,
    read_brief_artifact_reference,
    read_evidence_reference,
    read_latest_artifact_reference,
    read_latest_evidence_reference,
    read_owned_reference,
)
from pinboard.adapters.sqlite.authority import (
    read_attempt_authority_status,
    read_attempt_authority_statuses,
    read_preparation_authority_status,
    read_preparation_authority_statuses,
)
from pinboard.adapters.sqlite.brief_lineage import (
    read_brief_derivation_chain,
    read_brief_derivations_for_attempts,
    read_brief_review_binding,
    read_brief_review_bindings_for_attempts,
    upsert_brief_review_binding,
)
from pinboard.adapters.sqlite.database import (
    decode_row,
    open_database,
    read_operation,
    select_by_ids,
)
from pinboard.adapters.sqlite.decision_batches import read_decision_batches, read_landing_decisions
from pinboard.adapters.sqlite.decision_reads import (
    pending_checkpoint_rebinds,
    read_current_snapshot,
    read_selected_decision_facts,
)
from pinboard.adapters.sqlite.dependencies import read_accepted_checkpoints
from pinboard.adapters.sqlite.errors import StorageError, StorageErrorCode
from pinboard.adapters.sqlite.lifecycle import (
    NonterminalAttemptContextSelection,
    OpenAttemptRow,
    TerminalAttemptContextSelection,
    current_definition_anchor,
    decode_definition_revision,
    read_attempt_context,
    read_branch_owners,
    read_brief_definitions,
    read_current_definitions,
    read_definition_histories,
    read_history_receipts_by_ids,
    read_item_closure,
    read_item_released_hold_views,
    read_item_status,
    read_item_unblockers,
    read_latest_checkpoint_acceptance,
    read_parallel_preview_lifecycle,
    read_receipts_at_revisions,
    read_recorded_pause_reasons,
    read_released_holds_by_history_ids,
    read_selected_dependency_states,
    reject_damaged_pause_receipt,
)
from pinboard.adapters.sqlite.lifecycle import (
    read_item_definition as select_item_definition,
)
from pinboard.adapters.sqlite.lifecycle import (
    read_item_definition_history as select_item_definition_history,
)
from pinboard.adapters.sqlite.models import (
    AttemptIdRow,
    CandidateSnapshotAttemptRow,
    HistoryIdRow,
    ItemIdRow,
    OpenMode,
    ProjectRevisionRow,
    StateCountRow,
)
from pinboard.adapters.sqlite.persistence import SQLiteWorkTransaction
from pinboard.adapters.sqlite.persistence import accept_artifact_reference as persist_artifact_reference
from pinboard.adapters.sqlite.proposals import (
    read_proposals_by_ids,
)
from pinboard.adapters.sqlite.replacements import read_current_replacements
from pinboard.application import (
    amendments,
    artifact_identity,
    cancellation_models,
    candidate_snapshots,
    consolidation_models,
    history_archives,
    initiative_records,
    landing_decisions,
    obligation_coverage,
    planning,
    queries,
    query_models,
    roadmap,
    stored_state,
    work_briefs,
)
from pinboard.application.artifacts import ArtifactRef, BriefArtifactRef
from pinboard.application.candidate_identity import WORKING_TREE_CANDIDATE_PREFIX
from pinboard.application.ports import ArtifactReferenceAcceptance, StaleWriteCode
from pinboard.application.project_export import ProjectExportState
from pinboard.domain import consolidation, decision_models, history, work_models
from pinboard.domain import initiatives as initiative_models
from pinboard.domain.errors import (
    DecisionFailure,
    DecisionFailureCode,
    DecisionResult,
    EffectDisposition,
    FailureDetails,
    FailureFact,
    FailureMismatch,
    RetryDisposition,
)
from pinboard.domain.identifiers import (
    ArtifactRefId,
    AttemptId,
    CheckpointId,
    HistoryId,
    LeaseId,
    ProposalId,
    WorkItemId,
)
from pinboard.domain.ledger import LedgerSnapshot


class _ItemUpdatedAtRow(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    item_id: WorkItemId
    updated_at: datetime


class _IntegrationItemRow(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    item_id: WorkItemId
    state: stored_state.StoredWorkItemState
    subject_revision: int


class _IntegrationAttemptRow(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    attempt_id: AttemptId
    candidate_revision: str | None


class _SelectedAttemptLinkRow(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    item_id: WorkItemId
    attempt_id: AttemptId
    state: work_models.AttemptState
    subject_revision: int


def _read_archive_projections(
    connection: sqlite3.Connection,
    attempt_ids: tuple[AttemptId, ...],
    selected_attempt_records: dict[AttemptId, stored_state.StoredAttempt],
) -> dict[AttemptId, tuple[stored_state.ArtifactReference, stored_state.ArchiveHistoryFacts]]:
    archive_references = {
        owner.attempt_id: value
        for value in decode_reference_rows(
            connection,
            select_by_ids(
                connection,
                """SELECT artifact_refs.artifact_ref_id, artifact_key AS key, artifact_revision AS revision, kind,
                          relative_path AS selector, content_sha256, size_bytes, accepted_revision, created_at
                   FROM artifact_ownership JOIN artifact_refs USING (artifact_ref_id) WHERE ownership_json IN ({ids})""",
                tuple(
                    artifact_identity.canonical_ownership(
                        artifact_identity.AttemptMembership(value, artifact_identity.AttemptRole.ARCHIVE)
                    )
                    for value in attempt_ids
                ),
            ),
        )
        for owner in value.owners
        if isinstance(owner, artifact_identity.AttemptMembership)
        and owner.role == artifact_identity.AttemptRole.ARCHIVE
    }
    archived_attempt_ids = tuple(value for value in attempt_ids if value in archive_references)
    # Read candidate references; the shared selector preserves exact links and original ownership.
    archive_sources = decode_reference_rows(
        connection,
        select_by_ids(
            connection,
            """SELECT artifact_ref_id, artifact_key AS key, artifact_revision AS revision, kind,
                      relative_path AS selector, content_sha256, size_bytes, accepted_revision, created_at
               FROM artifact_refs WHERE artifact_ref_id IN (
                   SELECT artifact_ref_id FROM artifact_ownership WHERE attempt_id IN ({ids})
               ) ORDER BY artifact_ref_id""",
            archived_attempt_ids,
        ),
    )
    # Subject text supplies candidates; the shared selector resolves receipt-family ownership.
    archive_history_ids = tuple(
        decode_row(row, HistoryIdRow).history_id
        for row in select_by_ids(
            connection,
            "SELECT history_id FROM transition_history WHERE subject_id IN ({ids}) ORDER BY history_id",
            archived_attempt_ids,
        )
    )
    archive_receipts = tuple(read_history_receipts_by_ids(connection, archive_history_ids).values())
    archive_definitions = tuple(
        decode_definition_revision(row)
        for row in select_by_ids(
            connection,
            """SELECT item_id, definition_revision AS revision, definition_digest AS digest,
                      definition_json, reason, source_task_id, before_digest, after_digest,
                      accepted_project_revision, accepted_at
               FROM work_item_definition_revisions WHERE item_id IN ({ids}) ORDER BY item_id, definition_revision""",
            tuple(dict.fromkeys(selected_attempt_records[value].item_id for value in archived_attempt_ids)),
        )
    )
    return {
        attempt_id: (
            archive_references[attempt_id],
            history_archives.select_archive_facts(
                selected_attempt_records[attempt_id], archive_sources, archive_receipts, archive_definitions
            ),
        )
        for attempt_id in archived_attempt_ids
    }


def _read_selected_attempts(
    connection: sqlite3.Connection, attempt_ids: tuple[AttemptId, ...]
) -> dict[AttemptId, stored_state.StoredAttempt]:
    return {
        attempt.attempt_id: attempt
        for attempt in (
            decode_row(row, stored_state.StoredAttempt)
            for row in select_by_ids(
                connection,
                """SELECT attempt_id, item_id, state, branch, base_revision, provenance,
                          brief_artifact_ref_id, result_artifact_ref_id, candidate_revision,
                          candidate_recorded_at, accepted_scope_revision, accepted_scope_digest,
                          subject_revision, recorded_at, updated_at
                   FROM attempts WHERE attempt_id IN ({ids})""",
                attempt_ids,
            )
        )
    }


def _read_generated_view_facts(  # noqa: PLR0915 - one selected read of every projection a view refresh renders
    connection: sqlite3.Connection,
    item_ids: tuple[WorkItemId, ...],
    attempt_ids: tuple[AttemptId, ...],
    history_ids: tuple[HistoryId, ...],
    now: datetime,
) -> query_models.GeneratedViewFacts:
    project_row = connection.execute("SELECT revision FROM project_meta WHERE singleton = 1").fetchone()
    if project_row is None:
        raise StorageError(StorageErrorCode.INVALID_STATE, "Project metadata is missing.")
    project_revision = decode_row(project_row, ProjectRevisionRow).revision
    selected_attempt_records = _read_selected_attempts(connection, attempt_ids)
    view_item_ids = item_ids
    # A held attempt's view carries its item's hold sentence, so its item is projected even when that item's own
    # view is not refreshed.
    item_ids = tuple(
        dict.fromkeys(
            (
                *item_ids,
                *(
                    attempt.item_id
                    for attempt in selected_attempt_records.values()
                    if attempt.state in {work_models.AttemptState.PAUSED, work_models.AttemptState.BLOCKED}
                ),
            )
        )
    )
    selected_items = {
        item.item_id: item
        for item in (
            decode_row(row, stored_state.StoredWorkItem)
            for row in select_by_ids(
                connection,
                """SELECT item_id, state, timing, source, outcome_evidence, next_action, notes,
                          subject_revision, recorded_at, updated_at, queue_position
                   FROM work_items WHERE item_id IN ({ids})""",
                item_ids,
            )
        )
    }
    selected_definitions = read_current_definitions(connection, item_ids)
    selected_dependencies = read_selected_dependency_states(connection, item_ids)
    accepted = read_accepted_checkpoints(
        connection, (value.target for values in selected_dependencies.values() for value in values)
    )
    live_item_ids = tuple(
        item_id
        for item_id in item_ids
        if item_id in selected_items and stored_state.live_work_state(selected_items[item_id].state) is not None
    )
    attempt_links = tuple(
        decode_row(row, _SelectedAttemptLinkRow)
        for row in select_by_ids(
            connection,
            """SELECT item_id, attempt_id, state, subject_revision FROM attempts INDEXED BY one_live_attempt_per_item
               WHERE item_id IN ({ids}) AND state != 'done'""",
            live_item_ids,
        )
    )
    selected_attempts = {link.item_id: link.attempt_id for link in attempt_links}
    batches = read_decision_batches(connection, selected_attempts.values())
    pause_reasons = read_recorded_pause_reasons(
        connection, ((link.attempt_id, link.state, link.subject_revision) for link in attempt_links)
    )
    proposal_ids = tuple(
        dict.fromkeys(
            ProposalId(proposal_id)
            for item_id in live_item_ids
            for proposal_id in (item_id, *(value.dependency_id for value in selected_dependencies.get(item_id, ())))
        )
    )
    selected_proposals_by_id = read_proposals_by_ids(connection, proposal_ids)
    selected_preparations = read_preparation_authority_statuses(connection, live_item_ids)
    replacements, dispositions = read_current_replacements(connection, live_item_ids)
    held = read_item_unblockers(connection, live_item_ids)
    replacements_by_item = {value.affected_item: value for value in replacements}
    dispositions_by_item = {value.affected_item: value for value in dispositions}
    review_history_by_item = sqlite_state.read_review_history_for_items(connection, item_ids)
    item_released_holds = read_item_released_hold_views(connection, view_item_ids)
    item_notes = design_notes.read_latest_metadata(connection, view_item_ids)
    items: list[query_models.ItemProjectionFacts] = []
    for item_id in item_ids:
        item = selected_items.get(item_id)
        definition = selected_definitions.get(item_id)
        if item is None or definition is None:
            raise StorageError(StorageErrorCode.INVALID_STATE, "An affected item projection is missing.")
        dependency_rows = selected_dependencies.get(item_id, ())
        dependencies = tuple(value.target for value in dependency_rows)
        live_state = stored_state.live_work_state(item.state)
        projected: query_models.OverviewItem | None = None
        if live_state is not None:
            attempt_id = selected_attempts.get(item_id)
            item_proposal_ids = tuple(
                dict.fromkeys(
                    (ProposalId(item_id), *(ProposalId(work_models.dependency_item(value)) for value in dependencies))
                )
            )
            selected_proposals = tuple(
                proposal
                for proposal_id in item_proposal_ids
                if (proposal := selected_proposals_by_id.get(proposal_id)) is not None
            )
            projected = queries.project_item_overview(
                query_models.ItemOverviewFacts(
                    work_models.WorkItem(
                        item.item_id,
                        live_state,
                        item.timing.value if item.timing is not None else None,
                        dependencies,
                        attempt_id,
                        item.source,
                        item.next_action,
                        item.notes,
                        item.queue_position,
                        item.outcome_evidence,
                        unblocker=held.get(item_id),
                    ),
                    tuple((value.target, stored_state.prerequisite_outcome(value.state)) for value in dependency_rows),
                    accepted,
                    current_definition_anchor(definition),
                    selected_proposals,
                    selected_preparations.get(item_id),
                    replacements_by_item.get(item_id),
                    dispositions_by_item.get(item_id),
                ),
                now,
            )
        items.append(
            query_models.ItemProjectionFacts(
                item,
                dependencies,
                projected,
                definition,
                review_history_by_item.get(item_id, ()),
                None if (attempt_id := selected_attempts.get(item_id)) is None else pause_reasons.get(attempt_id),
                None if attempt_id is None else batches.get(attempt_id),
                item_released_holds.get(item_id, ()),
                item_notes.get(item_id),
            )
        )
    holds = {value.work_item.item_id: value.overview.hold for value in items if value.overview is not None}
    items = [value for value in items if value.work_item.item_id in view_item_ids]
    brief_references = read_artifact_references_by_ids(
        connection,
        tuple(
            attempt.brief_artifact_ref_id
            for attempt in selected_attempt_records.values()
            if attempt.state != work_models.AttemptState.DONE
        ),
    )
    archives = _read_archive_projections(connection, attempt_ids, selected_attempt_records)
    parent_states = {
        decode_row(row, _IntegrationItemRow).item_id: decode_row(row, _IntegrationItemRow).state
        for row in select_by_ids(
            connection,
            "SELECT item_id, state, subject_revision FROM work_items WHERE item_id IN ({ids})",
            tuple(attempt.item_id for attempt in selected_attempt_records.values()),
        )
    }
    attempt_amendments = read_attempt_amendments(connection, attempt_ids, current_only=False)
    attempts: list[query_models.AttemptProjectionFacts] = []
    for attempt_id in attempt_ids:
        attempt = selected_attempt_records.get(attempt_id)
        if attempt is None:
            raise StorageError(StorageErrorCode.INVALID_STATE, "An affected attempt projection is missing.")
        reference = brief_references.get(attempt.brief_artifact_ref_id)
        attempts.append(
            query_models.AttemptProjectionFacts(
                attempt,
                parent_states[attempt.item_id],
                None
                if attempt.state == work_models.AttemptState.DONE
                or reference is None
                or reference.kind != work_models.ArtifactKind.BRIEF
                else BriefArtifactRef(
                    reference.key,
                    reference.revision,
                    reference.selector,
                    reference.content_sha256,
                    reference.size_bytes,
                    reference.kind,
                ),
                archives.get(attempt_id),
                holds.get(attempt.item_id)
                if attempt.state in {work_models.AttemptState.PAUSED, work_models.AttemptState.BLOCKED}
                else None,
                attempt_amendments.get(attempt_id, ()),
            )
        )
    selected_receipts = read_history_receipts_by_ids(connection, history_ids)
    released_holds_by_history = read_released_holds_by_history_ids(connection, history_ids)
    receipts = tuple(
        query_models.HistoryProjectionFacts(receipt, released_holds_by_history.get(history_id, ()))
        for history_id in history_ids
        if (receipt := selected_receipts.get(history_id)) is not None
    )
    if len(receipts) != len(history_ids):
        raise StorageError(StorageErrorCode.INVALID_STATE, "An affected history projection is missing.")
    return query_models.GeneratedViewFacts(
        project_revision,
        tuple(items),
        tuple(attempts),
        receipts,
        tuple(read_amendments_by_history(connection, history_ids).values()),
    )


def _read_overview_proposals(
    connection: sqlite3.Connection, snapshot: LedgerSnapshot
) -> tuple[stored_state.StoredProposal, ...]:
    proposal_ids = tuple(
        dict.fromkeys(
            ProposalId(item_id)
            for item in snapshot.items
            for item_id in (item.work_item_id, *(work_models.dependency_item(value) for value in item.depends_on))
        )
    )
    selected = read_proposals_by_ids(connection, proposal_ids)
    return tuple(proposal for proposal_id in proposal_ids if (proposal := selected.get(proposal_id)) is not None)


def _read_live_portfolio_facts(
    connection: sqlite3.Connection, snapshot: LedgerSnapshot
) -> query_models.LivePortfolioFacts:
    """Add live items' stored change times and preparation authority statuses to one live snapshot."""

    item_times = tuple(
        decode_row(row, _ItemUpdatedAtRow)
        for row in connection.execute(
            "SELECT item_id, updated_at FROM work_items WHERE queue_position IS NOT NULL ORDER BY queue_position"
        ).fetchall()
    )
    preparations = read_preparation_authority_statuses(connection, tuple(item.work_item_id for item in snapshot.items))
    return query_models.LivePortfolioFacts(
        snapshot,
        _read_overview_proposals(connection, snapshot),
        tuple(
            preparation for item in snapshot.items if (preparation := preparations.get(item.work_item_id)) is not None
        ),
        tuple((row.item_id, row.updated_at) for row in item_times),
    )


def _read_live_board_records(
    connection: sqlite3.Connection, work_root: Path, now: datetime
) -> query_models.LiveBoardRecords:
    snapshot = read_current_snapshot(
        connection,
        work_root,
        now,
        include_proposals=False,
        include_action_authorities=False,
        include_pause_reasons=False,
    )
    return query_models.LiveBoardRecords(
        _read_live_portfolio_facts(connection, snapshot),
        _read_board_records(connection, snapshot),
        roadmap.project(initiative_storage.read_roadmap(connection, now)),
    )


def _read_board_records(connection: sqlite3.Connection, snapshot: LedgerSnapshot) -> query_models.BoardRecords:
    """Select the open attempts' and live items' board records with set queries over existing keys and indexes.

    Open attempts come from the live-attempt partial index; their current brief references, latest receipts,
    checkpoint acceptances and review-state snapshot references are each one batched keyed read. Definition
    histories are read by primary key for the live items only.
    """

    attempts: list[tuple[OpenAttemptRow, query_models.NonterminalAttemptState]] = []
    for row in connection.execute(
        """
        SELECT attempt_id, item_id, state, branch, base_revision, accepted_scope_revision,
               accepted_scope_digest, candidate_revision, candidate_recorded_at, brief_artifact_ref_id,
               subject_revision
        FROM attempts INDEXED BY one_live_attempt_per_item
        WHERE state != 'done'
        ORDER BY item_id
        """
    ).fetchall():
        attempt = decode_row(row, OpenAttemptRow)
        open_state = queries.open_attempt_state(attempt.state)
        if open_state is None:
            raise StorageError(StorageErrorCode.INVALID_STATE, "The live-attempt index selected a finished attempt.")
        attempts.append((attempt, open_state))
    attempt_ids = tuple(attempt.attempt_id for attempt, _state in attempts)
    batches = read_decision_batches(connection, attempt_ids)
    briefs = read_artifact_references_by_ids(
        connection, tuple(attempt.brief_artifact_ref_id for attempt, _ in attempts)
    )
    attempt_amendments = read_attempt_amendments(connection, attempt_ids, current_only=False)
    recorded_amendments = {value.history_id: value for values in attempt_amendments.values() for value in values}
    receipts = read_receipts_at_revisions(
        connection,
        (
            *(attempt.subject_revision for attempt, _state in attempts),
            *(value.prior_attempt_revision for value in recorded_amendments.values()),
        ),
    )
    acceptances = sqlite_state.read_checkpoint_receipts(connection, attempt_ids)
    snapshot_keys = {
        attempt.attempt_id: candidate_snapshots.candidate_snapshot_artifact_key(
            str(attempt.attempt_id), attempt.candidate_revision, attempt.candidate_recorded_at.isoformat()
        )
        for attempt, open_state in attempts
        if open_state == work_models.AttemptState.REVIEW
        and attempt.candidate_revision is not None
        and attempt.candidate_recorded_at is not None
    }
    snapshots: dict[str, stored_state.ArtifactReference] = {}
    for reference in decode_reference_rows(
        connection,
        select_by_ids(
            connection,
            """SELECT artifact_ref_id, artifact_key AS key, artifact_revision AS revision, kind,
                      relative_path AS selector, content_sha256, size_bytes, accepted_revision, created_at
               FROM artifact_refs WHERE kind = 'evidence' AND artifact_key IN ({ids})""",
            snapshot_keys.values(),
        ),
    ):
        if (current := snapshots.get(reference.key)) is None or current.revision < reference.revision:
            snapshots[reference.key] = reference
    records: list[query_models.BoardAttemptRecords] = []
    for attempt, open_state in attempts:
        brief = briefs.get(attempt.brief_artifact_ref_id)
        if brief is None or brief.kind != work_models.ArtifactKind.BRIEF:
            raise StorageError(StorageErrorCode.INVALID_STATE, "An open attempt has no accepted brief reference.")
        snapshot_key = snapshot_keys.get(attempt.attempt_id)
        records.append(
            query_models.BoardAttemptRecords(
                attempt.attempt_id,
                attempt.item_id,
                open_state,
                attempt.branch,
                attempt.base_revision,
                attempt.accepted_scope_revision,
                attempt.accepted_scope_digest,
                attempt.candidate_revision,
                brief,
                amendments.condition_receipt(attempt.subject_revision, receipts, recorded_amendments),
                tuple(reversed(acceptances.get(attempt.attempt_id, ()))),
                None if snapshot_key is None else snapshots.get(snapshot_key),
                batches.get(attempt.attempt_id),
                attempt_amendments.get(attempt.attempt_id, ()),
            )
        )
    histories = read_definition_histories(connection, tuple(item.work_item_id for item in snapshot.items))
    return query_models.BoardRecords(
        tuple(records),
        tuple(query_models.BoardDefinitionHistory(item_id, revisions) for item_id, revisions in histories.items()),
    )


def _read_attempt_inspection_facts(
    connection: sqlite3.Connection,
    work_root: Path,
    attempt_id: AttemptId,
) -> query_models.AttemptContextFacts | query_models.DamagedTransitionReceipt | None:
    selected = read_attempt_context(connection, attempt_id)
    if selected is None:
        return None
    match selected:
        case TerminalAttemptContextSelection():
            return query_models.TerminalAttemptContextFacts(
                selected.project_revision,
                selected.attempt_id,
                selected.item_id,
                selected.item_state,
            )
        case NonterminalAttemptContextSelection():
            if isinstance(selected.pause_reason, query_models.DamagedTransitionReceipt):
                return selected.pause_reason
            reference = read_brief_artifact_reference(connection, selected.brief_artifact_ref_id)
            if reference is None:
                raise StorageError(
                    StorageErrorCode.INVALID_STATE,
                    "The selected nonterminal attempt has no accepted brief reference.",
                )
            replacements, dispositions = read_current_replacements(connection, (selected.item_id,))
            replacement = next(
                (value for value in replacements if value.status == work_models.PlannedReplacementStatus.CURRENT),
                None,
            )
            return query_models.NonterminalAttemptContextFacts(
                selected.project_revision,
                selected.attempt_id,
                selected.subject_revision,
                selected.item_id,
                selected.state,
                selected.branch,
                selected.base_revision,
                selected.accepted_scope_revision,
                selected.accepted_scope_digest,
                selected.candidate_revision,
                selected.brief_artifact_ref_id,
                replace(
                    selected.work_item,
                    current_replacement_revision=None if replacement is None else replacement.relation_revision,
                    replacement_resolved=replacement is None or bool(dispositions),
                ),
                reference,
                selected.pause_reason,
                read_decision_batches(connection, (selected.attempt_id,)).get(selected.attempt_id),
                read_amendment_facts(connection, selected.attempt_id, selected.work_item.work_item_id),
                selected.attempt_id in pending_checkpoint_rebinds(connection, work_root, (selected.attempt_id,)),
                brief_review_binding=read_brief_review_binding(connection, selected.brief_artifact_ref_id),
            )
        case _ as unreachable:
            assert_never(unreachable)


def _read_attempt_context_facts(
    connection: sqlite3.Connection,
    work_root: Path,
    attempt_id: AttemptId,
) -> query_models.AttemptContextFacts | None:
    """Read one attempt context for decision reads, which reject a damaged pause receipt as invalid state."""

    selected = _read_attempt_inspection_facts(connection, work_root, attempt_id)
    if isinstance(selected, query_models.DamagedTransitionReceipt):
        reject_damaged_pause_receipt(selected)
    return selected


def _read_candidate_snapshot_context_facts(
    connection: sqlite3.Connection,
    attempt_id: AttemptId,
    closing_candidate_revision: str | None,
) -> query_models.CandidateSnapshotContextFacts | None:
    attempt_row = connection.execute(
        """
        SELECT attempt_id, item_id, state, branch, base_revision,
               candidate_revision, candidate_recorded_at
        FROM attempts WHERE attempt_id = ?
        """,
        (attempt_id,),
    ).fetchone()
    if attempt_row is None:
        return None
    attempt = decode_row(attempt_row, CandidateSnapshotAttemptRow)
    if attempt.candidate_revision is None or attempt.candidate_recorded_at is None:
        return None
    artifact_key = candidate_snapshots.candidate_snapshot_artifact_key(
        str(attempt.attempt_id),
        attempt.candidate_revision if closing_candidate_revision is None else closing_candidate_revision,
        attempt.candidate_recorded_at.isoformat(),
    )
    reference = read_latest_artifact_reference(
        connection,
        work_models.ArtifactKind.EVIDENCE,
        artifact_key,
    )
    if reference is None:
        if closing_candidate_revision is not None:
            return None
        raise StorageError(
            StorageErrorCode.INVALID_STATE,
            "The protected candidate has no accepted snapshot artifact.",
        )
    history_row = connection.execute(
        """
        SELECT history_id FROM transition_history
        WHERE project_revision = ?
        """,
        (reference.accepted_revision,),
    ).fetchone()
    if history_row is None:
        raise StorageError(StorageErrorCode.INVALID_STATE, "Candidate snapshot receipt is missing.")
    history_id = decode_row(history_row, HistoryIdRow).history_id
    receipt = sqlite_state.read_history_receipt(connection, history_id)
    if receipt is None or receipt.artifact_ref_id is None:
        raise StorageError(StorageErrorCode.INVALID_STATE, "Candidate snapshot receipt is incomplete.")
    if receipt.artifact_ref_id != reference.artifact_ref_id:
        raise StorageError(
            StorageErrorCode.INVALID_STATE,
            "Candidate snapshot receipt names a different artifact reference.",
        )
    return query_models.CandidateSnapshotContextFacts(
        attempt.attempt_id,
        attempt.item_id,
        attempt.state,
        attempt.branch,
        attempt.base_revision,
        attempt.candidate_revision,
        attempt.candidate_recorded_at,
        receipt,
        reference,
    )


class _CorrectionReturnCountRow(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    correction_return_count: int


def _count_correction_returns(connection: sqlite3.Connection, attempt_id: AttemptId) -> int:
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


_SNAPSHOT_SUBMISSION_PREDICATE_SQL = "action_kind IN ('submit-review', 'refresh-base')"


def _read_returned_candidate_snapshot(
    connection: sqlite3.Connection,
    attempt_id: AttemptId,
    item_id: WorkItemId,
    correction_receipt: stored_state.StoredTransitionReceipt,
) -> query_models.HistoricalCandidateSnapshotFacts | None:
    # shortcut: v7 walks intervening revision-index entries; revisit when focused recovery is noticeably slow.
    submission_row = connection.execute(
        f"""SELECT history_id FROM transition_history
           WHERE subject_id = ? AND {_SNAPSHOT_SUBMISSION_PREDICATE_SQL} AND project_revision < ?
           ORDER BY project_revision DESC LIMIT 1""",
        (attempt_id, correction_receipt.project_revision),
    ).fetchone()
    if submission_row is None:
        return None
    return _read_historical_submission(
        connection, attempt_id, item_id, decode_row(submission_row, HistoryIdRow).history_id
    )


def _read_historical_submission(
    connection: sqlite3.Connection, attempt_id: AttemptId, item_id: WorkItemId, history_id: HistoryId
) -> query_models.HistoricalCandidateSnapshotFacts | None:
    submission = sqlite_state.read_history_receipt(connection, history_id)
    if submission is None or submission.artifact_ref_id is None:
        return None
    reference = read_artifact_reference_by_id(connection, submission.artifact_ref_id)
    if reference is None:
        return None
    return query_models.HistoricalCandidateSnapshotFacts(attempt_id, item_id, submission, reference)


_PRIOR_SUBMISSION_LIMIT = 5


def _read_latest_correction_receipt(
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


def _read_diff_shape_context_facts(
    connection: sqlite3.Connection,
    attempt_id: AttemptId,
    correction_history_id: HistoryId | None,
) -> query_models.DiffShapeContextFacts | None:
    row = connection.execute("SELECT item_id FROM attempts WHERE attempt_id = ?", (attempt_id,)).fetchone()
    if row is None:
        return None
    item_id = decode_row(row, ItemIdRow).item_id
    correction_return_count = _count_correction_returns(connection, attempt_id)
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
            candidate_snapshot = _read_returned_candidate_snapshot(connection, attempt_id, item_id, correction_receipt)
            if candidate_snapshot is not None:
                prior_submission_snapshots = _read_review_submission_window(
                    connection, attempt_id, item_id, candidate_snapshot.receipt, _PRIOR_SUBMISSION_LIMIT
                )
                prior_return = _read_latest_correction_receipt(connection, attempt_id, correction_receipt.history_id)
                if (
                    prior_return is not None
                    and prior_return.project_revision < candidate_snapshot.receipt.project_revision
                ):
                    returned_candidate_snapshot = _read_returned_candidate_snapshot(
                        connection, attempt_id, item_id, prior_return
                    )
        else:
            candidate_snapshot = None
    else:
        try:
            candidate_snapshot = _read_candidate_snapshot_context_facts(connection, attempt_id, None)
        except StorageError as error:
            if error.code != StorageErrorCode.INVALID_STATE:
                raise
            candidate_snapshot = None
        if candidate_snapshot is not None:
            prior_submission_snapshots = _read_review_submission_window(
                connection, attempt_id, item_id, candidate_snapshot.receipt, _PRIOR_SUBMISSION_LIMIT
            )
            latest_return = _read_latest_correction_receipt(
                connection, attempt_id, candidate_snapshot.receipt.history_id
            )
            if (
                latest_return is not None
                and latest_return.project_revision < candidate_snapshot.receipt.project_revision
            ):
                returned_candidate_snapshot = _read_returned_candidate_snapshot(
                    connection, attempt_id, item_id, latest_return
                )
    return query_models.DiffShapeContextFacts(
        candidate_snapshot,
        prior_submission_snapshots,
        returned_candidate_snapshot,
        correction_return_count,
    )


def _read_review_submission_window(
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
          AND {_SNAPSHOT_SUBMISSION_PREDICATE_SQL} AND {REVIEW_BASIS_PREDICATE_SQL}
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
            facts = _read_historical_submission(connection, attempt_id, item_id, history_id)
            if facts is None:
                return None
            selected.append(facts)
    except StorageError as error:
        if error.code == StorageErrorCode.INVALID_STATE:
            return None
        raise
    return tuple(selected)


def _read_continued_completion_submission(
    connection: sqlite3.Connection, attempt: query_models.NonterminalAttemptContextFacts
) -> query_models.ContinuedCompletionSubmission | None:
    if attempt.state not in {work_models.AttemptState.ACTIVE, work_models.AttemptState.PAUSED}:
        return None
    receipts = tuple(
        decode_row(row, HistoryIdRow).history_id
        for row in connection.execute(
            f"""
            SELECT history_id FROM transition_history INDEXED BY review_basis_history_by_subject
            WHERE subject_id = ? AND (action_kind = 'resume') = 0
              AND {REVIEW_BASIS_PREDICATE_SQL}
            ORDER BY history_id DESC LIMIT 2
            """,
            (attempt.attempt_id,),
        )
    )
    if len(receipts) != 2:
        return None
    acceptance_id, submission_id = receipts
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
    if acceptance is None or acceptance.action_kind not in {
        decision_models.ActionKind.ACCEPT_REVIEW_AND_CONTINUE,
        decision_models.ActionKind.ACCEPT_CHECKPOINT,
    }:
        return None
    submission = sqlite_state.read_history_receipt(connection, submission_id)
    if (
        submission is None
        or submission.action_kind
        not in {
            decision_models.ActionKind.SUBMIT_REVIEW,
            decision_models.ActionKind.REFRESH_BASE,
        }
        or submission.artifact_ref_id is None
    ):
        return None
    reference = read_artifact_reference_by_id(connection, submission.artifact_ref_id)
    if reference is None:
        return None
    review_row = connection.execute(
        """
        SELECT artifact_ref_id, artifact_key AS key, artifact_revision AS revision, kind,
               relative_path AS selector, content_sha256, size_bytes, accepted_revision, created_at
        FROM artifact_ownership INDEXED BY artifact_ownership_by_attempt
        JOIN artifact_refs USING (artifact_ref_id)
        WHERE attempt_id = ? AND artifact_refs.kind = 'evidence'
          AND artifact_key GLOB 'candidate-review-*' AND accepted_revision > ? AND accepted_revision < ?
        ORDER BY artifact_ref_id DESC LIMIT 1
        """,
        (attempt.attempt_id, submission.project_revision, acceptance.project_revision),
    ).fetchone()
    ready_review = None if review_row is None else decode_reference_rows(connection, [review_row])[0]
    return query_models.ContinuedCompletionSubmission(
        acceptance,
        query_models.HistoricalCandidateSnapshotFacts(attempt.attempt_id, attempt.work_item_id, submission, reference),
        ready_review,
    )


def _read_integration_facts(
    connection: sqlite3.Connection,
    item_id: WorkItemId,
) -> query_models.IntegrationFacts | None:
    """Read the keyed and indexed facts an integration check selects its reviewed candidate from.

    The read touches the item row, its live attempt or a completion's closing attempt,
    the receipt at a terminal item's subject revision, the live attempt's latest
    checkpoint acceptance and its package reference, and one candidate snapshot.
    """

    project_row = connection.execute("SELECT revision FROM project_meta WHERE singleton = 1").fetchone()
    if project_row is None:
        raise StorageError(StorageErrorCode.INVALID_STATE, "Project metadata is missing.")
    item_row = connection.execute(
        "SELECT item_id, state, subject_revision FROM work_items WHERE item_id = ?",
        (item_id,),
    ).fetchone()
    if item_row is None:
        return None
    item = decode_row(item_row, _IntegrationItemRow)
    current_attempt = None
    closure_action = None
    closing_attempt = None
    if stored_state.live_work_state(item.state) is None:
        closure = read_item_closure(connection, item.item_id, item.subject_revision)
        if closure is not None:
            closure_action = closure.action_kind
            closing = closure.closing_attempt
            closing_attempt = (
                None
                if closing is None
                else query_models.IntegrationClosingAttemptFacts(
                    closing.attempt_id,
                    closing.candidate_revision,
                    None
                    if closing.candidate_revision is None
                    else _read_candidate_snapshot_context_facts(
                        connection, closing.attempt_id, closing.candidate_revision
                    ),
                )
            )
    else:
        attempt_row = connection.execute(
            """
            SELECT attempt_id, candidate_revision
            FROM attempts INDEXED BY one_live_attempt_per_item
            WHERE item_id = ? AND state != 'done'
            """,
            (item.item_id,),
        ).fetchone()
        if attempt_row is not None:
            attempt = decode_row(attempt_row, _IntegrationAttemptRow)
            checkpoint = read_latest_checkpoint_acceptance(connection, attempt.attempt_id)
            current_attempt = query_models.IntegrationLiveAttemptFacts(
                attempt.attempt_id,
                attempt.candidate_revision,
                None
                if attempt.candidate_revision is None
                else _read_candidate_snapshot_context_facts(connection, attempt.attempt_id, None),
                None
                if checkpoint is None
                else query_models.IntegrationCheckpointFacts(
                    checkpoint,
                    None
                    if checkpoint.artifact_ref_id is None
                    else read_artifact_reference_by_id(connection, checkpoint.artifact_ref_id),
                ),
            )
    return query_models.IntegrationFacts(
        decode_row(project_row, ProjectRevisionRow).revision,
        item.item_id,
        item.state,
        current_attempt,
        closure_action,
        closing_attempt,
    )


@dataclass(frozen=True, slots=True)
class SQLiteReviewJobSnapshot:
    connection: sqlite3.Connection
    work_root: Path
    collect_diff_shape_evidence: bool

    def read_review_job_context(
        self,
        attempt_id: AttemptId,
        checkpoint_history_id: HistoryId | None,
        correction_history_id: HistoryId | None,
        result_sha256: str | None,
        review_sha256: str | None,
    ) -> query_models.ReviewJobContextFacts | None:
        connection = self.connection
        attempt = _read_attempt_context_facts(connection, self.work_root, attempt_id)
        if attempt is None:
            return None
        candidate_snapshot = _read_candidate_snapshot_context_facts(connection, attempt_id, None)
        candidate_review_reference = None
        if (
            isinstance(attempt, query_models.NonterminalAttemptContextFacts)
            and attempt.candidate_revision is not None
            and candidate_snapshot is not None
            and result_sha256 is not None
            and review_sha256 is not None
        ):
            candidate_review_reference = read_artifact_reference(
                connection,
                work_models.ArtifactKind.EVIDENCE,
                work_briefs.candidate_review_key(
                    str(attempt.attempt_id),
                    attempt.candidate_revision,
                    candidate_snapshot.reference.content_sha256,
                    attempt.brief_reference.content_sha256,
                    result_sha256,
                    review_sha256,
                ),
                1,
            )
        checkpoint_receipt = (
            None
            if checkpoint_history_id is None
            else sqlite_state.read_history_receipt(connection, checkpoint_history_id)
        )
        checkpoint_package_reference = (
            None
            if checkpoint_receipt is None or checkpoint_receipt.artifact_ref_id is None
            else read_artifact_reference_by_id(connection, checkpoint_receipt.artifact_ref_id)
        )
        checkpoint_candidate_reference = None
        if checkpoint_receipt is not None and checkpoint_receipt.outcome_schema == "checkpoint-acceptance/v2":
            try:
                checkpoint_outcome = msgspec.json.decode(
                    bytes(checkpoint_receipt.outcome_payload),
                    type=history.CheckpointAcceptanceOutcome,
                    strict=True,
                )
            except msgspec.DecodeError:
                pass
            else:
                checkpoint_candidate_reference = read_owned_reference(
                    connection,
                    artifact_identity.CheckpointAddress(
                        attempt_id,
                        CheckpointId(checkpoint_outcome.checkpoint),
                        artifact_identity.CheckpointRole.CANDIDATE,
                        1,
                    ),
                )
        correction_receipt = (
            None
            if correction_history_id is None
            else sqlite_state.read_history_receipt(connection, correction_history_id)
        )
        returned_candidate_snapshot = (
            _read_returned_candidate_snapshot(connection, attempt.attempt_id, attempt.work_item_id, correction_receipt)
            if correction_receipt is not None
            and isinstance(attempt, query_models.NonterminalAttemptContextFacts)
            and attempt.state == work_models.AttemptState.ACTIVE
            else None
        )
        prior_submission_snapshots = None
        if (
            self.collect_diff_shape_evidence
            and candidate_snapshot is not None
            and candidate_snapshot.state == work_models.AttemptState.REVIEW
        ):
            if candidate_snapshot.candidate_revision is not None and candidate_snapshot.candidate_revision.startswith(
                WORKING_TREE_CANDIDATE_PREFIX
            ):
                prior_submission_snapshots = _read_review_submission_window(
                    connection,
                    attempt_id,
                    attempt.work_item_id,
                    candidate_snapshot.receipt,
                    _PRIOR_SUBMISSION_LIMIT,
                )
            if (
                correction_receipt is not None
                and str(correction_receipt.subject_id) == str(attempt_id)
                and correction_receipt.action_kind == decision_models.ActionKind.RETURN_FOR_CORRECTION
                and correction_receipt.project_revision < candidate_snapshot.receipt.project_revision
            ):
                predecessors = _read_review_submission_window(
                    connection, attempt_id, attempt.work_item_id, correction_receipt, 1
                )
                if predecessors is not None:
                    (returned_candidate_snapshot,) = predecessors
        return query_models.ReviewJobContextFacts(
            attempt,
            candidate_snapshot,
            candidate_review_reference,
            checkpoint_receipt,
            checkpoint_package_reference,
            checkpoint_candidate_reference,
            correction_receipt,
            returned_candidate_snapshot,
            prior_submission_snapshots,
            _count_correction_returns(connection, attempt_id),
        )

    def select_for_review(
        self, item_id: WorkItemId, revision: int | None, brief_ref_id: ArtifactRefId
    ) -> design_notes.SelectedReviewNote | None:
        return design_notes.select_for_review(self.connection, item_id, revision, brief_ref_id)


class SQLiteWorkStore:
    def read_consolidation_facts(self, plan: consolidation.Plan, now: datetime) -> consolidation_models.Facts:
        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                return consolidation_storage.read_facts(connection, self._path.parent, plan, now)
        finally:
            connection.close()

    def read_obligation_origins(
        self, origins: tuple[work_models.ObligationOrigin, ...]
    ) -> frozenset[work_models.ObligationOrigin]:
        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                return obligation_storage.read_origins(connection, origins)
        finally:
            connection.close()

    def read_obligation_coverage(
        self, source_item: WorkItemId, replacement_item: WorkItemId | None
    ) -> obligation_coverage.CoverageFacts:
        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                return obligation_storage.read_facts(connection, source_item, replacement_item)
        finally:
            connection.close()

    def read_roadmap(self, now: datetime) -> roadmap.Projection:
        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                return roadmap.project(initiative_storage.read_roadmap(connection, now))
        finally:
            connection.close()

    def read_live_roadmap(self) -> initiative_records.LiveRoadmap:
        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                return initiative_storage.read_live_roadmap(connection)
        finally:
            connection.close()

    def read_initiative(self, initiative_id: initiative_models.InitiativeId) -> initiative_models.Initiative | None:
        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                selected = initiative_storage.read_selected(connection, (initiative_id,))
                return selected[0] if selected else None
        finally:
            connection.close()

    def read_cancellation_preview(self, item_id: WorkItemId) -> cancellation_models.CancellationPreview | None:
        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                return cancellation.read_preview(connection, item_id)
        finally:
            connection.close()

    def __init__(self, path: Path) -> None:
        self._path = path

    def validated_snapshot(self) -> stored_state.StoredWorkState:
        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                return sqlite_state.read_state(connection)
        finally:
            connection.close()

    def read_project_export_batches(self) -> tuple[ProjectExportState, ...]:
        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                return (sqlite_state.read_project_export_state(connection),)
        finally:
            connection.close()

    def read_project_status(self) -> query_models.ProjectStatusFacts:
        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                project_row = connection.execute("SELECT revision FROM project_meta WHERE singleton = 1").fetchone()
                if project_row is None:
                    raise StorageError(StorageErrorCode.INVALID_STATE, "Project metadata is missing.")
                active_attempts = tuple(
                    sorted(
                        (
                            decode_row(row, AttemptIdRow).attempt_id
                            for row in connection.execute(
                                """
                                SELECT attempt_id FROM attempts INDEXED BY one_live_attempt_per_item
                                WHERE state != 'done' AND state = 'active'
                                """
                            ).fetchall()
                        ),
                        key=str,
                    )
                )
                count_rows = tuple(
                    decode_row(row, StateCountRow)
                    for row in connection.execute(
                        """
                        SELECT state, item_count
                        FROM work_item_state_counts
                        WHERE state IN (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ORDER BY state
                        """,
                        tuple(state.value for state in stored_state.StoredWorkItemState),
                    ).fetchall()
                )
                if len(count_rows) != len(stored_state.StoredWorkItemState):
                    raise StorageError(StorageErrorCode.INVALID_STATE, "Work-item state counts are incomplete.")
                visible_counts = {
                    selected.state: selected.item_count for selected in count_rows if selected.item_count > 0
                }
                released_intake = visible_counts.pop(stored_state.StoredWorkItemState.INTAKE.value, 0)
                if released_intake:
                    ready = stored_state.StoredWorkItemState.READY.value
                    visible_counts[ready] = visible_counts.get(ready, 0) + released_intake
                counts = tuple(sorted(visible_counts.items()))
                revision = decode_row(project_row, ProjectRevisionRow).revision
                return query_models.ProjectStatusFacts(revision, active_attempts, counts)
        finally:
            connection.close()

    def read_recent_receipts(self, *, through_revision: int) -> tuple[query_models.RecentReceiptFacts, ...]:
        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                return tuple(
                    decode_row(row, query_models.RecentReceiptFacts)
                    for row in connection.execute(
                        """SELECT history_id, project_revision, action_kind, subject_id, committed_at
                           FROM transition_history WHERE project_revision <= ?
                           ORDER BY history_id DESC LIMIT 10""",
                        (through_revision,),
                    ).fetchall()
                )
        finally:
            connection.close()

    def read_artifact_reference(
        self, kind: work_models.ArtifactKind, key: str, revision: int
    ) -> stored_state.ArtifactReference | None:
        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                return read_artifact_reference(connection, kind, key, revision)
        finally:
            connection.close()

    def read_latest_artifact_reference(
        self, kind: work_models.ArtifactKind, key: str
    ) -> stored_state.ArtifactReference | None:
        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                return read_latest_artifact_reference(connection, kind, key)
        finally:
            connection.close()

    def read_evidence_reference(self, key: str, revision: int) -> stored_state.EvidenceArtifactReference | None:
        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                return read_evidence_reference(connection, key, revision)
        finally:
            connection.close()

    def read_latest_evidence_reference(self, key: str) -> stored_state.EvidenceArtifactReference | None:
        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                return read_latest_evidence_reference(connection, key)
        finally:
            connection.close()

    def read_artifact_reference_by_id(self, artifact_ref_id: ArtifactRefId) -> stored_state.ArtifactReference | None:
        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                return read_artifact_reference_by_id(connection, artifact_ref_id)
        finally:
            connection.close()

    def read_artifact_references_by_ids(
        self, artifact_ref_ids: tuple[ArtifactRefId, ...]
    ) -> Mapping[ArtifactRefId, stored_state.ArtifactReference]:
        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                return read_artifact_references_by_ids(connection, artifact_ref_ids)
        finally:
            connection.close()

    def _read_current_project_snapshot(self, now: datetime, *, include_proposals: bool) -> LedgerSnapshot:
        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                return read_current_snapshot(
                    connection,
                    self._path.parent,
                    now,
                    include_proposals=include_proposals,
                    include_action_authorities=True,
                    include_pause_reasons=True,
                )
        finally:
            connection.close()

    def read_current_action_snapshot(self, now: datetime) -> LedgerSnapshot:
        return self._read_current_project_snapshot(now, include_proposals=True)

    def read_leased_action_snapshot(
        self,
        role: decision_models.LeasedRole,
        lease_id: LeaseId,
        generation: int,
        now: datetime,
    ) -> LedgerSnapshot:
        """Read only current subjects reached by one supplied lease identity."""

        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                match role:
                    case decision_models.Role.WORKER:
                        attempt_ids = tuple(
                            decode_row(row, AttemptIdRow).attempt_id
                            for row in connection.execute(
                                """
                                SELECT anchor.attempt_id
                                FROM attempt_lease_generations AS anchor
                                JOIN attempt_leases AS lease
                                  ON lease.attempt_id = anchor.attempt_id
                                 AND lease.generation = anchor.generation
                                WHERE anchor.lease_id = ? AND anchor.generation = ?
                                ORDER BY anchor.attempt_id
                                """,
                                (lease_id, generation),
                            ).fetchall()
                        )
                        scope = query_models.DecisionScope(
                            (), (), (), (), (), attempt_ids, (), (), (), read_current_amendments=False
                        )
                    case decision_models.Role.PREPARER:
                        item_ids = tuple(
                            decode_row(row, ItemIdRow).item_id
                            for row in connection.execute(
                                """
                                SELECT anchor.item_id
                                FROM preparation_lease_generations AS anchor
                                JOIN preparation_leases AS lease
                                  ON lease.item_id = anchor.item_id
                                 AND lease.generation = anchor.generation
                                WHERE anchor.lease_id = ? AND anchor.generation = ?
                                ORDER BY anchor.item_id
                                """,
                                (lease_id, generation),
                            ).fetchall()
                        )
                        scope = query_models.DecisionScope(
                            item_ids, (), (), (), (), (), (), (), (), read_current_amendments=False
                        )
                    case _ as unreachable:
                        assert_never(unreachable)
                return read_selected_decision_facts(connection, self._path.parent, scope, now).snapshot
        finally:
            connection.close()

    def read_current_parallel_snapshot(self, now: datetime) -> LedgerSnapshot:
        return self._read_current_project_snapshot(now, include_proposals=False)

    def read_decision_facts(self, scope: query_models.DecisionScope, now: datetime) -> query_models.DecisionFacts:
        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                return read_selected_decision_facts(connection, self._path.parent, scope, now)
        finally:
            connection.close()

    def read_overview_page(self, after_position: int, max_items: int) -> query_models.DiscoveryFacts:
        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                return overview.read_overview_page(connection, after_position, max_items)
        finally:
            connection.close()

    def read_planning_page(
        self,
        filters: planning.Filters,
        after: planning.Key | None,
        expected_revision: int | None,
        max_items: int,
    ) -> planning.Page | planning.StaleRevision:
        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                return planning_storage.read_page(connection, filters, after, expected_revision, max_items)
        finally:
            connection.close()

    def read_board_records(self, now: datetime) -> query_models.LiveBoardRecords:
        """Read the board's live portfolio and selected records without the map metadata."""

        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                return _read_live_board_records(connection, self._path.parent, now)
        finally:
            connection.close()

    def read_aggregate_view_records(self, now: datetime) -> query_models.AggregateViewRecords:
        """Add the map metadata only for aggregate view publication, under the board's read transaction."""

        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                return query_models.AggregateViewRecords(
                    _read_live_board_records(connection, self._path.parent, now), hotspot_map_storage.read(connection)
                )
        finally:
            connection.close()

    def read_candidate_review_references(self, keys: tuple[str, ...]) -> dict[str, stored_state.ArtifactReference]:
        """Read each accepted candidate-review reference by its exact key: one keyed statement per key."""

        if not keys:
            return {}
        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                return {
                    key: reference
                    for key in keys
                    if (reference := read_artifact_reference(connection, work_models.ArtifactKind.EVIDENCE, key, 1))
                    is not None
                }
        finally:
            connection.close()

    def read_generated_view_facts(
        self,
        work_item_ids: tuple[WorkItemId, ...],
        attempt_ids: tuple[AttemptId, ...],
        history_ids: tuple[HistoryId, ...],
        now: datetime,
    ) -> query_models.GeneratedViewFacts:
        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                return _read_generated_view_facts(connection, work_item_ids, attempt_ids, history_ids, now)
        finally:
            connection.close()

    def read_all_generated_view_facts(self, now: datetime) -> query_models.GeneratedViewFacts:
        """Read every declared generated projection, excluding unrelated stored state."""

        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                item_ids = tuple(
                    decode_row(row, ItemIdRow).item_id
                    for row in connection.execute("SELECT item_id FROM work_items ORDER BY item_id").fetchall()
                )
                attempt_ids = tuple(
                    decode_row(row, AttemptIdRow).attempt_id
                    for row in connection.execute("SELECT attempt_id FROM attempts ORDER BY attempt_id").fetchall()
                )
                history_ids = tuple(
                    decode_row(row, HistoryIdRow).history_id
                    for row in connection.execute(
                        "SELECT history_id FROM transition_history ORDER BY history_id"
                    ).fetchall()
                )
                return _read_generated_view_facts(connection, item_ids, attempt_ids, history_ids, now)
        finally:
            connection.close()

    def read_attempt_authority_status(self, attempt_id: AttemptId) -> query_models.AttemptAuthorityStatus | None:
        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                return read_attempt_authority_status(connection, attempt_id)
        finally:
            connection.close()

    def read_preparation_authority_status(
        self, work_item_id: WorkItemId
    ) -> query_models.PreparationAuthorityStatus | None:
        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                return read_preparation_authority_status(connection, work_item_id)
        finally:
            connection.close()

    def read_brief_definitions(
        self, item_ids: tuple[WorkItemId, ...]
    ) -> dict[WorkItemId, stored_state.ItemDefinitionRevision]:
        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                return read_brief_definitions(connection, item_ids)
        finally:
            connection.close()

    def read_item_definition(self, work_item_id: WorkItemId) -> query_models.ItemDefinitionFacts:
        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                return select_item_definition(connection, work_item_id)
        finally:
            connection.close()

    def read_item_status(self, work_item_id: WorkItemId) -> query_models.ItemStatusFacts | None:
        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                lifecycle = read_item_status(connection, work_item_id)
                if lifecycle is None:
                    return None
                if lifecycle.work_item.state == stored_state.StoredWorkItemState.REVIEW and not lifecycle.attempts:
                    pr_review.validate_review_history(connection, (work_item_id,))
                preparation = read_preparation_authority_status(connection, work_item_id)
                proposal_ids = (
                    ProposalId(work_item_id),
                    *(
                        ProposalId(work_models.dependency_item(history.dependency_from_payload(value.target)))
                        for value in lifecycle.dependencies
                    ),
                )
                selected_proposals = read_proposals_by_ids(connection, proposal_ids)
                replacements, dispositions = read_current_replacements(connection, (work_item_id,))
                return query_models.ItemStatusFacts(
                    lifecycle.project_revision,
                    lifecycle.work_item,
                    lifecycle.definition_title,
                    lifecycle.attempts,
                    lifecycle.closure,
                    preparation,
                    lifecycle.dependencies,
                    lifecycle.dependency_outcomes,
                    read_decision_batches(connection, (attempt.attempt_id for attempt in lifecycle.attempts)),
                    tuple(selected_proposals.values()),
                    None if not replacements else replacements[0],
                    None if not dispositions else dispositions[0],
                    read_item_unblockers(connection, (work_item_id,)).get(work_item_id),
                    design_notes.read_latest_metadata(connection, (work_item_id,)).get(work_item_id),
                )
        finally:
            connection.close()

    def read_integration_facts(self, work_item_id: WorkItemId) -> query_models.IntegrationFacts | None:
        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                return _read_integration_facts(connection, work_item_id)
        finally:
            connection.close()

    def read_branch_owners(self, branch: str) -> query_models.BranchOwnersFacts:
        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                return read_branch_owners(connection, branch)
        finally:
            connection.close()

    def read_attempt_context(self, attempt_id: AttemptId) -> query_models.AttemptContextFacts | None:
        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                return _read_attempt_context_facts(connection, self._path.parent, attempt_id)
        finally:
            connection.close()

    def read_attempt_inspection_context(
        self, attempt_id: AttemptId
    ) -> query_models.AttemptContextFacts | query_models.DamagedTransitionReceipt | None:
        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                return _read_attempt_inspection_facts(connection, self._path.parent, attempt_id)
        finally:
            connection.close()

    def read_candidate_snapshot_context(
        self, attempt_id: AttemptId
    ) -> query_models.CandidateSnapshotContextFacts | None:
        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                return _read_candidate_snapshot_context_facts(connection, attempt_id, None)
        finally:
            connection.close()

    @contextmanager
    def review_job_snapshot(self, *, collect_diff_shape_evidence: bool) -> Generator[SQLiteReviewJobSnapshot]:
        """Keep selected review facts and the advisory lookup on one read transaction."""
        with (
            closing(open_database(self._path, OpenMode.READ_ONLY)) as connection,
            read_operation(connection),
        ):
            yield SQLiteReviewJobSnapshot(connection, self._path.parent, collect_diff_shape_evidence)

    def read_review_job_context(
        self,
        attempt_id: AttemptId,
        checkpoint_history_id: HistoryId | None,
        correction_history_id: HistoryId | None,
        result_sha256: str | None,
        review_sha256: str | None,
    ) -> query_models.ReviewJobContextFacts | None:
        with self.review_job_snapshot(collect_diff_shape_evidence=False) as snapshot:
            return snapshot.read_review_job_context(
                attempt_id, checkpoint_history_id, correction_history_id, result_sha256, review_sha256
            )

    def read_returned_candidate_context(
        self, attempt_id: AttemptId, history_id: HistoryId
    ) -> query_models.ReturnedCandidateContextFacts | None:
        """Read only the named attempt identity, exact return and its selected original submission."""
        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                row = connection.execute("SELECT item_id FROM attempts WHERE attempt_id = ?", (attempt_id,)).fetchone()
                if row is None:
                    return None
                item_id = decode_row(row, ItemIdRow).item_id
                receipt = sqlite_state.read_history_receipt(connection, history_id)
                if receipt is None:
                    return None
                snapshot = _read_returned_candidate_snapshot(connection, attempt_id, item_id, receipt)
                return query_models.ReturnedCandidateContextFacts(receipt, snapshot)
        finally:
            connection.close()

    def read_correction_return_count(self, attempt_id: AttemptId) -> int:
        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                return _count_correction_returns(connection, attempt_id)
        finally:
            connection.close()

    def read_diff_shape_context(
        self, attempt_id: AttemptId, correction_history_id: HistoryId | None
    ) -> query_models.DiffShapeContextFacts | None:
        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                return _read_diff_shape_context_facts(connection, attempt_id, correction_history_id)
        finally:
            connection.close()

    def read_completion_context(self, attempt_id: AttemptId) -> query_models.CompletionContextFacts | None:
        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                attempt = _read_attempt_context_facts(connection, self._path.parent, attempt_id)
                if attempt is None:
                    return None
                receipts = sqlite_state.read_checkpoint_receipts(connection, (attempt_id,)).get(attempt_id, ())
                references = read_artifact_references_by_ids(
                    connection,
                    tuple(receipt.artifact_ref_id for receipt in receipts if receipt.artifact_ref_id is not None),
                )
                return query_models.CompletionContextFacts(
                    attempt,
                    tuple(
                        query_models.CompletionCheckpointFacts(
                            receipt,
                            None if receipt.artifact_ref_id is None else references.get(receipt.artifact_ref_id),
                        )
                        for receipt in receipts
                    ),
                    _read_continued_completion_submission(connection, attempt)
                    if isinstance(attempt, query_models.NonterminalAttemptContextFacts)
                    else None,
                )
        finally:
            connection.close()

    def read_landing_decisions(
        self, attempt: query_models.NonterminalAttemptContextFacts
    ) -> landing_decisions.LandingDecisionBasis | None:
        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                return read_landing_decisions(connection, attempt)
        finally:
            connection.close()

    def read_brief_review_binding(self, brief_artifact_ref_id: ArtifactRefId) -> work_models.BriefReviewBinding | None:
        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                return read_brief_review_binding(connection, brief_artifact_ref_id)
        finally:
            connection.close()

    def read_brief_derivation_chain(self, brief_artifact_ref_id: ArtifactRefId) -> tuple[ArtifactRefId, ...]:
        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                return read_brief_derivation_chain(connection, brief_artifact_ref_id)
        finally:
            connection.close()

    def read_brief_lineage_for_attempt(
        self, attempt_id: AttemptId
    ) -> tuple[tuple[work_models.BriefDerivation, ...], tuple[work_models.BriefReviewBinding, ...]]:
        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                return (
                    read_brief_derivations_for_attempts(connection, (attempt_id,)),
                    read_brief_review_bindings_for_attempts(connection, (attempt_id,)),
                )
        finally:
            connection.close()

    def record_dispatch_review_binding(
        self, binding: work_models.BriefReviewBinding, action: decision_models.DispatchAction
    ) -> DecisionResult[bool, StaleWriteCode]:
        """Bind the selected active brief under the write lock, or reuse its exact binding."""
        selected = action.capability
        with SQLiteWorkTransaction(self._path) as transaction:
            connection = transaction.connection
            attempt = read_attempt_context(connection, selected.subject)
            if (
                not isinstance(attempt, NonterminalAttemptContextSelection)
                or attempt.state != work_models.AttemptState.ACTIVE
                or attempt.subject_revision != selected.subject_revision
                or attempt.brief_artifact_ref_id != binding.brief_artifact_ref_id
                or binding.attempt_id != selected.subject
                or attempt.work_item.current_definition_revision != attempt.accepted_scope_revision
                or attempt.work_item.current_definition_digest != attempt.accepted_scope_digest
            ):
                return DecisionFailure(
                    DecisionFailureCode.ACTION_NOT_AVAILABLE,
                    "The selected dispatch action or accepted brief changed before binding.",
                    FailureDetails(
                        observed=(
                            FailureFact("attempt_id", str(selected.subject)),
                            FailureFact("selected_subject_revision", selected.subject_revision),
                            FailureFact("selected_brief_artifact_ref_id", binding.brief_artifact_ref_id),
                        ),
                        mismatches=(),
                        retry=RetryDisposition.REFRESH_ACTION,
                        effect=EffectDisposition.UNCHANGED,
                        changed_surfaces=(),
                        alternatives=(),
                    ),
                )
            current = read_brief_review_binding(connection, binding.brief_artifact_ref_id)
            if current == binding:
                return False
            if current is not None and (
                current.binding_kind == work_models.BriefReviewBindingKind.DIRECT
                or current.reviewed_brief_artifact_ref_id == binding.brief_artifact_ref_id
            ):
                return DecisionFailure(
                    DecisionFailureCode.ACTION_NOT_AVAILABLE,
                    "A different review binding is current for this brief. Inspect the attempt and its "
                    "current correction, then select a fresh legal dispatch path.",
                    FailureDetails(
                        observed=(FailureFact("attempt_id", str(selected.subject)),),
                        mismatches=(
                            FailureMismatch(
                                "binding_review_artifact_ref_id",
                                binding.review_artifact_ref_id,
                                current.review_artifact_ref_id,
                            ),
                        ),
                        retry=RetryDisposition.REFRESH_ACTION,
                        effect=EffectDisposition.UNCHANGED,
                        changed_surfaces=(),
                        alternatives=(),
                    ),
                )
            upsert_brief_review_binding(connection, binding)
            return True

    def read_parallel_preview(self, work_item_ids: tuple[WorkItemId, ...]) -> query_models.ParallelPreviewFacts | None:
        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                lifecycle = read_parallel_preview_lifecycle(connection, work_item_ids)
                if lifecycle is None:
                    return None
                preparations = read_preparation_authority_statuses(
                    connection, tuple(item.item_id for item in lifecycle.items)
                )
                authorities = read_attempt_authority_statuses(
                    connection,
                    tuple(
                        item.attempt.attempt_id
                        for item in lifecycle.items
                        if item.attempt is not None and item.attempt.state == work_models.AttemptState.ACTIVE
                    ),
                )
                items: list[query_models.ParallelPreviewItemFacts] = []
                for item in lifecycle.items:
                    preparation_status = preparations.get(item.item_id)
                    preparation = (
                        None
                        if preparation_status is None
                        else query_models.ParallelPreparationFacts(
                            preparation_status.status,
                            preparation_status.expires_at,
                        )
                    )
                    attempt = None
                    if item.attempt is not None:
                        authority = authorities.get(item.attempt.attempt_id)
                        attempt = query_models.ParallelAttemptFacts(
                            item.attempt.attempt_id,
                            item.attempt.state,
                            None if authority is None else authority.status,
                            None if authority is None else authority.expires_at,
                        )
                    items.append(
                        query_models.ParallelPreviewItemFacts(
                            item.item_id,
                            item.label,
                            item.state,
                            item.unsatisfied_dependencies,
                            preparation,
                            attempt,
                            item.dependency_conditions,
                        )
                    )
                return query_models.ParallelPreviewFacts(lifecycle.project_revision, tuple(items))
        finally:
            connection.close()

    def read_item_definition_history(
        self, work_item_id: WorkItemId, *, limit: int, before_revision: int | None
    ) -> query_models.ItemDefinitionHistoryFacts:
        connection = open_database(self._path, OpenMode.READ_ONLY)
        try:
            with read_operation(connection):
                return select_item_definition_history(
                    connection, work_item_id, limit=limit, before_revision=before_revision
                )
        finally:
            connection.close()

    def write(self) -> SQLiteWorkTransaction:
        return SQLiteWorkTransaction(self._path)

    def accept_artifact_reference(
        self,
        work_root: Path,
        published: ArtifactRef,
        accepted_at: datetime,
        ownership: artifact_identity.Ownership | None,
    ) -> DecisionResult[ArtifactReferenceAcceptance, StaleWriteCode]:
        return persist_artifact_reference(self._path, work_root, published, accepted_at, ownership)
