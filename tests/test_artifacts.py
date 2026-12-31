import sqlite3
import tempfile
import traceback
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from threading import Barrier
from typing import Never, override
from unittest.mock import patch

from pinboard.adapters.artifact_repository import ArtifactRepository
from pinboard.adapters.files.artifacts import read_reference as read_legacy_reference
from pinboard.adapters.files.errors import (
    ArtifactError,
    ArtifactErrorCode,
)
from pinboard.adapters.files.file_io import resolve_durable_roots
from pinboard.adapters.sqlite.database import initialize_database, open_database
from pinboard.adapters.sqlite.errors import SQLiteReadOnlyError, StorageError, StorageErrorCode
from pinboard.adapters.sqlite.models import OpenMode
from pinboard.adapters.sqlite.store import SQLiteWorkStore
from pinboard.application import artifact_identity
from pinboard.application.artifact_publication import (
    AcceptedArtifactPublication,
    ArtifactAcceptanceFailure,
    UnconfirmedWriteDetails,
    UnpublishedFailureDetails,
    publish_accepted_artifact,
)
from pinboard.application.artifacts import ArtifactRef, NewArtifact
from pinboard.domain import work_models
from pinboard.domain.errors import (
    DecisionFailure,
    DecisionFailureCode,
    RetryDisposition,
)
from tests.artifact_support import write_revision
from tests.domain_support import expect_success
from tests.sqlite_support import block_sqlite_commit
from tests.support import SQLITE_NOW, complete_sqlite_state, initialize_store


class _AlwaysReadOnlyArtifactStore(SQLiteWorkStore):
    @override
    def accept_artifact_reference(
        self,
        published: ArtifactRef,
        accepted_at: datetime,
        ownership: artifact_identity.Ownership | None,
    ) -> Never:
        del published, accepted_at, ownership
        raise SQLiteReadOnlyError(self._path)


class _BarrierArtifactPreparer:
    def __init__(self, repository: ArtifactRepository, barrier: Barrier) -> None:
        self.repository = repository
        self.barrier = barrier

    @property
    def work_root(self) -> Path:
        return self.repository.work_root

    def prepare(self, artifact: NewArtifact) -> ArtifactRef:
        self.barrier.wait(timeout=5)
        return self.repository.prepare(artifact)


def _publish_to_readonly_store(
    store: _AlwaysReadOnlyArtifactStore,
    publisher: _BarrierArtifactPreparer,
    artifact: NewArtifact,
) -> ArtifactAcceptanceFailure:
    result = publish_accepted_artifact(store, publisher, artifact, SQLITE_NOW, ownership=None)
    if isinstance(result, ArtifactAcceptanceFailure):
        return result
    raise AssertionError("Read-only artifact acceptance unexpectedly succeeded.")


