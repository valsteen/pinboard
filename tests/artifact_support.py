"""Accepted SQLite evidence and legacy artifact fixture helpers."""

from collections.abc import Generator
from contextlib import closing, contextmanager
from hashlib import sha256
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

import msgspec

from pinboard.adapters import lifecycle_artifacts
from pinboard.adapters.files.artifacts import prepare_reference
from pinboard.adapters.files.file_io import DurableRoots, create_immutable
from pinboard.adapters.sqlite.artifact_blobs import read_blob
from pinboard.adapters.sqlite.artifacts import read_artifact_reference_by_id
from pinboard.adapters.sqlite.database import open_database, read_operation
from pinboard.adapters.sqlite.models import OpenMode
from pinboard.application import work_brief_models
from pinboard.application.artifacts import ArtifactRef, NewArtifact
from pinboard.application.project_export import ArtifactAvailability, ProjectExportV13
from pinboard.application.work_brief_compatibility_models import HistoricalVerifiedCompletionReviewPackageV3
from pinboard.application.work_briefs import canonical_completion_review_package_bytes
from pinboard.domain.identifiers import ArtifactRefId
from tests.support import JsonObject


@contextmanager
def capture_completion_package_bytes() -> Generator[list[bytes]]:
    """Observe the bytes prepared by normal completion before its transaction purges them."""
    bodies: list[bytes] = []

    def encode(
        package: work_brief_models.CompletionReviewPackage
        | HistoricalVerifiedCompletionReviewPackageV3
        | work_brief_models.VerifiedCompletionReviewPackage,
    ) -> bytes:
        body = canonical_completion_review_package_bytes(package)
        bodies.append(body)
        return body

    with patch.object(lifecycle_artifacts, "canonical_completion_review_package_bytes", side_effect=encode):
        yield bodies


def check_purged_completion[
    Package: (work_brief_models.CompletionReviewPackage, work_brief_models.VerifiedCompletionReviewPackage)
](test: TestCase, exported: JsonObject, history_id: int, bodies: list[bytes], package_type: type[Package]) -> Package:
    (body,) = bodies
    portable = msgspec.json.decode(msgspec.json.encode(exported), type=ProjectExportV13)
    test.assertEqual((), portable.completion_packages)
    receipt = next(row for row in portable.transitions if row.history_id == history_id)
    test.assertEqual("completion-acceptance/v2", receipt.outcome_schema)
    reference = next(row for row in portable.artifact_references if row.artifact_ref_id == receipt.artifact_ref_id)
    test.assertEqual(
        (ArtifactAvailability.PURGED, sha256(body).hexdigest(), len(body)),
        (reference.availability, reference.content_sha256, reference.size_bytes),
    )
    test.assertFalse(any(row.artifact_ref_id == reference.artifact_ref_id for row in portable.artifact_contents))
    return msgspec.json.decode(body, type=package_type)


def write_revision(roots: DurableRoots, artifact: NewArtifact) -> ArtifactRef:
    reference = prepare_reference(artifact)
    path = roots.work_root / reference.selector
    path.parent.mkdir(parents=True, exist_ok=True)
    create_immutable(path, artifact.content)
    return reference


def read_artifact_bytes(work_root: Path, selector: str) -> bytes:
    """Read the exact accepted SQLite artifact named by a fixture selector."""
    with (
        closing(open_database(work_root / "state.sqlite3", OpenMode.READ_ONLY)) as connection,
        read_operation(connection),
    ):
        row = connection.execute(
            "SELECT artifact_ref_id FROM artifact_refs WHERE relative_path = ?", (selector,)
        ).fetchone()
        if row is None:
            raise AssertionError(f"No accepted artifact for {selector}")
        reference = read_artifact_reference_by_id(connection, ArtifactRefId(row[0]))
        assert reference is not None
        return read_blob(connection, reference)


def replace_artifact_payload(work_root: Path, selector: str, content: bytes | None) -> None:
    """Damage or restore fixture payload bytes without changing accepted reference metadata."""
    with closing(open_database(work_root / "state.sqlite3", OpenMode.READ_WRITE)) as connection, connection:
        (artifact_ref_id,) = connection.execute(
            "SELECT artifact_ref_id FROM artifact_refs WHERE relative_path = ?", (selector,)
        ).fetchone()
        if content is None:
            connection.execute("DELETE FROM artifact_blobs WHERE artifact_ref_id = ?", (artifact_ref_id,))
        else:
            connection.execute(
                """INSERT INTO artifact_blobs (artifact_ref_id, availability, content_encoding, payload) VALUES (?, 'available', 'raw', ?)
                   ON CONFLICT(artifact_ref_id) DO UPDATE SET availability = excluded.availability,
                   content_encoding = excluded.content_encoding, payload = excluded.payload""",
                (artifact_ref_id, content),
            )
