"""Select the exact ledger facts that feed generated views."""

import sqlite3
from datetime import datetime

import msgspec

from pinboard.adapters.sqlite import design_notes
from pinboard.adapters.sqlite import state as sqlite_state
from pinboard.adapters.sqlite.amendments import (
    read_amendments_by_history,
    read_attempt_amendments,
)
from pinboard.adapters.sqlite.artifacts import (
    decode_reference_rows,
    read_artifact_references_by_ids,
)
from pinboard.adapters.sqlite.authority import (
    read_preparation_authority_statuses,
)
from pinboard.adapters.sqlite.database import (
    decode_row,
    select_by_ids,
)
from pinboard.adapters.sqlite.decision_batches import read_decision_batches
from pinboard.adapters.sqlite.dependencies import read_accepted_checkpoints
from pinboard.adapters.sqlite.errors import StorageError, StorageErrorCode
from pinboard.adapters.sqlite.lifecycle import (
    current_definition_anchor,
    decode_definition_revision,
    read_current_definitions,
    read_history_receipts_by_ids,
    read_item_released_hold_views,
    read_item_unblockers,
    read_recorded_pause_reasons,
    read_released_holds_by_history_ids,
    read_selected_dependency_states,
)
from pinboard.adapters.sqlite.models import (
    AttemptIdRow,
    HistoryIdRow,
    ItemIdRow,
    ItemStateRevisionRow,
    ProjectRevisionRow,
)
from pinboard.adapters.sqlite.proposals import (
    read_proposals_by_ids,
)
from pinboard.adapters.sqlite.replacements import read_current_replacements
from pinboard.application import (
    artifact_identity,
    history_archives,
    queries,
    query_models,
    stored_state,
)
from pinboard.application.artifacts import (
    BriefArtifactRef,
)
from pinboard.domain import work_models
from pinboard.domain.identifiers import (
    AttemptId,
    HistoryId,
    ProposalId,
    WorkItemId,
)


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


def _read_closed_attempt_acceptances(
    connection: sqlite3.Connection, attempt_ids: tuple[AttemptId, ...]
) -> dict[AttemptId, tuple[stored_state.StoredTransitionReceipt, ...]]:
    acceptances = sqlite_state.read_checkpoint_receipts(connection, attempt_ids)
    completion_ids = tuple(
        decode_row(row, HistoryIdRow).history_id
        for row in select_by_ids(
            connection,
            """SELECT history_id FROM attempts
               JOIN transition_history ON project_revision = subject_revision AND subject_id = attempt_id
               WHERE attempt_id IN ({ids}) AND outcome_schema = 'completion-acceptance/v2'""",
            attempt_ids,
        )
    )
    for receipt in read_history_receipts_by_ids(connection, completion_ids).values():
        attempt = AttemptId(str(receipt.subject_id))
        acceptances[attempt] = (*acceptances.get(attempt, ()), receipt)
    return acceptances


def read_generated_view_facts(  # noqa: PLR0915 - one selected read of every projection a view refresh renders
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
        decode_row(row, ItemStateRevisionRow).item_id: decode_row(row, ItemStateRevisionRow).state
        for row in select_by_ids(
            connection,
            "SELECT item_id, state, subject_revision FROM work_items WHERE item_id IN ({ids})",
            tuple(attempt.item_id for attempt in selected_attempt_records.values()),
        )
    }
    attempt_amendments = read_attempt_amendments(connection, attempt_ids, current_only=False)
    closed_acceptances = _read_closed_attempt_acceptances(
        connection,
        tuple(
            value.attempt_id
            for value in selected_attempt_records.values()
            if value.state == work_models.AttemptState.DONE
        ),
    )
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
                closed_acceptances.get(attempt_id, ()),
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


def read_all_generated_view_facts(connection: sqlite3.Connection, now: datetime) -> query_models.GeneratedViewFacts:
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
        for row in connection.execute("SELECT history_id FROM transition_history ORDER BY history_id").fetchall()
    )
    return read_generated_view_facts(connection, item_ids, attempt_ids, history_ids, now)
