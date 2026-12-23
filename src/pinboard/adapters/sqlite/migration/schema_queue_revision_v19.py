"""Advance one exact v19 ledger to the queue-revision schema."""

import sqlite3
from pathlib import Path

from pinboard.adapters.sqlite import database
from pinboard.adapters.sqlite.errors import StorageError, StorageErrorCode
from pinboard.adapters.sqlite.migration import database as migration_database
from pinboard.adapters.sqlite.state import read_compatibility_state


def _upgrade_v19_connection(connection: sqlite3.Connection, expected_postimage: str | None) -> bool:
    connection.row_factory = sqlite3.Row
    with database.write_transaction(connection):
        if database._read_pinboard_schema_version(connection) == 20:
            database._verify_v20_schema(connection)
            return False
        database._verify_v19_schema(connection)
        database.verify_database_integrity(connection)
        statements = {name: sql for _, name, _, sql in database._build_v20_schema_signature()}
        project_meta = statements["project_meta"]
        assert project_meta is not None

        connection.execute("ALTER TABLE project_meta RENAME TO project_meta_v19")
        connection.execute(project_meta)
        connection.execute(
            """INSERT INTO project_meta
               (singleton, application, schema_version, revision, queue_revision, host_epoch, created_at, updated_at)
               SELECT singleton, application, 20, revision, revision, host_epoch, created_at, updated_at
               FROM project_meta_v19"""
        )
        connection.execute("DROP TABLE project_meta_v19")
        database._verify_v20_schema(connection)
        database.verify_database_integrity(connection)
        read_compatibility_state(connection)
        if (
            expected_postimage is not None
            and migration_database.schema_logical_digest(connection) != expected_postimage
        ):
            raise StorageError(
                StorageErrorCode.INVALID_STATE,
                "Queue-revision migration differs from its preview. The v19 board is unchanged.",
            )
    return True


def inspect_v19_migration(path: Path) -> tuple[str, str]:
    return migration_database.inspect_label_free_migration(path, _upgrade_v19_connection, "v19")


def migrate_v19_database(path: Path, expected_postimage: str) -> bool:
    with migration_database.migration_connection(path) as connection:
        return _upgrade_v19_connection(connection, expected_postimage)
