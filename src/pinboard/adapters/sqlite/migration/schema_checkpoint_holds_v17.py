"""Advance v17 only where the current pause traces to a generated checkpoint hold."""

import sqlite3
from contextlib import closing
from itertools import groupby
from pathlib import Path

import msgspec

from pinboard.adapters.sqlite import database
from pinboard.adapters.sqlite.errors import StorageError, StorageErrorCode
from pinboard.adapters.sqlite.lifecycle import move_item_state_count, read_all_item_unblockers
from pinboard.adapters.sqlite.migration import database as migration_database
from pinboard.adapters.sqlite.migration.schema_brief_lineage_v18 import upgrade_v18_connection
from pinboard.adapters.sqlite.migration.schema_unblockers_v12 import compatibility_checkpoint_unblocker
from pinboard.application import stored_state
from pinboard.domain.history import CheckpointAcceptanceOutcome, TransitionReceiptOutcome
from pinboard.domain.identifiers import AttemptId, CheckpointId, WorkItemId


class CheckpointHoldRelease(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    item_id: WorkItemId
    attempt_id: AttemptId
    checkpoint_id: CheckpointId
    acceptance_revision: int
    attempt_revision: int


class _Receipt(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    item_id: WorkItemId
    attempt_id: AttemptId
    attempt_revision: int
    project_revision: int
    action_kind: str
    outcome_schema: str
    outcome_json: str
    checkpoint_id: CheckpointId | None


def _releases(connection: sqlite3.Connection) -> tuple[CheckpointHoldRelease, ...]:
    """Only paused rebinds without a reason carry the original generated hold forward."""
    held = read_all_item_unblockers(connection)
    rows = connection.execute(
        """SELECT a.item_id, a.attempt_id, a.subject_revision AS attempt_revision,
                  h.project_revision, h.action_kind, h.outcome_schema, h.outcome_json, c.checkpoint_id
           FROM attempts a JOIN work_items i ON i.item_id = a.item_id
           JOIN transition_history h ON h.subject_id = a.attempt_id AND h.project_revision <= a.subject_revision
           LEFT JOIN checkpoint_acceptances c ON c.history_id = h.history_id AND c.item_id = a.item_id
           WHERE a.state = 'paused' AND i.state = 'paused'
             AND NOT EXISTS (SELECT 1 FROM attempt_decision_batches b
                             WHERE b.attempt_id = a.attempt_id AND b.resume_history_id IS NULL)
           ORDER BY a.attempt_id, h.project_revision DESC"""
    )
    released: list[CheckpointHoldRelease] = []
    receipts = (database.decode_row(row, _Receipt) for row in rows)
    for _, history in groupby(receipts, key=lambda receipt: receipt.attempt_id):
        for index, row in enumerate(history):
            if index == 0 and row.project_revision != row.attempt_revision:
                break
            if row.action_kind == "rebind-attempt" and row.outcome_schema == "transition-receipt/v1":
                rebound = msgspec.json.decode(row.outcome_json, type=TransitionReceiptOutcome)
                if rebound.evidence is None and rebound.outcome == "rebind-attempt":
                    continue
            if (
                row.action_kind == "accept-checkpoint"
                and row.outcome_schema == "checkpoint-acceptance/v2"
                and row.checkpoint_id is not None
            ):
                accepted = msgspec.json.decode(row.outcome_json, type=CheckpointAcceptanceOutcome)
                if (
                    accepted.checkpoint == row.checkpoint_id
                    and accepted.outcome == "accept-checkpoint"
                    and held.get(row.item_id) == compatibility_checkpoint_unblocker(row.item_id, row.checkpoint_id)
                ):
                    released.append(
                        CheckpointHoldRelease(
                            row.item_id, row.attempt_id, row.checkpoint_id, row.project_revision, row.attempt_revision
                        )
                    )
            break
    return tuple(released)


def upgrade_v17_connection(
    connection: sqlite3.Connection, expected_postimage: str | None
) -> tuple[CheckpointHoldRelease, ...]:
    connection.row_factory = sqlite3.Row
    with database.write_transaction(connection):
        database._verify_v17_schema(connection)
        database.verify_database_integrity(connection)
        released = _releases(connection)
        statement = next(sql for _, name, _, sql in database._build_v18_schema_signature() if name == "project_meta")
        assert statement is not None
        connection.execute("ALTER TABLE project_meta RENAME TO project_meta_v17")
        connection.execute(statement)
        connection.execute(
            "INSERT INTO project_meta SELECT singleton, application, 18, revision, host_epoch, created_at, updated_at FROM project_meta_v17"
        )
        connection.execute("DROP TABLE project_meta_v17")
        for release in released:
            connection.execute("UPDATE work_items SET state = 'active' WHERE item_id = ?", (release.item_id,))
            connection.execute("UPDATE attempts SET state = 'active' WHERE attempt_id = ?", (release.attempt_id,))
            connection.execute("DELETE FROM work_item_unblockers WHERE item_id = ?", (release.item_id,))
            move_item_state_count(
                connection, stored_state.StoredWorkItemState.PAUSED, stored_state.StoredWorkItemState.ACTIVE
            )
        database._verify_v18_schema(connection)
        database.verify_database_integrity(connection)
        with closing(sqlite3.connect(":memory:", isolation_level=None)) as projection:
            projection.executescript("\n".join(connection.iterdump()))
            database._configure_connection(projection)
            upgrade_v18_connection(projection, None)
        if (
            expected_postimage is not None
            and migration_database.schema_logical_digest(connection) != expected_postimage
        ):
            raise StorageError(
                StorageErrorCode.INVALID_STATE,
                "Checkpoint hold migration differs from its preview. The v17 board is unchanged.",
            )
    return released


def inspect_v17_migration(path: Path) -> tuple[str, tuple[CheckpointHoldRelease, ...], str]:
    return migration_database.preview_label_free_migration(path, upgrade_v17_connection, "v17")


def migrate_v17_database(path: Path, expected_postimage: str) -> bool:
    with migration_database.migration_connection(path) as connection:
        if database._read_pinboard_schema_version(connection) == 18:
            database._verify_v18_schema(connection)
            return False
        upgrade_v17_connection(connection, expected_postimage)
        return True