class ArtifactPersistenceTest(unittest.TestCase):
    def test_artifact_acceptance_reports_commit_outcome_as_unconfirmed(self) -> None:
        class UnacknowledgedCommit(sqlite3.Connection):
            @override
            def commit(self) -> None:
                super().commit()
                error = sqlite3.OperationalError("commit acknowledgement unavailable")
                error.sqlite_errorcode = sqlite3.SQLITE_BUSY
                raise error

        project = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        roots = resolve_durable_roots(project)
        initialize_database(roots, SQLITE_NOW)
        repository = ArtifactRepository(roots)
        store = SQLiteWorkStore(roots.database_path)
        artifact = NewArtifact(work_models.ArtifactKind.EVIDENCE, "unacknowledged", 1, ".md", b"proof\n")
        connection = sqlite3.connect(roots.database_path, isolation_level=None, factory=UnacknowledgedCommit)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        with patch("pinboard.adapters.sqlite.persistence.open_database", return_value=connection):
            outcome = publish_accepted_artifact(store, repository, artifact, SQLITE_NOW, None)

        assert isinstance(outcome, ArtifactAcceptanceFailure)
        assert isinstance(outcome.details, UnconfirmedWriteDetails)
        self.assertEqual(RetryDisposition.DO_NOT_RETRY, outcome.details.retry)
        self.assertEqual((), outcome.details.changed_surfaces)
        persisted = SQLiteWorkStore(roots.database_path).read_artifact_reference(artifact.kind, artifact.key, 1)
        assert persisted is not None
        self.assertEqual(outcome.identity.selector, persisted.selector)

    def test_artifact_acceptance_recovers_after_real_busy_commit_rollback(self) -> None:
        project = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        roots = resolve_durable_roots(project)
        initialize_database(roots, SQLITE_NOW)
        store = SQLiteWorkStore(roots.database_path)
        repository = ArtifactRepository(roots)
        artifact = NewArtifact(work_models.ArtifactKind.EVIDENCE, "contended", 1, ".md", b"proof\n")
        before = store.validated_snapshot()
        with block_sqlite_commit(roots.database_path):
            failed = publish_accepted_artifact(store, repository, artifact, SQLITE_NOW, None)
            assert isinstance(failed, ArtifactAcceptanceFailure)
            self.assertIsInstance(failed.cause, StorageError)
            assert isinstance(failed.cause, StorageError)
            self.assertEqual(StorageErrorCode.BUSY, failed.cause.code)
            self.assertEqual(RetryDisposition.RETRY_SAME_INPUT, failed.details.retry)
            assert isinstance(failed.details, UnpublishedFailureDetails)
            self.assertFalse((roots.work_root / failed.identity.selector).exists())
            self.assertEqual(before, SQLiteWorkStore(roots.database_path).validated_snapshot())

        accepted = expect_success(publish_accepted_artifact(store, repository, artifact, SQLITE_NOW, None))
        assert isinstance(accepted, AcceptedArtifactPublication)
        self.assertEqual(failed.identity.selector, accepted.reference.selector)
        self.assertTrue(accepted.ledger_changed)
        persisted = SQLiteWorkStore(roots.database_path).validated_snapshot()
        self.assertEqual(before.lifecycle.project.revision + 1, persisted.lifecycle.project.revision)
        self.assertEqual((accepted.reference,), persisted.artifact_references)

    def test_persisted_state_invariant_preserves_traceback(self) -> None:
        project = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        roots = resolve_durable_roots(project)
        initialize_database(roots, SQLITE_NOW)
        store = SQLiteWorkStore(roots.database_path)
        before = store.validated_snapshot()
        for code in (StorageErrorCode.INVARIANT_VIOLATION, StorageErrorCode.INVALID_STATE):
            with self.subTest(code=code):
                artifact = NewArtifact(work_models.ArtifactKind.EVIDENCE, code.value, 1, ".md", b"ready\n")
                failure = StorageError(code, "persisted state is inconsistent")
                with patch.object(store, "accept_artifact_reference", side_effect=failure):
                    try:
                        publish_accepted_artifact(
                            store, ArtifactRepository(roots), artifact, SQLITE_NOW, ownership=None
                        )
                    except StorageError as raised:
                        self.assertIs(failure, raised)
                        self.assertIn("publish_accepted_artifact", "".join(traceback.format_tb(raised.__traceback__)))
                    else:
                        self.fail("Persisted-state invariant became a publication result.")
                self.assertEqual(before, store.validated_snapshot())
                self.assertFalse((roots.work_root / "artifacts" / "evidence" / code.value / "1.md").exists())

    def test_concurrent_readonly_acceptance_never_publishes_bytes(self) -> None:
        project = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        roots = resolve_durable_roots(project)
        initialize_database(roots, SQLITE_NOW)
        repository = ArtifactRepository(roots)
        store = _AlwaysReadOnlyArtifactStore(roots.database_path)
        artifact = NewArtifact(work_models.ArtifactKind.EVIDENCE, "concurrent", 1, ".md", b"ready\n")
        before = store.validated_snapshot()
        barrier = Barrier(2)
        preparers = (_BarrierArtifactPreparer(repository, barrier), _BarrierArtifactPreparer(repository, barrier))

        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = tuple(
                executor.submit(_publish_to_readonly_store, store, preparer, artifact) for preparer in preparers
            )
            failures = tuple(future.result() for future in futures)

        for failure in failures:
            self.assertIsInstance(failure.details, UnpublishedFailureDetails)
            self.assertIsInstance(failure.cause, SQLiteReadOnlyError)
            self.assertEqual(RetryDisposition.DO_NOT_RETRY, failure.details.retry)
            self.assertFalse((roots.work_root / failure.identity.selector).exists())
        self.assertEqual(before, store.validated_snapshot())

    def test_accepting_transaction_verifies_bytes_and_fresh_reload_contains_reference(self) -> None:
        project = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        roots = resolve_durable_roots(project)
        initialize_database(roots, SQLITE_NOW)
        store = SQLiteWorkStore(roots.database_path)
        initialize_store(store, complete_sqlite_state())
        published = write_revision(
            roots,
            NewArtifact(work_models.ArtifactKind.EVIDENCE, "review-a", 1, ".md", b"ready\n"),
        )

        accepted = expect_success(store.accept_artifact_reference(published, SQLITE_NOW, ownership=None))

        reloaded = SQLiteWorkStore(roots.database_path).validated_snapshot()
        self.assertTrue(accepted.ledger_changed)
        self.assertIn(accepted.reference, reloaded.artifact_references)
        self.assertEqual(13, reloaded.lifecycle.project.revision)

    def test_latest_artifact_reference_is_selected_by_exact_kind_and_key(self) -> None:
        project = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        roots = resolve_durable_roots(project)
        initialize_database(roots, SQLITE_NOW)
        store = SQLiteWorkStore(roots.database_path)
        initialize_store(store, complete_sqlite_state())
        for revision in (1, 3, 2):
            published = write_revision(
                roots,
                NewArtifact(
                    work_models.ArtifactKind.EVIDENCE,
                    "blocking-review",
                    revision,
                    ".json",
                    f"{revision}\n".encode(),
                ),
            )
            expect_success(store.accept_artifact_reference(published, SQLITE_NOW, ownership=None))

        latest = store.read_latest_artifact_reference(work_models.ArtifactKind.EVIDENCE, "blocking-review")
        assert latest is not None
        self.assertEqual(3, latest.revision)
        self.assertIsNone(store.read_latest_artifact_reference(work_models.ArtifactKind.RESULT, "blocking-review"))
        self.assertIsNone(store.read_latest_artifact_reference(work_models.ArtifactKind.EVIDENCE, "other"))

    def test_reference_verification_rejects_escape_size_and_digest(self) -> None:
        project = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        roots = resolve_durable_roots(project)
        reference = write_revision(
            roots,
            NewArtifact(work_models.ArtifactKind.EVIDENCE, "review-a", 1, ".json", b"{}\n"),
        )

        for changed in (
            replace(reference, selector="../outside"),
            replace(reference, size_bytes=reference.size_bytes + 1),
            replace(reference, content_sha256="0" * 64),
        ):
            with self.subTest(reference=changed), self.assertRaises(ArtifactError):
                read_legacy_reference(roots.work_root, changed)

    def test_artifact_identity_and_publication_failure_matrix_is_stable(self) -> None:
        project = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        roots = resolve_durable_roots(project)
        invalid = (
            NewArtifact(work_models.ArtifactKind.BRIEF, "../escape", 1, ".json", b"x"),
            NewArtifact(work_models.ArtifactKind.BRIEF, "brief", 0, ".json", b"x"),
            NewArtifact(work_models.ArtifactKind.BRIEF, "brief", 1, "json", b"x"),
        )
        for artifact in invalid:
            with self.subTest(artifact=artifact), self.assertRaises(ArtifactError) as raised:
                write_revision(roots, artifact)
            self.assertEqual(ArtifactErrorCode.STORAGE_INVARIANT_VIOLATION, raised.exception.code)

        published = write_revision(roots, NewArtifact(work_models.ArtifactKind.BRIEF, "brief", 1, ".json", b"x"))
        for selector in (
            "artifacts/briefs/other/1.json",
            "artifacts/briefs/brief/not-a-revision.json",
            "artifacts/briefs/brief/1.json/extra",
        ):
            with self.subTest(selector=selector), self.assertRaises(ArtifactError):
                read_legacy_reference(roots.work_root, replace(published, selector=selector))

    def test_artifact_acceptance_reuses_identical_reference_without_mutation(self) -> None:
        project = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        roots = resolve_durable_roots(project)
        initialize_database(roots, SQLITE_NOW)
        store = SQLiteWorkStore(roots.database_path)
        initialize_store(store, complete_sqlite_state())
        published = write_revision(
            roots,
            NewArtifact(work_models.ArtifactKind.EVIDENCE, "review-reuse", 1, ".md", b"ready\n"),
        )
        accepted = expect_success(store.accept_artifact_reference(published, SQLITE_NOW, ownership=None))
        before_retry = store.validated_snapshot()
        retry = expect_success(store.accept_artifact_reference(published, SQLITE_NOW, ownership=None))
        self.assertEqual(accepted.reference, retry.reference)
        self.assertFalse(retry.ledger_changed)
        self.assertEqual(before_retry, store.validated_snapshot())

    def test_expected_stale_artifact_acceptance_returns_failure_and_rolls_back(self) -> None:
        project = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        roots = resolve_durable_roots(project)
        initialize_database(roots, SQLITE_NOW)
        store = SQLiteWorkStore(roots.database_path)
        initialize_store(store, complete_sqlite_state())
        published = write_revision(
            roots,
            NewArtifact(work_models.ArtifactKind.EVIDENCE, "stale-artifact", 1, ".md", b"ready\n"),
        )
        before = store.validated_snapshot()
        connection = open_database(roots.database_path, OpenMode.READ_WRITE)
        connection.execute(
            """
            CREATE TEMP TRIGGER arrange_real_artifact_staleness
            BEFORE INSERT ON artifact_refs
            BEGIN
                UPDATE project_meta SET revision = revision + 1 WHERE singleton = 1;
            END
            """
        )
        with patch("pinboard.adapters.sqlite.persistence.open_database", return_value=connection):
            result = store.accept_artifact_reference(published, SQLITE_NOW, ownership=None)

        self.assertIsInstance(result, DecisionFailure)
        assert isinstance(result, DecisionFailure)
        self.assertEqual(DecisionFailureCode.ACTION_NOT_AVAILABLE, result.code)
        with self.assertRaises(sqlite3.ProgrammingError):
            connection.execute("SELECT 1")
        self.assertEqual(before, store.validated_snapshot())


if __name__ == "__main__":
    unittest.main()
