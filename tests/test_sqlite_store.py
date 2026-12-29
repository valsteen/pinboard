import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import msgspec

from pinboard.adapters.files.errors import FileIOError, FileIOErrorCode, ImmutableFilePublishedError
from pinboard.adapters.files.file_io import (
    atomic_replace,
    create_immutable,
    ensure_child_directory,
    ensure_directory_chain,
    resolve_durable_roots,
)
from pinboard.adapters.sqlite.database import (
    _sync_directory as sync_database_directory,
)
from pinboard.adapters.sqlite.database import (
    initialize_database,
    open_database,
    read_operation,
    read_schema_bytes,
    write_transaction,
)
from pinboard.adapters.sqlite.errors import StorageError, StorageErrorCode
from pinboard.adapters.sqlite.models import OpenMode
from pinboard.adapters.sqlite.store import SQLiteWorkStore
from pinboard.application import stored_state
from pinboard.application.mutations import project_transition_mutation
from pinboard.domain import authority_models, decision_models, history, work_models
from pinboard.domain.decisions import available_actions as available_actions_outcome
from pinboard.domain.decisions import decide as decision_outcome
from pinboard.domain.errors import DecisionFailure, DecisionFailureCode
from pinboard.domain.history import work_item_definition_digest
from pinboard.domain.identifiers import (
    ArtifactRefId,
    AttemptId,
    CandidateId,
    HostId,
    LeaseId,
    TaskId,
    WorkItemId,
)
from pinboard.domain.ledger import LedgerSnapshot
from tests.decision_support import project_decision_snapshot
from tests.domain_support import TEST_HOLD, expect_success, plain_pause
from tests.domain_support import replace as replace_dataclass
from tests.support import SQLITE_NOW, complete_sqlite_state, initialize_store, mutation_allocation


def available_actions(
    snapshot: LedgerSnapshot, actor: decision_models.ActorAuthority
) -> tuple[decision_models.Action, ...]:
    return expect_success(available_actions_outcome(snapshot, actor))


def decide(
    snapshot: LedgerSnapshot, command: decision_models.TransitionCommand, now: datetime
) -> decision_models.TransitionDecision:
    result = expect_success(decision_outcome(snapshot, command, now))
    if not isinstance(result, decision_models.TransitionDecision):
        raise AssertionError(f"Expected a non-checkpoint decision, received {result!r}")
    return result


