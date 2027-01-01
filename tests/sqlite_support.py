"""Test-only insertion and inspection of SQLite aggregate fixtures."""

import contextlib
import sqlite3
from collections.abc import Callable, Generator, Mapping
from dataclasses import replace
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from typing import Concatenate
from unittest.mock import patch

import msgspec

from pinboard.adapters.sqlite import database as sqlite_database
from pinboard.adapters.sqlite import generated_view_facts
from pinboard.adapters.sqlite import state as sqlite_state
from pinboard.adapters.sqlite import store as sqlite_store
from pinboard.adapters.sqlite.artifact_blobs import insert_blob
from pinboard.adapters.sqlite.artifact_ownership import accept_ownership
from pinboard.adapters.sqlite.database import APPLICATION, SCHEMA_VERSION
from pinboard.adapters.sqlite.errors import StorageError, StorageErrorCode
from pinboard.adapters.sqlite.lifecycle import append_history
from pinboard.adapters.sqlite.models import OpenMode
from pinboard.adapters.sqlite.proposals import _encode_proposal_disposition_columns
from pinboard.adapters.sqlite.state import _validate_current_state
from pinboard.application import (
    artifact_identity,
    decision_batches,
    pause_decisions_compatibility,
    project_export,
    query_models,
    stored_state,
    unblockers,
)
from pinboard.domain import work_models
from pinboard.domain.identifiers import AttemptId, HistoryId, WorkItemId
from tests.domain_support import TEST_HOLD


def trace_evidence_read[**Params, Result](
    operation: Callable[Concatenate[sqlite_store.SQLiteEvidenceSnapshot, Params], Result],
    label: str,
    observed: list[tuple[str, sqlite3.Connection]],
) -> Callable[Concatenate[sqlite_store.SQLiteEvidenceSnapshot, Params], Result]:
    """Record the exact connection behind an evidence operation while using its real read."""

    def trace(selected: sqlite_store.SQLiteEvidenceSnapshot, /, *args: Params.args, **kwargs: Params.kwargs) -> Result:
        observed.append((label, selected.connection))
        return operation(selected, *args, **kwargs)

    return trace


@contextlib.contextmanager
def _inspect_snapshot(store: sqlite_store.SQLiteWorkStore) -> Generator[sqlite3.Connection]:
    with (
        contextlib.closing(sqlite_store.open_database(store._path, OpenMode.READ_ONLY)) as connection,
        sqlite_database.read_operation(connection),
    ):
        yield connection


def inspect_state(store: sqlite_store.SQLiteWorkStore) -> stored_state.StoredWorkState:
    with _inspect_snapshot(store) as connection:
        return sqlite_state.read_state(connection)


def inspect_project_export_state(store: sqlite_store.SQLiteWorkStore) -> project_export.ProjectExportState:
    with _inspect_snapshot(store) as connection:
        return sqlite_state.read_project_export_state(connection)


def inspect_generated_view_facts(
    store: sqlite_store.SQLiteWorkStore,
    item_ids: tuple[WorkItemId, ...],
    attempt_ids: tuple[AttemptId, ...],
    history_ids: tuple[HistoryId, ...],
    now: datetime,
) -> query_models.GeneratedViewFacts:
    with _inspect_snapshot(store) as connection:
        return generated_view_facts.read_generated_view_facts(connection, item_ids, attempt_ids, history_ids, now)


def inspect_all_generated_view_facts(
    store: sqlite_store.SQLiteWorkStore, now: datetime
) -> query_models.GeneratedViewFacts:
    with _inspect_snapshot(store) as connection:
        return generated_view_facts.read_all_generated_view_facts(connection, now)


def use_v1_pause_receipt(path: Path, history_id: int) -> bytes:
    """Supply released v1 bytes to a scratch ledger that set up its pause through the current route."""
    with contextlib.closing(sqlite3.connect(path)) as connection, connection:
        (raw,) = connection.execute(
            "SELECT input_json FROM transition_history WHERE history_id = ? AND input_schema = ?",
            (history_id, decision_batches.PAUSE_DECISIONS_SCHEMA),
        ).fetchone()
        payload = msgspec.json.decode(raw, type=decision_batches.PauseDecisionsV2Input)
        historical = pause_decisions_compatibility.PauseDecisionsInput(
            pause_decisions_compatibility.SCHEMA,
            payload.reason,
            tuple(
                pause_decisions_compatibility.PauseDecision(
                    decision.decision_id,
                    decision.question,
                    decision.options,
                    decision.recommendation,
                    decision.unblocks,
                    decision.deferral_cost,
                )
                for decision in payload.decisions
            ),
        )
        encoded = msgspec.json.encode(historical, order="sorted")
        connection.execute(
            "UPDATE transition_history SET input_schema = ?, input_json = ? WHERE history_id = ?",
            (historical.schema, encoded.decode(), history_id),
        )
    return encoded


