"""Import verified v22 artifact files and preserve closed-only identities without their payloads."""

import sqlite3
from pathlib import Path

from pinboard.adapters.sqlite import artifact_blobs, artifact_reachability, artifacts, database
from pinboard.adapters.sqlite.errors import StorageError, StorageErrorCode
from pinboard.adapters.sqlite.migration import database as migration_database
from pinboard.adapters.sqlite.migration.legacy_artifacts import read_legacy_reference
from pinboard.adapters.sqlite.models import AttemptIdRow, ItemIdRow
from pinboard.application import stored_state, work_brief_models, work_briefs
from pinboard.domain import work_models
from pinboard.domain.identifiers import ArtifactRefId, AttemptId, WorkItemId


def _select_staged_briefs(
    connection: sqlite3.Connection, references: tuple[stored_state.ArtifactReference, ...]
) -> dict[AttemptId, list[stored_state.ArtifactReference]]:
    selected: dict[AttemptId, list[stored_state.ArtifactReference]] = {
        database.decode_row(row, AttemptIdRow).attempt_id: []
        for row in connection.execute(
            """SELECT DISTINCT ownership.attempt_id FROM artifact_ownership AS ownership
               WHERE NOT EXISTS (SELECT 1 FROM attempts WHERE attempt_id = ownership.attempt_id)"""
        )
    }
    for reference in references:
        if reference.kind != work_models.ArtifactKind.BRIEF:
            continue
        for owner in reference.owners:
            if (candidates := selected.get(owner.attempt_id)) is None:
                continue
            if not candidates or reference.revision > candidates[0].revision:
                candidates[:] = [reference]
            elif reference.revision == candidates[0].revision and reference not in candidates:
                candidates.append(reference)
    return selected


def _backfill_item_ownership(
    connection: sqlite3.Connection,
    work_root: Path,
    references: tuple[stored_state.ArtifactReference, ...],
    create_ownership: str,
) -> dict[ArtifactRefId, bytes]:
    staged = _select_staged_briefs(connection, references)
    work_items = {
        database.decode_row(row, ItemIdRow).item_id for row in connection.execute("SELECT item_id FROM work_items")
    }
    verified: dict[ArtifactRefId, bytes] = {}
    staged_items: list[tuple[AttemptId, WorkItemId]] = []
    for attempt_id, candidates in staged.items():
        if len(candidates) != 1:
            raise StorageError(
                StorageErrorCode.INVALID_STATE,
                f"Expected one latest accepted staged brief for v22 attempt '{attempt_id}', found {len(candidates)}.",
            )
        (reference,) = candidates
        data = verified.get(reference.artifact_ref_id)
        if data is None:
            data = read_legacy_reference(work_root, reference)
            verified[reference.artifact_ref_id] = data
        brief = work_briefs.decode_canonical_historical_work_brief(data)
        if isinstance(brief, work_brief_models.WorkBriefFailure):
            raise StorageError(
                StorageErrorCode.INVALID_STATE, f"Cannot verify staged brief '{reference.selector}': {brief.message}"
            )
        if (brief.attempt_id, brief.artifact_revision) != (
            attempt_id,
            reference.revision,
        ) or brief.item_id not in work_items:
            raise StorageError(
                StorageErrorCode.INVALID_STATE,
                f"Staged brief '{reference.selector}' does not verify its v22 attempt, revision and owning item.",
            )
        staged_items.append((attempt_id, WorkItemId(brief.item_id)))
    connection.execute("ALTER TABLE artifact_ownership RENAME TO artifact_ownership_v22")
    connection.execute(create_ownership)
    connection.execute("CREATE TEMP TABLE staged_owners (attempt_id TEXT PRIMARY KEY, item_id TEXT NOT NULL)")
    connection.executemany("INSERT INTO staged_owners VALUES (?, ?)", staged_items)
    connection.execute(
        """INSERT INTO artifact_ownership (artifact_ref_id, attempt_id, ownership_json, item_id)
           SELECT ownership.artifact_ref_id, ownership.attempt_id, ownership.ownership_json,
                  COALESCE(attempts.item_id, staged_owners.item_id)
           FROM artifact_ownership_v22 AS ownership
           LEFT JOIN attempts USING (attempt_id)
           LEFT JOIN staged_owners USING (attempt_id)"""
    )
    connection.execute("DROP TABLE staged_owners")
    connection.execute("DROP TABLE artifact_ownership_v22")
    return verified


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
        create_ownership = statements["artifact_ownership"]
        assert create_ownership is not None
        verified = _backfill_item_ownership(connection, work_root, references, create_ownership)
        for kind, name, table, sql in current:
            if kind in ("view", "index") and (name not in predecessor or table == "artifact_ownership"):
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
                content = verified.get(reference.artifact_ref_id)
                if content is None:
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