class SQLiteStoreTest(unittest.TestCase):
    def _store(self, *, populated: bool = True) -> tuple[Path, SQLiteWorkStore]:
        project = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        roots = resolve_durable_roots(project)
        initialize_database(roots, SQLITE_NOW)
        store = SQLiteWorkStore(roots.database_path)
        if populated:
            state = complete_sqlite_state()
            initialize_store(store, state)
        return roots.database_path, store

    def _assert_state_rejected(self, state_name: str, state: stored_state.StoredWorkState) -> None:
        path, store = self._store(populated=False)
        self.assertTrue(path.exists())
        with self.subTest(state_name=state_name), self.assertRaises(StorageError) as raised:
            initialize_store(store, state)
        self.assertEqual(StorageErrorCode.INVARIANT_VIOLATION, raised.exception.code, state_name)
        self.assertEqual(0, store.validated_snapshot().lifecycle.project.revision)

    def _assert_action_not_available[T, Code: DecisionFailureCode](self, result: T | DecisionFailure[Code]) -> None:
        self.assertIsInstance(result, DecisionFailure)
        assert isinstance(result, DecisionFailure)
        self.assertEqual(DecisionFailureCode.ACTION_NOT_AVAILABLE, result.code)

    def test_active_preparation_requires_ready_item_and_current_definition(self) -> None:
        state = complete_sqlite_state()
        definition = next(
            value for value in state.lifecycle.definition_revisions if value.item_id == WorkItemId("work-c")
        )
        lease = stored_state.StoredPreparationLease(
            WorkItemId("work-c"),
            1,
            definition.revision,
            definition.digest,
            SQLITE_NOW,
            SQLITE_NOW + timedelta(minutes=5),
            authority_models.PreparationLeaseStatus.ACTIVE,
        )
        authority = replace_dataclass(
            state.authority,
            preparation_counters=(stored_state.PreparationLeaseCounter(WorkItemId("work-c"), 1),),
            preparation_generations=(
                stored_state.PreparationLeaseGeneration(
                    WorkItemId("work-c"), 1, LeaseId("preparation-c"), TaskId("preparer-c"), HostId("host-a")
                ),
            ),
            preparation_leases=(lease,),
        )
        non_ready_items = tuple(
            replace_dataclass(value, state=stored_state.StoredWorkItemState.ACTIVE)
            if value.item_id == WorkItemId("work-c")
            else value
            for value in state.lifecycle.work_items
        )
        self._assert_state_rejected(
            "active preparation for non-ready item",
            replace_dataclass(
                state,
                lifecycle=replace_dataclass(state.lifecycle, work_items=non_ready_items),
                authority=authority,
            ),
        )

        revised_definition = replace_dataclass(definition.definition, title="Revised work C")
        revised_digest = expect_success(work_item_definition_digest(revised_definition))
        revision = replace_dataclass(
            definition,
            revision=2,
            digest=revised_digest,
            definition=revised_definition,
            before_digest=definition.digest,
            after_digest=revised_digest,
        )
        revised_state = replace_dataclass(
            state,
            lifecycle=replace_dataclass(
                state.lifecycle,
                definition_revisions=(*state.lifecycle.definition_revisions, revision),
            ),
            authority=authority,
        )
        self._assert_state_rejected("active preparation for stale definition", revised_state)

        inactive = replace_dataclass(lease, state=authority_models.PreparationLeaseStatus.RELEASED)
        _path, store = self._store(populated=False)
        initialize_store(
            store,
            replace_dataclass(
                revised_state,
                authority=replace_dataclass(authority, preparation_leases=(inactive,)),
            ),
        )
        self.assertEqual(
            authority_models.PreparationLeaseStatus.RELEASED,
            store.validated_snapshot().authority.preparation_leases[0].state,
        )

    def test_schema_identity_initialization_and_reopen_contract(self) -> None:
        path, store = self._store(populated=False)
        self.assertEqual({"state.sqlite3"}, {entry.name for entry in path.parent.iterdir() if entry.is_file()})
        with closing(open_database(path, OpenMode.READ_ONLY)) as connection:
            self.assertEqual(0, connection.execute("SELECT revision FROM project_meta").fetchone()[0])
        for case in ("first writer", "established WAL"):
            with self.subTest(case=case), store.write() as transaction:
                connection = transaction.connection
                self.assertEqual("wal", connection.execute("PRAGMA journal_mode").fetchone()[0])
                self.assertEqual(10_000, connection.execute("PRAGMA busy_timeout").fetchone()[0])
                self.assertEqual(2, connection.execute("PRAGMA synchronous").fetchone()[0])
                self.assertEqual(1, connection.execute("PRAGMA foreign_keys").fetchone()[0])
        initialize_store(store, complete_sqlite_state())
        self.assertEqual(complete_sqlite_state(), store.validated_snapshot())
        with closing(open_database(path, OpenMode.READ_ONLY)) as connection:
            self.assertEqual(1, connection.execute("PRAGMA foreign_keys").fetchone()[0])
            self.assertEqual("wal", connection.execute("PRAGMA journal_mode").fetchone()[0])
            attempts = {row[1]: row for row in connection.execute("PRAGMA table_info(attempts)")}
            self.assertIsNone(attempts["brief_artifact_kind"][4])

    def test_runtime_reads_committed_revision_from_wal_before_checkpoint(self) -> None:
        path, store = self._store(populated=False)
        with closing(open_database(path, OpenMode.READ_WRITE)) as writer:
            writer.execute("PRAGMA wal_autocheckpoint = 0")
            before = path.read_bytes()
            with write_transaction(writer):
                writer.execute("UPDATE project_meta SET revision = 1")
            self.assertEqual(before, path.read_bytes())
            self.assertGreater(path.with_name("state.sqlite3-wal").stat().st_size, 0)
            self.assertEqual(1, store.validated_snapshot().lifecycle.project.revision)

    def test_retained_leases_require_their_exact_generation_anchor(self) -> None:
        path, store = self._store()
        connection = sqlite3.connect(path)
        try:
            connection.execute("PRAGMA foreign_keys = OFF")
            connection.execute("DELETE FROM attempt_lease_generations WHERE attempt_id = ?", ("work-a-1",))
            connection.commit()
        finally:
            connection.close()
        with self.assertRaises(StorageError) as attempt_error:
            store.validated_snapshot()
        self.assertEqual(StorageErrorCode.INVALID_STATE, attempt_error.exception.code)

        state = complete_sqlite_state()
        definition = next(
            value for value in state.lifecycle.definition_revisions if value.item_id == WorkItemId("work-c")
        )
        preparation_authority = replace(
            state.authority,
            preparation_counters=(stored_state.PreparationLeaseCounter(WorkItemId("work-c"), 1),),
            preparation_generations=(
                stored_state.PreparationLeaseGeneration(
                    WorkItemId("work-c"), 1, LeaseId("preparation-c"), TaskId("preparer-c"), HostId("host-a")
                ),
            ),
            preparation_leases=(
                stored_state.StoredPreparationLease(
                    WorkItemId("work-c"),
                    1,
                    definition.revision,
                    definition.digest,
                    SQLITE_NOW,
                    SQLITE_NOW + timedelta(minutes=5),
                    authority_models.PreparationLeaseStatus.ACTIVE,
                ),
            ),
        )
        preparation_path, preparation_store = self._store(populated=False)
        initialize_store(preparation_store, replace(state, authority=preparation_authority))
        connection = sqlite3.connect(preparation_path)
        try:
            connection.execute("PRAGMA foreign_keys = OFF")
            connection.execute("DELETE FROM preparation_lease_generations WHERE item_id = ?", ("work-c",))
            connection.commit()
        finally:
            connection.close()
        with self.assertRaises(StorageError) as preparation_error:
            preparation_store.validated_snapshot()
        self.assertEqual(StorageErrorCode.INVALID_STATE, preparation_error.exception.code)

    def test_directory_sync_requires_the_platform_directory_flag(self) -> None:
        directory_flag = os.O_DIRECTORY
        del os.O_DIRECTORY
        try:
            parent = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
            with self.assertRaises(FileIOError) as file_error:
                ensure_child_directory(parent, "child")
            self.assertEqual(FileIOErrorCode.DIRECTORY_SYNC_FAILED, file_error.exception.code)

            with self.assertRaises(StorageError) as database_error:
                sync_database_directory(parent)
            self.assertEqual(StorageErrorCode.IO_ERROR, database_error.exception.code)
        finally:
            os.O_DIRECTORY = directory_flag

        for field, value, expected in (
            ("application", "wrong-application", StorageErrorCode.INVALID_STATE),
            ("schema_version", 0, StorageErrorCode.SCHEMA_UNSUPPORTED),
            ("schema_version", 4, StorageErrorCode.SCHEMA_UNSUPPORTED),
        ):
            tampered, _ = self._store(populated=False)
            connection = sqlite3.connect(tampered)
            try:
                connection.execute("PRAGMA ignore_check_constraints = ON")
                connection.execute(f"UPDATE project_meta SET {field} = ?", (value,))
                connection.commit()
            finally:
                connection.close()
            with self.subTest(field=field, value=value), self.assertRaises(StorageError) as raised:
                open_database(tampered, OpenMode.READ_WRITE)
            self.assertEqual(expected, raised.exception.code)

        malformed, _ = self._store(populated=False)
        connection = sqlite3.connect(malformed)
        try:
            connection.execute("PRAGMA foreign_keys = OFF")
            connection.execute("DROP TABLE transition_history")
            connection.commit()
        finally:
            connection.close()
        with self.assertRaises(StorageError) as malformed_error:
            open_database(malformed, OpenMode.READ_WRITE)
        self.assertEqual(StorageErrorCode.INVALID_STATE, malformed_error.exception.code)

    def test_unsupported_wal_schema_is_rejected_without_mutation(self) -> None:
        unsupported_wal, _ = self._store(populated=False)
        connection = sqlite3.connect(unsupported_wal)
        try:
            self.assertEqual("wal", connection.execute("PRAGMA journal_mode = WAL").fetchone()[0])
            connection.execute("PRAGMA ignore_check_constraints = ON")
            connection.execute("UPDATE project_meta SET schema_version = 4")
            connection.commit()
        finally:
            connection.close()

        def verify_unsupported_open_has_no_effect() -> None:
            before = {path: path.read_bytes() for path in unsupported_wal.parent.iterdir() if path.is_file()}
            for mode in (OpenMode.READ_ONLY, OpenMode.READ_WRITE):
                with self.subTest(mode=mode), self.assertRaises(StorageError) as rejected:
                    open_database(unsupported_wal, mode).close()
                self.assertEqual(StorageErrorCode.SCHEMA_UNSUPPORTED, rejected.exception.code)
                self.assertEqual(
                    before, {path: path.read_bytes() for path in unsupported_wal.parent.iterdir() if path.is_file()}
                )

        verify_unsupported_open_has_no_effect()
        with closing(sqlite3.connect(unsupported_wal)) as mode_probe:
            self.assertEqual("wal", mode_probe.execute("PRAGMA journal_mode").fetchone()[0])
            mode_probe.execute("PRAGMA ignore_check_constraints = ON")
            mode_probe.execute("UPDATE project_meta SET revision = 1")
            mode_probe.commit()
            self.assertGreater(unsupported_wal.with_name("state.sqlite3-wal").stat().st_size, 0)
            verify_unsupported_open_has_no_effect()

    def test_storage_error_contract_is_stable_across_real_failures(self) -> None:
        path, _store = self._store(populated=False)

        blocker = sqlite3.connect(path, isolation_level=None)
        contender = open_database(path, OpenMode.READ_WRITE)
        try:
            blocker.execute("BEGIN IMMEDIATE")
            contender.execute("PRAGMA busy_timeout = 1")
            with self.assertRaises(StorageError) as busy_error, write_transaction(contender):
                self.fail("a competing immediate writer must not enter the transaction")
            self.assertEqual(StorageErrorCode.BUSY, busy_error.exception.code)
            self.assertTrue(busy_error.exception.retryable)
        finally:
            blocker.rollback()
            blocker.close()
            contender.close()

        read_only = open_database(path, OpenMode.READ_ONLY)
        try:
            with self.assertRaises(StorageError) as read_only_error, write_transaction(read_only):
                read_only.execute("UPDATE project_meta SET revision = revision + 1")
            self.assertEqual(StorageErrorCode.READ_ONLY, read_only_error.exception.code)
        finally:
            read_only.close()

        connection = open_database(path, OpenMode.READ_WRITE)
        try:
            with self.assertRaises(StorageError) as invariant_error, write_transaction(connection):
                connection.execute(
                    "INSERT INTO item_dependencies(item_id, dependency_id, position) VALUES ('missing', 'missing', 0)"
                )
            self.assertEqual(StorageErrorCode.INVARIANT_VIOLATION, invariant_error.exception.code)
            self.assertEqual(0, connection.execute("SELECT revision FROM project_meta").fetchone()[0])

            storage_error = StorageError(StorageErrorCode.IO_ERROR, "injected storage failure")
            with self.assertRaises(StorageError) as preserved, write_transaction(connection):
                raise storage_error
            self.assertIs(storage_error, preserved.exception)

            application_error = RuntimeError("injected application failure")
            with self.assertRaises(RuntimeError) as propagated, write_transaction(connection):
                connection.execute("UPDATE project_meta SET revision = 9")
                raise application_error
            self.assertIs(application_error, propagated.exception)
            self.assertEqual(0, connection.execute("SELECT revision FROM project_meta").fetchone()[0])
        finally:
            connection.close()

        closed = open_database(path, OpenMode.READ_ONLY)
        closed.close()
        with self.assertRaises(StorageError) as read_error, read_operation(closed):
            closed.execute("SELECT 1")
        self.assertEqual(StorageErrorCode.INVALID_STATE, read_error.exception.code)

    def test_database_open_rejects_missing_and_malformed_identity(self) -> None:
        path, _store = self._store(populated=False)
        roots = resolve_durable_roots(path.parents[1])
        with self.assertRaises(StorageError) as existing_database_error:
            initialize_database(roots, SQLITE_NOW)
        self.assertEqual(StorageErrorCode.INVARIANT_VIOLATION, existing_database_error.exception.code)

        missing_database = path.with_name("missing.sqlite3")
        with self.assertRaises(StorageError) as missing_database_error:
            open_database(missing_database, OpenMode.READ_ONLY)
        self.assertEqual(StorageErrorCode.IO_ERROR, missing_database_error.exception.code)

        no_metadata = path.with_name("no-metadata.sqlite3")
        sqlite3.connect(no_metadata).close()
        with self.assertRaises(StorageError) as no_metadata_error:
            open_database(no_metadata, OpenMode.READ_WRITE)
        self.assertEqual(StorageErrorCode.INVALID_STATE, no_metadata_error.exception.code)

        incomplete_schema = path.with_name("incomplete-schema.sqlite3")
        connection = sqlite3.connect(incomplete_schema)
        try:
            connection.execute(
                "CREATE TABLE project_meta (singleton INTEGER, application TEXT, schema_version INTEGER)"
            )
            connection.execute("INSERT INTO project_meta VALUES (1, 'pinboard', 6)")
            connection.commit()
        finally:
            connection.close()
        with self.assertRaises(StorageError) as incomplete_schema_error:
            open_database(incomplete_schema, OpenMode.READ_WRITE)
        self.assertEqual(StorageErrorCode.INVALID_STATE, incomplete_schema_error.exception.code)

        invalid_types = path.with_name("invalid-types.sqlite3")
        invalid_types_connection = sqlite3.connect(invalid_types)
        try:
            invalid_types_connection.execute("CREATE TABLE project_meta (application, schema_version)")
            invalid_types_connection.execute("INSERT INTO project_meta VALUES (7, 'sqlite-v6')")
            invalid_types_connection.commit()
        finally:
            invalid_types_connection.close()
        with self.assertRaises(StorageError) as invalid_types_error:
            open_database(invalid_types, OpenMode.READ_WRITE)
        self.assertEqual(StorageErrorCode.INVALID_STATE, invalid_types_error.exception.code)

    def test_schema_initialization_failures_are_stable(self) -> None:
        path, _store = self._store(populated=False)
        malformed = path.with_name("malformed.sqlite3")
        malformed_connection = sqlite3.connect(malformed)
        try:
            malformed_connection.execute("CREATE TABLE project_meta (application, schema_version)")
            malformed_connection.executemany(
                "INSERT INTO project_meta VALUES (?, ?)",
                (("pinboard", 1), ("pinboard", 1)),
            )
            malformed_connection.commit()
        finally:
            malformed_connection.close()
        with self.assertRaises(StorageError) as metadata_error:
            open_database(malformed, OpenMode.READ_WRITE)
        self.assertEqual(StorageErrorCode.INVALID_STATE, metadata_error.exception.code)

        with (
            patch("pathlib.Path.read_bytes", side_effect=OSError("injected schema read failure")),
            self.assertRaises(StorageError) as schema_error,
        ):
            read_schema_bytes()
        self.assertEqual(StorageErrorCode.IO_ERROR, schema_error.exception.code)

        interrupted_project = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        interrupted_roots = resolve_durable_roots(interrupted_project)
        with (
            patch("pinboard.adapters.sqlite.database.read_schema_bytes", return_value=b"\xff"),
            self.assertRaises(StorageError) as initialize_error,
        ):
            initialize_database(interrupted_roots, SQLITE_NOW)
        self.assertEqual(StorageErrorCode.IO_ERROR, initialize_error.exception.code)
        self.assertFalse(interrupted_roots.database_path.exists())

    def test_database_publication_failures_leave_no_accepted_file(self) -> None:
        project = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        roots = resolve_durable_roots(project)
        with (
            patch(
                "pinboard.adapters.sqlite.database._sync_database",
                side_effect=StorageError(StorageErrorCode.IO_ERROR, "injected database synchronization failure"),
            ),
            self.assertRaises(StorageError) as synchronization_error,
        ):
            initialize_database(roots, SQLITE_NOW)
        self.assertEqual(StorageErrorCode.IO_ERROR, synchronization_error.exception.code)
        self.assertFalse(roots.database_path.exists())

    def test_database_cleanup_failures_preserve_typed_errors_and_resume(self) -> None:
        prepublication_project = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        prepublication_roots = resolve_durable_roots(prepublication_project)
        with (
            patch("pinboard.adapters.sqlite.database.read_schema_bytes", return_value=b"\xff"),
            patch(
                "pinboard.adapters.sqlite.database.Path.unlink",
                side_effect=OSError("injected pre-publication cleanup failure"),
            ),
            self.assertRaises(StorageError) as prepublication_error,
        ):
            initialize_database(prepublication_roots, SQLITE_NOW)
        self.assertEqual(StorageErrorCode.IO_ERROR, prepublication_error.exception.code)
        self.assertFalse(prepublication_roots.database_path.exists())
        initialize_database(prepublication_roots, SQLITE_NOW)

        synchronization_project = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        synchronization_roots = resolve_durable_roots(synchronization_project)
        synchronization_failure = StorageError(
            StorageErrorCode.IO_ERROR,
            "injected final database synchronization failure",
        )
        with (
            patch(
                "pinboard.adapters.sqlite.database._sync_database",
                side_effect=(None, synchronization_failure),
            ),
            patch(
                "pinboard.adapters.sqlite.database.Path.unlink",
                side_effect=OSError("injected published database cleanup failure"),
            ),
            self.assertRaises(StorageError) as synchronization_error,
        ):
            initialize_database(synchronization_roots, SQLITE_NOW)
        self.assertIs(synchronization_failure, synchronization_error.exception)
        initialize_database(synchronization_roots, SQLITE_NOW)

    def test_typed_row_boundary_rejects_malformed_current_state(self) -> None:
        cases = (
            (
                "required timestamp",
                "UPDATE project_meta SET created_at = 'not-a-time'",
            ),
            (
                "optional timestamp",
                """
                UPDATE attempts SET state = 'review', candidate_revision = 'candidate-a',
                    candidate_recorded_at = 'not-a-time' WHERE attempt_id = 'work-a-1'
                """,
            ),
            (
                "stored history input JSON",
                "UPDATE transition_history SET input_json = '{' WHERE history_id = 1",
            ),
            (
                "stored history outcome JSON",
                "UPDATE transition_history SET outcome_json = '{' WHERE history_id = 1",
            ),
            (
                "attempt generation exceeds its counter",
                "UPDATE attempt_lease_counters SET generation_high_water = 2 WHERE attempt_id = 'work-a-1'",
            ),
        )
        for name, statement in cases:
            path, store = self._store()
            connection = sqlite3.connect(path)
            try:
                connection.execute(statement)
                connection.commit()
            finally:
                connection.close()
            with self.subTest(name=name), self.assertRaises(StorageError) as raised:
                store.validated_snapshot()
            self.assertEqual(StorageErrorCode.INVALID_STATE, raised.exception.code)

    def test_durable_root_and_single_file_interruption_contract(self) -> None:
        for failure in range(1, 3):
            project = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
            roots = resolve_durable_roots(project)
            calls = 0

            def interrupt(_path: Path, *, failure_at: int = failure) -> None:
                nonlocal calls
                calls += 1
                if calls == failure_at:
                    raise FileIOError(
                        FileIOErrorCode.DIRECTORY_SYNC_FAILED,
                        "injected directory synchronization stop",
                    )

            with (
                self.subTest(failure=failure),
                patch("pinboard.adapters.files.file_io._sync_directory", side_effect=interrupt),
                self.assertRaises(StorageError) as raised,
            ):
                initialize_database(roots, SQLITE_NOW)
            self.assertEqual(StorageErrorCode.IO_ERROR, raised.exception.code)
            self.assertFalse(roots.database_path.exists())
            initialize_database(roots, SQLITE_NOW)
            self.assertTrue(roots.artifacts_root.is_dir())

        external_parent = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        external = resolve_durable_roots(external_parent, external_parent / "external-work")
        initialize_database(external, SQLITE_NOW)
        self.assertTrue(external.database_path.exists())
        self.assertTrue(external.artifacts_root.is_dir())

        (external_parent / ".codex").mkdir()
        explicit_legacy = resolve_durable_roots(external_parent, external_parent / ".codex" / "work")
        self.assertEqual(external_parent / ".codex" / "work", explicit_legacy.work_root)

        immutable = external.artifacts_root / "evidence.md"
        self.assertTrue(create_immutable(immutable, b"accepted evidence"))
        self.assertEqual(b"accepted evidence", immutable.read_bytes())
        self.assertFalse(create_immutable(immutable, b"accepted evidence"))
        with self.assertRaises(FileIOError):
            create_immutable(immutable, b"replacement")
        replaceable = external.artifacts_root / "view.md"
        atomic_replace(replaceable, b"revision one")
        initial_metadata = replaceable.stat()
        atomic_replace(replaceable, b"revision one")
        unchanged_metadata = replaceable.stat()
        self.assertEqual(b"revision one", replaceable.read_bytes())
        self.assertEqual(
            (initial_metadata.st_ino, initial_metadata.st_mtime_ns),
            (unchanged_metadata.st_ino, unchanged_metadata.st_mtime_ns),
        )
        atomic_replace(replaceable, b"revision two")
        self.assertEqual(b"revision two", replaceable.read_bytes())
        self.assertNotEqual(initial_metadata.st_ino, replaceable.stat().st_ino)

        immutable_staging = external.artifacts_root / "staged-evidence.md"
        with (
            patch("pinboard.adapters.files.file_io.secrets.token_hex", return_value="immutable-token"),
            patch("pinboard.adapters.files.file_io.os.link", wraps=os.link) as linked,
        ):
            create_immutable(immutable_staging, b"staged evidence")
        self.assertEqual(".pinboard-stage-immutable-token", Path(linked.call_args.args[0]).name)

        original_replace = Path.replace

        def replace_staged(source: Path, target: Path) -> Path:
            return original_replace(source, target)

        replace_staging = external.artifacts_root / "staged-view.md"
        with (
            patch("pinboard.adapters.files.file_io.secrets.token_hex", return_value="replace-token"),
            patch(
                "pinboard.adapters.files.file_io.Path.replace",
                autospec=True,
                side_effect=replace_staged,
            ) as replaced_path,
        ):
            atomic_replace(replace_staging, b"staged view")
        self.assertEqual(".pinboard-stage-replace-token", Path(replaced_path.call_args.args[0]).name)

    def test_file_boundary_translates_root_and_publication_failures(self) -> None:
        missing_project = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / "missing-project"
        with self.assertRaises(FileIOError):
            resolve_durable_roots(missing_project)

        project = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        roots = resolve_durable_roots(project)
        with (
            patch("pinboard.adapters.files.file_io.Path.mkdir", side_effect=OSError("injected mkdir failure")),
            self.assertRaises(StorageError) as creation_error,
        ):
            initialize_database(roots, SQLITE_NOW)
        self.assertEqual(StorageErrorCode.IO_ERROR, creation_error.exception.code)
        self.assertFalse(roots.database_path.exists())

        with (
            patch("pinboard.adapters.files.file_io.os.fsync", side_effect=OSError("injected sync failure")),
            self.assertRaises(StorageError) as synchronization_error,
        ):
            initialize_database(roots, SQLITE_NOW)
        self.assertEqual(StorageErrorCode.IO_ERROR, synchronization_error.exception.code)
        self.assertFalse(roots.database_path.exists())

        initialize_database(roots, SQLITE_NOW)
        missing_parent_file = roots.artifacts_root / "missing" / "evidence.md"
        with self.assertRaises(FileIOError):
            create_immutable(missing_parent_file, b"evidence")

        publication = roots.artifacts_root / "publication.md"
        with (
            patch("pinboard.adapters.files.file_io.os.link", side_effect=OSError("injected link failure")),
            self.assertRaises(FileIOError),
        ):
            create_immutable(publication, b"evidence")
        self.assertFalse(publication.exists())

        cleanup_tolerant = roots.artifacts_root / "cleanup-tolerant.md"
        with patch(
            "pinboard.adapters.files.file_io.Path.unlink",
            side_effect=OSError("injected staging cleanup failure"),
        ):
            create_immutable(cleanup_tolerant, b"durable evidence")
        self.assertEqual(b"durable evidence", cleanup_tolerant.read_bytes())

    def test_immutable_publication_reports_post_link_sync_failure_and_reuses_exact_bytes(self) -> None:
        project = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        roots = resolve_durable_roots(project)
        initialize_database(roots, SQLITE_NOW)
        publication = roots.artifacts_root / "post-link.md"
        original_fsync = os.fsync

        def fail_after_link(descriptor: int) -> None:
            if publication.exists():
                raise OSError("injected post-link directory sync failure")
            original_fsync(descriptor)

        with (
            patch("pinboard.adapters.files.file_io.os.fsync", side_effect=fail_after_link),
            self.assertRaises(ImmutableFilePublishedError) as failure,
        ):
            create_immutable(publication, b"published bytes")

        self.assertEqual(publication, failure.exception.path)
        self.assertEqual(FileIOErrorCode.DIRECTORY_SYNC_FAILED, failure.exception.code)
        self.assertEqual(b"published bytes", publication.read_bytes())
        self.assertFalse(create_immutable(publication, b"published bytes"))

    def test_immutable_publication_rejects_non_regular_destinations_and_reuses_linked_files(self) -> None:
        project = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        roots = resolve_durable_roots(project)
        ensure_directory_chain(roots)
        immutable_directory = roots.artifacts_root / "immutable-directory"
        immutable_directory.mkdir()
        immutable_target = roots.artifacts_root / "immutable-target"
        immutable_target.write_bytes(b"accepted evidence")
        immutable_symlink = roots.artifacts_root / "immutable-symlink"
        immutable_symlink.symlink_to(immutable_target)
        dangling_symlink = roots.artifacts_root / "immutable-dangling"
        dangling_symlink.symlink_to(roots.artifacts_root / "missing-target")

        self.assertFalse(create_immutable(immutable_symlink, b"accepted evidence"))
        for collision_path, payload in (
            (immutable_directory, b"accepted evidence"),
            (immutable_symlink, b"different evidence"),
            (dangling_symlink, b"accepted evidence"),
        ):
            with self.subTest(collision_path=collision_path), self.assertRaises(FileIOError) as collision:
                create_immutable(collision_path, payload)
            self.assertEqual(FileIOErrorCode.FILE_ALREADY_EXISTS, collision.exception.code)

    def test_symlinked_durable_directories_resolve_canonically_and_publish(self) -> None:
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        real_repo = base / "real-repo"
        real_repo.mkdir()
        repo_link = base / "repo-link"
        repo_link.symlink_to(real_repo, target_is_directory=True)

        relocated_board = base / "boards" / "project-board"
        relocated_board.mkdir(parents=True)
        (real_repo / ".pinboard").symlink_to(relocated_board, target_is_directory=True)

        relocated_artifacts = base / "artifact-store"
        relocated_artifacts.mkdir()
        (relocated_board / "artifacts").symlink_to(relocated_artifacts, target_is_directory=True)

        external_parent_link = base / "boards-link"
        external_parent_link.symlink_to(relocated_board.parent, target_is_directory=True)
        external_board_link = base / "board-alias"
        external_board_link.symlink_to(relocated_board, target_is_directory=True)

        via_default = resolve_durable_roots(real_repo)
        for candidate in (
            via_default,
            resolve_durable_roots(real_repo, real_repo / ".pinboard"),
            resolve_durable_roots(repo_link),
            resolve_durable_roots(real_repo, external_parent_link / "project-board"),
            resolve_durable_roots(real_repo, external_board_link),
        ):
            self.assertEqual(relocated_board, candidate.work_root)

        ensure_directory_chain(via_default)
        child_target = base / "real-child"
        child_target.mkdir()
        (relocated_artifacts / "linked-child").symlink_to(child_target, target_is_directory=True)
        resolved_child = ensure_child_directory(via_default.artifacts_root, "linked-child")
        self.assertEqual(child_target, resolved_child)

        published = via_default.artifacts_root / "linked-child" / "published.txt"
        self.assertTrue(create_immutable(published, b"symlinked bytes"))
        self.assertEqual(b"symlinked bytes", (child_target / "published.txt").read_bytes())
        replaced = via_default.artifacts_root / "linked-child" / "view.txt"
        atomic_replace(replaced, b"view v1")
        atomic_replace(replaced, b"view v1")
        atomic_replace(replaced, b"view v2")
        self.assertEqual(b"view v2", (child_target / "view.txt").read_bytes())

    def test_broken_durable_directory_links_name_target_and_repair(self) -> None:
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        real_repo = base / "real-repo"
        real_repo.mkdir()
        roots = resolve_durable_roots(real_repo)
        ensure_directory_chain(roots)

        missing_target = base / "missing-directory"
        dangling_link = base / "dangling-link"
        dangling_link.symlink_to(missing_target, target_is_directory=True)
        regular_file = base / "regular.txt"
        regular_file.write_bytes(b"not a directory")
        file_link = base / "file-link"
        file_link.symlink_to(regular_file)
        loop_link = base / "loop-link"
        loop_link.symlink_to(loop_link, target_is_directory=True)

        for broken_link, expected_target, expected_repair in (
            (
                dangling_link,
                missing_target,
                f"Create {missing_target}, or fix or remove the link {dangling_link}, then retry.",
            ),
            (
                file_link,
                regular_file,
                f"Fix or remove the link {file_link}, then retry.",
            ),
            (
                loop_link,
                loop_link,
                f"Fix or remove the link {loop_link}, then retry.",
            ),
        ):
            with self.subTest(broken_link=broken_link.name):
                with self.assertRaises(FileIOError) as repo_error:
                    resolve_durable_roots(broken_link)
                self.assertEqual(FileIOErrorCode.DIRECTORY_VERIFY_FAILED, repo_error.exception.code)
                self.assertIn(str(broken_link), str(repo_error.exception))
                self.assertIn(str(expected_target), str(repo_error.exception))
                self.assertIn(expected_repair, str(repo_error.exception))

                with self.assertRaises(FileIOError) as work_error:
                    resolve_durable_roots(real_repo, broken_link)
                self.assertEqual(FileIOErrorCode.DIRECTORY_VERIFY_FAILED, work_error.exception.code)
                self.assertIn(str(broken_link), str(work_error.exception))
                self.assertIn(str(expected_target), str(work_error.exception))
                self.assertIn(expected_repair, str(work_error.exception))

        dangling_child = roots.artifacts_root / "dangling-child"
        dangling_child.symlink_to(missing_target, target_is_directory=True)
        with self.assertRaises(FileIOError) as child_error:
            ensure_child_directory(roots.artifacts_root, "dangling-child")
        self.assertEqual(FileIOErrorCode.DIRECTORY_VERIFY_FAILED, child_error.exception.code)
        self.assertIn(str(dangling_child), str(child_error.exception))
        self.assertIn(str(missing_target), str(child_error.exception))
        self.assertIn(
            f"Create {missing_target}, or fix or remove the link {dangling_child}, then retry.",
            str(child_error.exception),
        )

    def test_complete_stored_state_and_relational_contract_matrix(self) -> None:
        _path, store = self._store()
        state = complete_sqlite_state()
        self.assertEqual(state, store.validated_snapshot())
        review_items = list(state.lifecycle.work_items)
        review_items[1] = replace(review_items[1], state=stored_state.StoredWorkItemState.REVIEW)
        review_attempt = replace(state.lifecycle.attempts[0], state=work_models.AttemptState.REVIEW)
        review_without_candidate = replace(
            state,
            lifecycle=replace(state.lifecycle, work_items=tuple(review_items), attempts=(review_attempt,)),
        )
        for name, candidate in (("review candidate", review_without_candidate),):
            self._assert_state_rejected(name, candidate)

        collected_anchors = replace(
            state,
            authority=replace(state.authority, attempt_generations=(), attempt_leases=()),
        )
        _path, collected_store = self._store(populated=False)
        initialize_store(collected_store, collected_anchors)
        self.assertEqual(collected_anchors, collected_store.validated_snapshot())

    def test_schema_rejects_removed_and_incomplete_closed_variants(self) -> None:
        path, _store = self._store()
        connection = sqlite3.connect(path)
        try:
            for statement in (
                "UPDATE attempts SET state = 'closed' WHERE attempt_id = 'work-a-1'",
                "UPDATE artifact_refs SET kind = 'plan' WHERE artifact_ref_id = 2",
                "UPDATE artifact_refs SET kind = 'unrecognized' WHERE artifact_ref_id = 2",
                "UPDATE artifact_refs SET kind = 'blocker' WHERE artifact_ref_id = 2",
                "UPDATE proposals SET relation_item_id = NULL WHERE proposal_id = 'zz-proposal-a'",
                """
                UPDATE proposals
                SET disposition = 'accepted', disposition_recorded_at = '2026-08-28T00:00:00+00:00'
                WHERE proposal_id = 'zz-proposal-a'
                """,
            ):
                with self.subTest(statement=statement), self.assertRaises(sqlite3.IntegrityError):
                    connection.execute(statement)
                connection.rollback()
        finally:
            connection.close()

    def test_candidate_and_relational_acceptance_matrix(self) -> None:
        state = complete_sqlite_state()
        same_identity_other_kind = replace(
            state.artifact_references[2],
            artifact_ref_id=ArtifactRefId(4),
            key=state.artifact_references[1].key,
            selector="artifacts/evidence/same-key.md",
        )
        accepted_relational_state = replace(
            state,
            artifact_references=(*state.artifact_references, same_identity_other_kind),
        )
        _accepted_path, accepted_store = self._store(populated=False)
        initialize_store(accepted_store, accepted_relational_state)
        self.assertEqual(accepted_relational_state, accepted_store.validated_snapshot())

        for item_state, attempt_state, candidate, accepted in (
            (stored_state.StoredWorkItemState.ACTIVE, work_models.AttemptState.ACTIVE, "candidate-a", False),
            (stored_state.StoredWorkItemState.PAUSED, work_models.AttemptState.PAUSED, "candidate-a", True),
            (stored_state.StoredWorkItemState.BLOCKED, work_models.AttemptState.BLOCKED, "candidate-a", False),
            (stored_state.StoredWorkItemState.REVIEW, work_models.AttemptState.REVIEW, None, False),
            (stored_state.StoredWorkItemState.REVIEW, work_models.AttemptState.REVIEW, "candidate-a", True),
            (stored_state.StoredWorkItemState.DONE, work_models.AttemptState.DONE, None, True),
            (stored_state.StoredWorkItemState.DONE, work_models.AttemptState.DONE, "candidate-a", True),
        ):
            items = list(state.lifecycle.work_items)
            items[1] = replace(
                items[1],
                state=item_state,
                outcome_evidence="accepted completion" if item_state == stored_state.StoredWorkItemState.DONE else None,
                queue_position=None if item_state == stored_state.StoredWorkItemState.DONE else items[1].queue_position,
            )
            if item_state == stored_state.StoredWorkItemState.DONE:
                items = [
                    replace(value, queue_position=value.queue_position - 1)
                    if value.queue_position is not None and value.queue_position > 2
                    else value
                    for value in items
                ]
            attempt = replace(
                state.lifecycle.attempts[0],
                state=attempt_state,
                candidate_revision=candidate,
                candidate_recorded_at=None if candidate is None else SQLITE_NOW,
            )
            unblockers = (
                (*state.lifecycle.unblockers, stored_state.StoredUnblocker(items[1].item_id, TEST_HOLD))
                if item_state == stored_state.StoredWorkItemState.PAUSED
                else state.lifecycle.unblockers
            )
            candidate_state = replace(
                state,
                lifecycle=replace(state.lifecycle, work_items=tuple(items), attempts=(attempt,), unblockers=unblockers),
            )
            with self.subTest(item_state=item_state, candidate=candidate, accepted=accepted):
                if accepted:
                    _candidate_path, candidate_store = self._store(populated=False)
                    initialize_store(candidate_store, candidate_state)
                    self.assertEqual(candidate_state, candidate_store.validated_snapshot())
                else:
                    self._assert_state_rejected(f"{item_state.value}/{candidate}", candidate_state)

    def test_domain_decision_commit_staleness_and_failure_rollback(self) -> None:
        _path, store = self._store()
        initial = store.validated_snapshot()
        snapshot = project_decision_snapshot(initial, SQLITE_NOW)
        actor = decision_models.ActorAuthority(
            decision_models.Role.PROJECT, decision_models.AuthorizationKind.PROJECT, 0
        )
        action = next(
            value for value in available_actions(snapshot, actor) if value.kind == decision_models.ActionKind.PAUSE
        )
        assert isinstance(action, decision_models.PauseAction)
        decision = decide(
            snapshot,
            decision_models.PauseCommand(action, plain_pause("Pause at the checkpoint boundary.")),
            SQLITE_NOW,
        )
        mutation = project_transition_mutation(mutation_allocation(initial), decision)

        with store.write() as transaction:
            self.assertEqual(initial, store.validated_snapshot())
            receipt = expect_success(transaction.commit(mutation))
        committed = store.validated_snapshot()
        self.assertEqual(decision_models.ActionKind.PAUSE.value, receipt.receipt.transition.outcome)
        self.assertEqual(13, committed.lifecycle.project.revision)
        self.assertEqual(stored_state.StoredWorkItemState.PAUSED, committed.lifecycle.work_items[1].state)
        self.assertEqual(work_models.AttemptState.PAUSED, committed.lifecycle.attempts[0].state)
        self.assertEqual(decision_models.ActionKind.PAUSE, committed.transition_receipts[-1].action_kind)

        with store.write() as transaction:
            stale = transaction.commit(mutation)
        self._assert_action_not_available(stale)
        self.assertEqual(committed, store.validated_snapshot())

        stale_subject_decision = replace(
            decision,
            action=replace_dataclass(
                decision.action,
                capability=replace_dataclass(
                    decision.action.capability,
                    subject_revision="stale-subject",
                ),
            ),
        )
        with store.write() as transaction:
            stale_subject = transaction.commit(replace(mutation, decision=stale_subject_decision))
        self._assert_action_not_available(stale_subject)
        self.assertEqual(committed, store.validated_snapshot())

        failed_path, failed_store = self._store()
        failed_initial = failed_store.validated_snapshot()
        failed_snapshot = project_decision_snapshot(failed_initial, SQLITE_NOW)
        failed_action = next(
            value
            for value in available_actions(
                failed_snapshot,
                decision_models.ActorAuthority(
                    decision_models.Role.PROJECT,
                    decision_models.AuthorizationKind.PROJECT,
                    0,
                ),
            )
            if value.kind == decision_models.ActionKind.PAUSE
        )
        assert isinstance(failed_action, decision_models.PauseAction)
        failed_decision = decide(
            failed_snapshot,
            decision_models.PauseCommand(failed_action, plain_pause("This write is interrupted.")),
            SQLITE_NOW,
        )
        failed_mutation = project_transition_mutation(mutation_allocation(failed_initial), failed_decision)
        connection = open_database(failed_path, OpenMode.READ_WRITE)
        try:
            with write_transaction(connection):
                connection.execute(
                    """
                    CREATE TRIGGER reject_test_history BEFORE INSERT ON transition_history
                    BEGIN SELECT RAISE(ABORT, 'injected write failure'); END
                    """
                )
        finally:
            connection.close()
        with self.assertRaises(StorageError), failed_store.write() as transaction:
            transaction.commit(failed_mutation)
        cleanup = sqlite3.connect(failed_path)
        try:
            cleanup.execute("DROP TRIGGER reject_test_history")
            cleanup.commit()
        finally:
            cleanup.close()
        self.assertEqual(failed_initial, failed_store.validated_snapshot())

    def test_replacement_and_exact_retention_persist_without_lifecycle_changes(self) -> None:
        _path, store = self._store()
        initial = store.validated_snapshot()
        snapshot = project_decision_snapshot(initial, SQLITE_NOW)
        actor = decision_models.ActorAuthority(
            decision_models.Role.PROJECT, decision_models.AuthorizationKind.PROJECT, 0
        )
        action = next(
            value
            for value in available_actions(snapshot, actor)
            if value.kind == decision_models.ActionKind.RECORD_REPLACEMENT
            and value.capability.subject == WorkItemId("work-c")
        )
        assert isinstance(action, decision_models.RecordReplacementAction)
        decision = decide(
            snapshot,
            decision_models.RecordReplacementCommand(
                action,
                work_models.RecordPlannedReplacementInput(
                    0,
                    WorkItemId("work-b"),
                    "Discard the current partial implementation.",
                    work_models.PlannedReplacementStatus.CURRENT,
                    TaskId("coordinator"),
                ),
            ),
            SQLITE_NOW,
        )
        with store.write() as transaction:
            expect_success(transaction.commit(project_transition_mutation(mutation_allocation(initial), decision)))

        recorded = store.validated_snapshot()
        self.assertEqual(initial.lifecycle.work_items[3].state, recorded.lifecycle.work_items[3].state)
        self.assertEqual(initial.lifecycle.attempts, recorded.lifecycle.attempts)
        self.assertEqual(1, len(recorded.replacements.planned_replacements))
        self.assertEqual(13, recorded.lifecycle.work_items[3].subject_revision)
        self.assertEqual("pinboard-planned-replacement/v1", recorded.transition_receipts[-1].input_schema)

        selected = store.read_current_action_snapshot(SQLITE_NOW)
        relation = selected.current_replacement(WorkItemId("work-c"))
        self.assertIsNotNone(relation)
        assert relation is not None
        retain_action = next(
            value
            for value in available_actions(selected, actor)
            if value.kind == decision_models.ActionKind.RETAIN_TEMPORARILY
            and value.capability.subject == WorkItemId("work-c")
        )
        assert isinstance(retain_action, decision_models.RetainTemporarilyAction)
        retention = decide(
            selected,
            decision_models.RetainTemporarilyCommand(
                retain_action,
                work_models.RetainTemporarilyInput(
                    relation.relation_revision,
                    "Finish the current review before switching.",
                    relation.replacement_cost,
                    TaskId("coordinator"),
                ),
            ),
            SQLITE_NOW,
        )
        with store.write() as transaction:
            expect_success(transaction.commit(project_transition_mutation(mutation_allocation(recorded), retention)))
        retained = store.validated_snapshot()
        self.assertEqual(initial.lifecycle.work_items[3].state, retained.lifecycle.work_items[3].state)
        self.assertEqual(initial.lifecycle.attempts, retained.lifecycle.attempts)
        self.assertEqual(1, len(retained.replacements.dispositions))
        self.assertEqual("pinboard-replacement-disposition/v1", retained.transition_receipts[-1].input_schema)

    def test_runtime_write_scope_propagates_programming_failure_and_closes(self) -> None:
        path, store = self._store()
        before = store.validated_snapshot()
        snapshot = project_decision_snapshot(before, SQLITE_NOW)
        actor = decision_models.ActorAuthority(
            decision_models.Role.PROJECT,
            decision_models.AuthorizationKind.PROJECT,
            0,
        )
        action = next(
            value for value in available_actions(snapshot, actor) if value.kind == decision_models.ActionKind.PAUSE
        )
        assert isinstance(action, decision_models.PauseAction)
        decision = decide(
            snapshot,
            decision_models.PauseCommand(action, plain_pause("This write raises a programming failure.")),
            SQLITE_NOW,
        )
        mutation = project_transition_mutation(mutation_allocation(before), decision)
        application_error = RuntimeError("injected runtime store failure")
        runtime_connection = open_database(path, OpenMode.READ_WRITE)

        with (
            patch("pinboard.adapters.sqlite.persistence.open_database", return_value=runtime_connection),
            patch("pinboard.adapters.sqlite.persistence._persist", side_effect=application_error),
            self.assertRaises(RuntimeError) as propagated,
            store.write() as transaction,
        ):
            transaction.commit(mutation)

        self.assertIs(application_error, propagated.exception)
        with self.assertRaises(sqlite3.ProgrammingError):
            runtime_connection.execute("SELECT 1")
        self.assertEqual(before, store.validated_snapshot())

    def test_pause_updates_only_affected_relations_and_reloads(self) -> None:
        path, store = self._store()
        before = store.validated_snapshot()
        snapshot = project_decision_snapshot(before, SQLITE_NOW)
        actor = decision_models.ActorAuthority(
            decision_models.Role.PROJECT, decision_models.AuthorizationKind.PROJECT, 0
        )
        action = next(
            value for value in available_actions(snapshot, actor) if value.kind == decision_models.ActionKind.PAUSE
        )
        assert isinstance(action, decision_models.PauseAction)
        decision = decide(
            snapshot,
            decision_models.PauseCommand(action, plain_pause("Pause without rewriting unrelated relations.")),
            SQLITE_NOW,
        )

        with store.write() as transaction:
            transaction.connection.execute(
                """
                CREATE TRIGGER reject_unrelated_artifact_rewrite BEFORE DELETE ON artifact_refs
                BEGIN SELECT RAISE(ABORT, 'unrelated artifact relation was rewritten'); END
                """
            )
            transaction.commit(project_transition_mutation(mutation_allocation(before), decision))
            transaction.connection.execute("DROP TRIGGER reject_unrelated_artifact_rewrite")

        reopened = SQLiteWorkStore(path).validated_snapshot()
        self.assertEqual(before.artifact_references, reopened.artifact_references)
        self.assertEqual(stored_state.StoredWorkItemState.PAUSED, reopened.lifecycle.work_items[1].state)
        self.assertEqual(work_models.AttemptState.PAUSED, reopened.lifecycle.attempts[0].state)
        self.assertEqual(before.lifecycle.project.revision + 1, reopened.lifecycle.project.revision)
        self.assertEqual(len(before.transition_receipts) + 1, len(reopened.transition_receipts))
        self.assertEqual(decision_models.ActionKind.PAUSE, reopened.transition_receipts[-1].action_kind)

    def test_direct_completion_is_rejected_before_sqlite_mutation(self) -> None:
        _path, store = self._store()
        before = store.validated_snapshot()
        snapshot = project_decision_snapshot(before, SQLITE_NOW)
        actor = decision_models.ActorAuthority(
            decision_models.Role.PROJECT, decision_models.AuthorizationKind.PROJECT, 0
        )
        action = next(
            value for value in available_actions(snapshot, actor) if value.kind == decision_models.ActionKind.COMPLETE
        )
        assert isinstance(action, decision_models.CompleteAction)
        decision = decision_outcome(
            snapshot,
            decision_models.CompleteCommand(action, work_models.EvidenceInput("accepted direct completion")),
            SQLITE_NOW + timedelta(seconds=1),
        )

        self.assertIsInstance(decision, DecisionFailure)
        self.assertEqual(before, store.validated_snapshot())

    def test_review_submission_commits_exact_caller_supplied_candidate(self) -> None:
        _path, store = self._store()
        before = store.validated_snapshot()
        snapshot = project_decision_snapshot(before, SQLITE_NOW)
        actor = decision_models.ActorAuthority(
            decision_models.Role.WORKER,
            decision_models.AuthorizationKind.ATTEMPT,
            3,
            LeaseId("attempt-lease-a"),
            (AttemptId("work-a-1"),),
        )
        action = next(
            value
            for value in available_actions(snapshot, actor)
            if value.kind == decision_models.ActionKind.SUBMIT_REVIEW
        )
        assert isinstance(action, decision_models.SubmitReviewAction)
        candidate = CandidateId("candidate-from-caller")
        decision = decide(
            snapshot,
            decision_models.SubmitReviewCommand(action, work_models.SubmitReviewInput(candidate)),
            SQLITE_NOW + timedelta(seconds=1),
        )

        with store.write() as transaction:
            transaction.commit(project_transition_mutation(mutation_allocation(before), decision))

        committed = store.validated_snapshot()
        attempt = committed.lifecycle.attempts[0]
        self.assertEqual((work_models.AttemptState.REVIEW, candidate), (attempt.state, attempt.candidate_revision))
        self.assertEqual(SQLITE_NOW + timedelta(seconds=1), attempt.candidate_recorded_at)
        self.assertIn(b'"candidate":"candidate-from-caller"', committed.transition_receipts[-1].outcome_payload)

    def test_review_return_clears_candidate_and_fences_mutation_authority(self) -> None:
        state = complete_sqlite_state()
        items = list(state.lifecycle.work_items)
        items[1] = replace(items[1], state=stored_state.StoredWorkItemState.REVIEW)
        attempt = replace(
            state.lifecycle.attempts[0],
            state=work_models.AttemptState.REVIEW,
            candidate_revision="candidate-a",
            candidate_recorded_at=SQLITE_NOW,
        )
        review_state = replace(
            state,
            lifecycle=replace(state.lifecycle, work_items=tuple(items), attempts=(attempt,)),
        )
        _path, store = self._store(populated=False)
        initialize_store(store, review_state)
        snapshot = project_decision_snapshot(store.validated_snapshot(), SQLITE_NOW)
        actor = decision_models.ActorAuthority(
            decision_models.Role.PROJECT,
            decision_models.AuthorizationKind.PROJECT,
            0,
        )
        action = next(
            value
            for value in available_actions(snapshot, actor)
            if value.kind == decision_models.ActionKind.RETURN_FOR_CORRECTION
        )
        assert isinstance(action, decision_models.ReturnForCorrectionAction)
        decision = decide(
            snapshot,
            decision_models.ReturnForCorrectionCommand(
                action,
                work_models.ReturnForCorrectionInput(
                    "Address the review feedback.",
                    None,
                    None,
                    work_models.CorrectionReturnHistory((), (), "", ready_reviewed=False),
                ),
            ),
            SQLITE_NOW + timedelta(seconds=1),
        )

        with store.write() as transaction:
            transaction.commit(project_transition_mutation(mutation_allocation(review_state), decision))

        returned = store.validated_snapshot()
        returned_attempt = returned.lifecycle.attempts[0]
        self.assertEqual(
            (work_models.AttemptState.ACTIVE, None, None),
            (
                returned_attempt.state,
                returned_attempt.candidate_revision,
                returned_attempt.candidate_recorded_at,
            ),
        )
        self.assertEqual(4, returned.authority.attempt_counters[0].generation_high_water)
        self.assertEqual("revoked", returned.authority.attempt_leases[0].state.value)
        self.assertEqual("transition-receipt/v1", returned.transition_receipts[-1].outcome_schema)
        outcome = msgspec.json.decode(
            returned.transition_receipts[-1].outcome_payload,
            type=history.TransitionReceiptOutcome,
            strict=True,
        )
        self.assertEqual("candidate-a", outcome.candidate)
        self.assertEqual("Address the review feedback.", outcome.evidence)


if __name__ == "__main__":
    unittest.main()