@contextlib.contextmanager
def block_sqlite_commit(path: Path) -> Generator[None]:
    """Hold a rollback-journal reader through a competing write's commit."""
    configure_writes = sqlite_database._configure_writes

    def configure_rollback_journal(connection: sqlite3.Connection, **_kwargs: str) -> None:
        configure_writes(connection, journal="delete")

    with (
        contextlib.closing(sqlite3.connect(path, isolation_level=None)) as reader,
        patch.object(sqlite_database, "BUSY_TIMEOUT_MS", 0),
        patch.object(sqlite_database, "_configure_writes", new=configure_rollback_journal),
    ):
        configure_writes(reader, journal="delete")
        reader.execute("BEGIN")
        reader.execute("SELECT revision FROM project_meta").fetchone()
        yield


def sync_test_unblocker(connection: sqlite3.Connection, item_id: str) -> None:
    """Keep a fixture that forces an item's state by SQL consistent with its current-unblocker row."""

    state = connection.execute("SELECT state FROM work_items WHERE item_id = ?", (item_id,)).fetchone()[0]
    connection.execute("DELETE FROM work_item_unblockers WHERE item_id = ?", (item_id,))
    if state in ("paused", "blocked"):
        connection.execute(
            "INSERT INTO work_item_unblockers (item_id, unblocker_json) VALUES (?, ?)",
            (item_id, unblockers.encode_unblocker(TEST_HOLD).decode("utf-8")),
        )


