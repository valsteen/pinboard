"""Accepted SQLite evidence and legacy artifact fixture helpers."""

from collections.abc import Generator
from contextlib import closing, contextmanager
from pathlib import Path
from unittest.mock import patch

from pinboard.adapters.files.artifacts import prepare_reference
from pinboard.adapters.files.file_io import DurableRoots, create_immutable
from pinboard.adapters.sqlite import persistence
from pinboard.adapters.sqlite.artifact_blobs import read_blob
from pinboard.adapters.sqlite.artifacts import read_artifact_reference_by_id
from pinboard.adapters.sqlite.database import open_database, read_operation
from pinboard.adapters.sqlite.models import OpenMode
from pinboard.application.artifacts import ArtifactRef, NewArtifact
from pinboard.domain.identifiers import ArtifactRefId


@contextmanager
def terminal_payloads_as_in_v22() -> Generator[None]:
    """Create historical fixtures whose closing writes left the original payloads available."""
    with patch.object(persistence, "purge_closed_payloads", return_value=((), ())):
        yield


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
