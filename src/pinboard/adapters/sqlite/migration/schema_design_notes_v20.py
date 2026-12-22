"""Advance exact queue-revision SQLite v20 to v21 with item design notes."""

import sqlite3
from pathlib import Path

from pinboard.adapters.sqlite import database
from pinboard.adapters.sqlite.errors import StorageError, StorageErrorCode
from pinboard.adapters.sqlite.migration import database as migration_database


def _upgrade_v20_connection(connection: sqlite3.Connection, expected_postimage: str | None) -> bool:
    # Rebuild the parent table without rewriting its many child foreign-key declarations.
    # Check every foreign key before committing the replacement.
    connection.execute("PRAGMA foreign_keys = OFF")
    try:
        with database.write_transaction(connection):
            if database._read_pinboard_schema_version(connection) == 21:
                database._verify_current_schema(connection)
                return False
            database._verify_v20_schema(connection)
            database.verify_database_integrity(connection)
            statements = {name: sql for _, name, _, sql in database._build_expected_schema_signature()}
            connection.execute("CREATE TEMP TABLE saved_artifact_refs AS SELECT * FROM artifact_refs")
            connection.execute("DROP TABLE artifact_refs")
            connection.execute("ALTER TABLE project_meta RENAME TO project_meta_v20")
            for name in ("project_meta", "artifact_refs", "item_design_notes"):
                statement = statements[name]
                assert statement is not None
                connection.execute(statement)
            connection.execute("INSERT INTO artifact_refs SELECT * FROM saved_artifact_refs")
            connection.execute("DROP TABLE saved_artifact_refs")
            connection.execute(
                """INSERT INTO project_meta
                   SELECT singleton, application, 21, revision, queue_revision, host_epoch, created_at, updated_at
                   FROM project_meta_v20"""
            )
            connection.execute("DROP TABLE project_meta_v20")
            database._verify_current_schema(connection)
            database.verify_database_integrity(connection)
            if (
                expected_postimage is not None
                and migration_database.schema_logical_digest(connection) != expected_postimage
            ):
                raise StorageError(
                    StorageErrorCode.INVALID_STATE,
                    "Design-note migration differs from its preview. The v20 board is unchanged.",
                )
    finally:
        connection.execute("PRAGMA foreign_keys = ON")
    return True


def inspect_v20_migration(path: Path) -> tuple[str, str]:
    """Predict the exact v21 postimage without changing the selected ledger."""
    return migration_database.inspect_label_free_migration(path, _upgrade_v20_connection, "v20")


def migrate_v20_database(path: Path, expected_postimage: str) -> bool:
    with migration_database.migration_connection(path) as connection:
        return _upgrade_v20_connection(connection, expected_postimage)