def _insert_artifacts(
    connection: sqlite3.Connection,
    records: tuple[stored_state.ArtifactReference, ...],
    attempt_items: Mapping[AttemptId, WorkItemId],
) -> None:
    connection.executemany(
        """
        INSERT INTO artifact_refs (
            artifact_ref_id, artifact_key, artifact_revision, kind, relative_path, content_sha256,
            size_bytes, accepted_revision, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        tuple(
            (
                value.artifact_ref_id,
                value.key,
                value.revision,
                value.kind.value,
                value.selector,
                value.content_sha256,
                value.size_bytes,
                value.accepted_revision,
                value.created_at.isoformat(),
            )
            for value in records
        ),
    )
    # Legacy fixture files are only seed data. Tests of current readers exercise the SQLite payload.
    work_root = Path(connection.execute("PRAGMA database_list").fetchone()[2]).parent
    for value in records:
        source = work_root / value.selector
        if source.is_file():
            data = source.read_bytes()
            if len(data) == value.size_bytes and sha256(data).hexdigest() == value.content_sha256:
                insert_blob(connection, value.artifact_ref_id, value, data)
        for owner in value.owners:
            accept_ownership(
                connection,
                value.artifact_ref_id,
                artifact_identity.ItemArtifactOwner(attempt_items[owner.attempt_id], owner),
            )


def _insert_lifecycle(connection: sqlite3.Connection, records: stored_state.LifecycleRecords) -> None:
    connection.executemany(
        """
        INSERT INTO work_items (
            item_id, state, timing, source, outcome_evidence, next_action, notes, subject_revision,
            recorded_at, updated_at, queue_position
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        tuple(
            (
                value.item_id,
                value.state.value,
                None if value.timing is None else value.timing.value,
                value.source,
                value.outcome_evidence,
                value.next_action,
                value.notes,
                value.subject_revision,
                value.recorded_at.isoformat(),
                value.updated_at.isoformat(),
                value.queue_position,
            )
            for value in records.work_items
        ),
    )
    connection.executemany(
        "INSERT INTO item_dependencies (item_id, dependency_id, position, checkpoint_id) VALUES (?, ?, ?, ?)",
        tuple(
            (value.item_id, value.dependency_id, value.position, value.checkpoint_id) for value in records.dependencies
        ),
    )
    connection.executemany(
        """
        INSERT INTO work_item_definition_revisions (
            item_id, definition_revision, definition_digest, definition_json, reason,
            source_task_id, before_digest, after_digest, accepted_project_revision, accepted_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        tuple(
            (
                value.item_id,
                value.revision,
                value.digest,
                stored_state.stored_definition_bytes(value.definition),
                value.reason,
                value.source_task_id,
                value.before_digest,
                value.after_digest,
                value.accepted_project_revision,
                value.accepted_at.isoformat(),
            )
            for value in records.definition_revisions
        ),
    )
    connection.executemany(
        """
        INSERT INTO attempts (
            attempt_id, item_id, state, branch, base_revision, provenance,
            brief_artifact_ref_id, brief_artifact_kind, result_artifact_ref_id, result_artifact_kind,
            candidate_revision, candidate_recorded_at,
            accepted_scope_revision, accepted_scope_digest, subject_revision, recorded_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, 'brief', ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        tuple(
            (
                value.attempt_id,
                value.item_id,
                value.state.value,
                value.branch,
                value.base_revision,
                value.provenance,
                value.brief_artifact_ref_id,
                value.result_artifact_ref_id,
                None if value.result_artifact_ref_id is None else "result",
                value.candidate_revision,
                None if value.candidate_recorded_at is None else value.candidate_recorded_at.isoformat(),
                value.accepted_scope_revision,
                value.accepted_scope_digest,
                value.subject_revision,
                value.recorded_at.isoformat(),
                value.updated_at.isoformat(),
            )
            for value in records.attempts
        ),
    )
    connection.executemany(
        "INSERT INTO work_item_unblockers (item_id, unblocker_json) VALUES (?, ?)",
        tuple(
            (value.item_id, unblockers.encode_unblocker(value.unblocker).decode("utf-8"))
            for value in records.unblockers
        ),
    )


def _insert_proposals(connection: sqlite3.Connection, records: stored_state.ProposalRecords) -> None:
    connection.executemany(
        """
        INSERT INTO proposals (
            proposal_id, created_at, recorded_at, source_task_id, user_label,
            trigger, why_it_matters, relation_kind, relation_item_id, relation_replacement_cost, relation_checkpoint_id, effect, unlock,
            urgency_evidence, disposition, disposition_target_item_id, disposition_reason,
            disposition_recorded_at, subject_revision
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        tuple(
            (
                value.proposal_id,
                value.created_at.isoformat(),
                value.recorded_at.isoformat(),
                value.source_task_id,
                value.user_label,
                value.trigger,
                value.why_it_matters,
                value.relation.kind.value,
                value.relation.work_item_id,
                value.relation.replacement_cost
                if isinstance(value.relation, work_models.PlannedReplacementProposalRelation)
                else None,
                value.relation.dependency.checkpoint_id
                if isinstance(value.relation, work_models.FollowUpProposalRelation)
                and isinstance(value.relation.dependency, work_models.CheckpointDependency)
                else None,
                value.effect,
                value.unlock,
                value.urgency_evidence,
                *_encode_proposal_disposition_columns(value.disposition),
                value.subject_revision,
            )
            for value in records.proposals
        ),
    )
    connection.executemany(
        "INSERT INTO proposal_evidence (proposal_id, position, selector) VALUES (?, ?, ?)",
        tuple((value.proposal_id, value.position, value.selector) for value in records.evidence),
    )
    connection.executemany(
        "INSERT INTO proposal_freshness (proposal_id, position, assumption) VALUES (?, ?, ?)",
        tuple((value.proposal_id, value.position, value.assumption) for value in records.freshness),
    )


def _insert_authority(connection: sqlite3.Connection, records: stored_state.AuthorityRecords) -> None:
    connection.executemany(
        "INSERT INTO attempt_lease_counters (attempt_id, generation_high_water) VALUES (?, ?)",
        tuple((value.attempt_id, value.generation_high_water) for value in records.attempt_counters),
    )
    connection.executemany(
        """
        INSERT INTO attempt_lease_generations (attempt_id, generation, lease_id, task_id, host_id)
        VALUES (?, ?, ?, ?, ?)
        """,
        tuple(
            (value.attempt_id, value.generation, value.lease_id, value.task_id, value.host_id)
            for value in records.attempt_generations
        ),
    )
    connection.executemany(
        "INSERT INTO preparation_lease_counters (item_id, generation_high_water) VALUES (?, ?)",
        tuple((value.item_id, value.generation_high_water) for value in records.preparation_counters),
    )
    connection.executemany(
        """
        INSERT INTO preparation_lease_generations (item_id, generation, lease_id, task_id, host_id)
        VALUES (?, ?, ?, ?, ?)
        """,
        tuple(
            (value.item_id, value.generation, value.lease_id, value.task_id, value.host_id)
            for value in records.preparation_generations
        ),
    )
    connection.executemany(
        """
        INSERT INTO preparation_leases (
            item_id, generation, definition_revision, definition_digest, acquired_at, expires_at, status
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        tuple(
            (
                value.item_id,
                value.generation,
                value.definition_revision,
                value.definition_digest,
                value.acquired_at.isoformat(),
                value.expires_at.isoformat(),
                value.state.value,
            )
            for value in records.preparation_leases
        ),
    )
    connection.executemany(
        """
        INSERT INTO attempt_leases (attempt_id, generation, acquired_at, expires_at, status)
        VALUES (?, ?, ?, ?, ?)
        """,
        tuple(
            (
                value.attempt_id,
                value.generation,
                value.acquired_at.isoformat(),
                value.expires_at.isoformat(),
                value.state.value,
            )
            for value in records.attempt_leases
        ),
    )


def insert_initial_state(connection: sqlite3.Connection, state: stored_state.StoredWorkState) -> None:
    recorded = {value.item_id for value in state.lifecycle.unblockers}
    # A fixture that holds an item without naming its unblocker waits for the shared test condition.
    state = replace(
        state,
        lifecycle=replace(
            state.lifecycle,
            unblockers=(
                *state.lifecycle.unblockers,
                *(
                    stored_state.StoredUnblocker(value.item_id, TEST_HOLD)
                    for value in state.lifecycle.work_items
                    if value.state
                    in {stored_state.StoredWorkItemState.PAUSED, stored_state.StoredWorkItemState.BLOCKED}
                    and value.item_id not in recorded
                ),
            ),
        ),
    )
    project = state.lifecycle.project
    if project.application != APPLICATION or project.schema_version != SCHEMA_VERSION:
        raise StorageError(
            StorageErrorCode.INVALID_STATE, "Stored state does not match the current application schema."
        )
    _validate_current_state(state, StorageErrorCode.INVARIANT_VIOLATION)
    occupied_rows = (
        row["count"]
        for table in (
            "artifact_refs",
            "work_items",
            "item_dependencies",
            "attempts",
            "proposals",
            "proposal_evidence",
            "proposal_freshness",
            "planned_replacements",
            "replacement_dispositions",
            "attempt_lease_counters",
            "attempt_lease_generations",
            "attempt_leases",
            "preparation_lease_counters",
            "preparation_lease_generations",
            "preparation_leases",
            "transition_history",
            "attempt_amendments",
            "released_item_holds",
        )
        for row in connection.execute(f"SELECT COUNT(*) AS count FROM {table}").fetchall()
    )
    try:
        occupied = sum(msgspec.convert(tuple(occupied_rows), type=tuple[int, ...], strict=True))
    except msgspec.ValidationError as error:
        raise StorageError(StorageErrorCode.INVALID_STATE, f"Stored row is invalid: {error}") from error
    current_revision = connection.execute("SELECT revision FROM project_meta WHERE singleton = 1").fetchone()
    if occupied != 0 or current_revision is None or current_revision[0] != 0:
        raise StorageError(StorageErrorCode.INVARIANT_VIOLATION, "Initial state requires a new empty database.")
    connection.execute("PRAGMA defer_foreign_keys = ON")
    _insert_artifacts(
        connection,
        state.artifact_references,
        {attempt.attempt_id: attempt.item_id for attempt in state.lifecycle.attempts},
    )
    _insert_lifecycle(connection, state.lifecycle)
    for item_state in stored_state.StoredWorkItemState:
        connection.execute(
            "UPDATE work_item_state_counts SET item_count = ? WHERE state = ?",
            (
                sum(1 for item in state.lifecycle.work_items if item.state == item_state),
                item_state.value,
            ),
        )
    _insert_proposals(connection, state.proposals)
    connection.executemany(
        """
        INSERT INTO planned_replacements (
            affected_item_id, relation_revision, replacement_item_id, replacement_cost,
            status, recorded_by, recorded_at, accepted_project_revision
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        tuple(
            (
                value.affected_item_id,
                value.relation_revision,
                value.replacement_item_id,
                value.replacement_cost,
                value.status.value,
                value.recorded_by,
                value.recorded_at.isoformat(),
                value.accepted_project_revision,
            )
            for value in state.replacements.planned_replacements
        ),
    )
    connection.executemany(
        """
        INSERT INTO replacement_dispositions (
            affected_item_id, relation_revision, rationale, accepted_cost,
            recorded_by, recorded_at, accepted_project_revision
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        tuple(
            (
                value.affected_item_id,
                value.relation_revision,
                value.rationale,
                value.accepted_cost,
                value.recorded_by,
                value.recorded_at.isoformat(),
                value.accepted_project_revision,
            )
            for value in state.replacements.dispositions
        ),
    )
    _insert_authority(connection, state.authority)
    append_history(connection, state.transition_receipts)
    connection.executemany(
        """
        INSERT INTO released_item_holds (
            history_id, item_id, previous_state, previous_subject_revision, unblocker_json
        ) VALUES (?, ?, ?, ?, ?)
        """,
        tuple(
            (
                value.history_id,
                value.item_id,
                value.previous_state.value,
                value.previous_subject_revision,
                unblockers.encode_unblocker(value.unblocker).decode("utf-8"),
            )
            for value in state.lifecycle.released_holds
        ),
    )
    connection.execute(
        """
        UPDATE project_meta
        SET revision = ?, host_epoch = ?, created_at = ?, updated_at = ?
        WHERE singleton = 1
        """,
        (project.revision, project.host_epoch, project.created_at.isoformat(), project.updated_at.isoformat()),
    )
