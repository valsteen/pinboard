"""Advance v16 to sqlite-v17 by widening attempt_amendments to include in-scope-behavioral."""

import sqlite3
from contextlib import closing
from pathlib import Path

from pinboard.adapters.sqlite import database
from pinboard.adapters.sqlite.errors import StorageError, StorageErrorCode
from pinboard.adapters.sqlite.migration import database as migration_database
from pinboard.adapters.sqlite.migration.schema_checkpoint_holds_v17 import upgrade_v17_connection


def upgrade_v16_connection(connection: sqlite3.Connection, expected_postimage: str | None) -> bool:
    """Widen attempt_amendments amendment_class CHECK and advance authority to v17 in one transaction."""

    connection.row_factory = sqlite3.Row
    with database.write_transaction(connection):
        if database._read_pinboard_schema_version(connection) == 17:
            database._verify_v17_schema(connection)
            return False
        database._verify_v16_schema(connection)
        database.verify_database_integrity(connection)
        statements = {name: sql for _, name, _, sql in database._build_v17_schema_signature()}
        connection.execute("ALTER TABLE project_meta RENAME TO project_meta_v16")
        connection.execute("ALTER TABLE attempt_amendment_ends RENAME TO attempt_amendment_ends_v16")
        connection.execute("ALTER TABLE attempt_amendments RENAME TO attempt_amendments_v16")
        connection.execute("DROP INDEX attempt_amendments_by_attempt")
        for name in (
            "project_meta",
            "attempt_amendments",
            "attempt_amendments_by_attempt",
            "attempt_amendment_ends",
        ):
            statement = statements[name]
            assert statement is not None
            connection.execute(statement)
        connection.execute(
            """INSERT INTO project_meta
               SELECT singleton, application, 17, revision, host_epoch, created_at, updated_at FROM project_meta_v16"""
        )
        connection.execute(
            """INSERT INTO attempt_amendments (
                   history_id, attempt_id, prior_attempt_revision, brief_artifact_ref_id, brief_artifact_kind,
                   amendment_class, change, reason, human_decision, cleared_candidate_revision,
                   cleared_snapshot_ref_id, cleared_snapshot_kind, base_candidate_revision,
                   base_snapshot_ref_id, base_snapshot_kind, base_review_ref_id, base_review_kind
               )
               SELECT
                   history_id, attempt_id, prior_attempt_revision, brief_artifact_ref_id, brief_artifact_kind,
                   amendment_class, change, reason, human_decision, cleared_candidate_revision,
                   cleared_snapshot_ref_id, cleared_snapshot_kind, base_candidate_revision,
                   base_snapshot_ref_id, base_snapshot_kind, base_review_ref_id, base_review_kind
               FROM attempt_amendments_v16"""
        )
        connection.execute(
            """INSERT INTO attempt_amendment_ends (history_id, superseding_history_id, human_decision)
               SELECT history_id, superseding_history_id, human_decision FROM attempt_amendment_ends_v16"""
        )
        connection.execute("DROP TABLE attempt_amendment_ends_v16")
        connection.execute("DROP TABLE attempt_amendments_v16")
        connection.execute("DROP TABLE project_meta_v16")
        database._verify_v17_schema(connection)
        database.verify_database_integrity(connection)
        with closing(sqlite3.connect(":memory:", isolation_level=None)) as projection:
            projection.executescript("\n".join(connection.iterdump()))
            database._configure_connection(projection)
            upgrade_v17_connection(projection, None)
        if (
            expected_postimage is not None
            and migration_database.schema_logical_digest(connection) != expected_postimage
        ):
            raise StorageError(
                StorageErrorCode.INVALID_STATE,
                "Behavioral-amendment migration differs from the previewed postimage; the predecessor remains authoritative.",
            )
    return True


def inspect_v16_migration(path: Path) -> tuple[str, str]:
    """Predict the exact v17 postimage without changing the selected ledger."""

    return migration_database.inspect_label_free_migration(path, upgrade_v16_connection, "v16")


def migrate_v16_database(path: Path, expected_postimage: str) -> bool:
    with migration_database.migration_connection(path) as connection:
        return upgrade_v16_connection(connection, expected_postimage)
