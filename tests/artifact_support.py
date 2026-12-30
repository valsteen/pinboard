"""Fixture publication through the supported artifact repository."""

from contextlib import closing
from pathlib import Path

from pinboard.adapters.files.artifacts import ArtifactRepository
from pinboard.adapters.files.file_io import DurableRoots
from pinboard.adapters.sqlite.artifact_blobs import read_blob
from pinboard.adapters.sqlite.artifacts import read_artifact_reference_by_id
from pinboard.adapters.sqlite.database import open_database, read_operation
from pinboard.adapters.sqlite.models import OpenMode
from pinboard.application.artifacts import ArtifactPublication, ArtifactRef, NewArtifact
from pinboard.domain.identifiers import ArtifactRefId


def write_revision(roots: DurableRoots, artifact: NewArtifact) -> ArtifactRef:
    publication = ArtifactRepository(roots).publish(artifact)
    if not isinstance(publication, ArtifactPublication):
        raise AssertionError(f"Fixture publication failed: {publication}")
    return publication.reference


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
