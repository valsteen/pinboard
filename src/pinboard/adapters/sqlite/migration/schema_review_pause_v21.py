"""Advance exact design-note SQLite v21 to v22 allowing paused attempts to keep a protected candidate."""

import sqlite3
from pathlib import Path

from pinboard.adapters.sqlite import database
from pinboard.adapters.sqlite.errors import StorageError, StorageErrorCode
from pinboard.adapters.sqlite.migration import database as migration_database


def _upgrade_v21_connection(connection: sqlite3.Connection, expected_postimage: str | None) -> bool:
    # Rebuild attempts via copy/drop/recreate without renaming it so the five child tables'
    # REFERENCES attempts(attempt_id) declarations remain unmodified under SQLite 3.26+.
    connection.execute("PRAGMA foreign_keys = OFF")
    try:
        with database.write_transaction(connection):
            if database._read_pinboard_schema_version(connection) == 22:
                database._verify_current_schema(connection)
                return False
            database._verify_v21_schema(connection)
            database.verify_database_integrity(connection)
            statements = {name: sql for _, name, _, sql in database._build_expected_schema_signature()}
            connection.execute("CREATE TEMP TABLE saved_attempts AS SELECT * FROM attempts")
            connection.execute("DROP TABLE attempts")
            connection.execute("ALTER TABLE project_meta RENAME TO project_meta_v21")
            for name in ("project_meta", "attempts", "one_live_attempt_per_item"):
                statement = statements[name]
                assert statement is not None
                connection.execute(statement)
            connection.execute("INSERT INTO attempts SELECT * FROM saved_attempts")
            connection.execute("DROP TABLE saved_attempts")
            connection.execute(
                """INSERT INTO project_meta
                   SELECT singleton, application, 22, revision, queue_revision, host_epoch, created_at, updated_at
                   FROM project_meta_v21"""
            )
            connection.execute("DROP TABLE project_meta_v21")
            database._verify_current_schema(connection)
            database.verify_database_integrity(connection)
            if (
                expected_postimage is not None
                and migration_database.schema_logical_digest(connection) != expected_postimage
            ):
                raise StorageError(
                    StorageErrorCode.INVALID_STATE,
                    "Review-pause migration differs from its preview. The v21 board is unchanged.",
                )
    finally:
        connection.execute("PRAGMA foreign_keys = ON")
    return True


def inspect_v21_migration(path: Path) -> tuple[str, str]:
    """Predict the exact v22 postimage without changing the selected ledger."""
    return migration_database.inspect_label_free_migration(path, _upgrade_v21_connection, "v21")


def migrate_v21_database(path: Path, expected_postimage: str) -> bool:
    with migration_database.migration_connection(path) as connection:
        return _upgrade_v21_connection(connection, expected_postimage)
