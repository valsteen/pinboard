"""Import verified v22 artifact files and preserve closed-only identities without their payloads."""

import sqlite3
from pathlib import Path

from pinboard.adapters.files.artifacts import read_reference as read_legacy_reference
from pinboard.adapters.sqlite import artifact_blobs, artifact_reachability, artifacts, database
from pinboard.adapters.sqlite.errors import StorageError, StorageErrorCode
from pinboard.adapters.sqlite.migration import database as migration_database


def _upgrade(connection: sqlite3.Connection, work_root: Path, expected_postimage: str | None) -> tuple[int, int]:
    connection.row_factory = sqlite3.Row
    with database.write_transaction(connection):
        database._verify_v22_schema(connection)
        database.verify_database_integrity(connection)
        references = artifacts.read_artifacts(connection)
        predecessor = {name for _, name, _, _ in database._build_v22_schema_signature()}
        current = database._build_expected_schema_signature()
        statements = {name: sql for _, name, _, sql in current}
        connection.execute("ALTER TABLE project_meta RENAME TO project_meta_v22")
        for table_name in ("project_meta", "artifact_blobs"):
            statement = statements[table_name]
            assert statement is not None
            connection.execute(statement)
        connection.execute(
            """INSERT INTO project_meta
               SELECT singleton, application, 23, revision, queue_revision, host_epoch, created_at, updated_at
               FROM project_meta_v22"""
        )
        connection.execute("DROP TABLE project_meta_v22")
        for kind, name, _, sql in current:
            if kind in ("view", "index") and name not in predecessor:
                assert sql is not None
                connection.execute(sql)
        # The new views classify the unchanged relationships before any payload is imported.
        closed_only = artifact_reachability.closed_only_artifacts(connection)
        for reference in references:
            if reference.artifact_ref_id in closed_only:
                connection.execute(
                    "INSERT INTO artifact_blobs (artifact_ref_id, availability) VALUES (?, 'purged')",
                    (reference.artifact_ref_id,),
                )
            else:
                content = read_legacy_reference(work_root, reference)
                artifact_blobs.insert_blob(connection, reference.artifact_ref_id, reference, content)
        # The classification already checked the imported partition. Enable statement guards for subsequent writes.
        for kind, name, _, sql in current:
            if kind == "trigger" and name not in predecessor:
                assert sql is not None
                connection.execute(sql)
        database._verify_current_schema(connection)
        database.verify_database_integrity(connection)
        if (
            expected_postimage is not None
            and migration_database.schema_logical_digest(connection) != expected_postimage
        ):
            raise StorageError(
                StorageErrorCode.INVALID_STATE,
                "Artifact migration differs from the previewed postimage. The v22 ledger is unchanged.",
            )
        return len(references) - len(closed_only), len(closed_only)


def inspect_v22_migration(path: Path) -> tuple[str, tuple[int, int], str]:
    # The postimage digest binds each selected reference, its availability and its verified stored payload.
    return migration_database.preview_label_free_migration(
        path, lambda connection, expected: _upgrade(connection, path.parent, expected), "v22"
    )


def verify_v22_legacy_artifacts(backup: Path, work_root: Path) -> None:
    """Verify every file that the restored v22 ledger would require, including closed history."""
    try:
        with migration_database.migration_reader(backup) as connection:
            connection.row_factory = sqlite3.Row
            database._verify_v22_schema(connection)
            for reference in artifacts.read_artifacts(connection):
                read_legacy_reference(work_root, reference)
    except sqlite3.Error as error:
        raise database.translate_database_error(error, opening=True).with_database_path(backup) from error


def migrate_v22_database(path: Path, expected_postimage: str) -> bool:
    with migration_database.migration_connection(path) as connection:
        _upgrade(connection, path.parent, expected_postimage)
    return True
