"""Compose current accepted artifact access around SQLite."""

from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from pinboard.adapters.files.artifacts import prepare_reference
from pinboard.adapters.files.errors import ArtifactError, ArtifactErrorCode
from pinboard.adapters.files.file_io import DurableRoots
from pinboard.adapters.sqlite.artifact_blobs import ArtifactIdentity, read_blob, verify_bytes
from pinboard.adapters.sqlite.artifacts import read_artifact_reference_by_id
from pinboard.adapters.sqlite.database import open_database, read_operation
from pinboard.adapters.sqlite.models import OpenMode
from pinboard.application import stored_state
from pinboard.application.artifacts import ArtifactPublication, NewArtifact
from pinboard.domain.identifiers import ArtifactRefId


def read_reference(work_root: Path, reference: ArtifactIdentity) -> bytes:
    with (
        closing(
            open_database(DurableRoots(work_root.parent, (work_root.name,)).database_path, OpenMode.READ_ONLY)
        ) as connection,
        read_operation(connection),
    ):
        return read_blob(connection, reference)


def read_selected_reference(
    database_path: Path, artifact_ref_id: ArtifactRefId, selector: str, digest: str, size: int
) -> bytes | None:
    """Verify one exact accepted identity and read its bytes from the same snapshot."""
    with closing(open_database(database_path, OpenMode.READ_ONLY)) as connection, read_operation(connection):
        reference = read_artifact_reference_by_id(connection, artifact_ref_id)
        if reference is None or (reference.selector, reference.content_sha256, reference.size_bytes) != (
            selector,
            digest,
            size,
        ):
            return None
        return read_blob(connection, reference)


@dataclass(frozen=True, slots=True)
class ArtifactRepository:
    roots: DurableRoots

    @property
    def work_root(self) -> Path:
        return self.roots.work_root

    def read(self, reference: ArtifactIdentity) -> bytes:
        return read_reference(self.work_root, reference)

    def publish(self, artifact: NewArtifact) -> ArtifactPublication:
        """Prepare exact bytes for acceptance without performing an independent write."""
        return ArtifactPublication(prepare_reference(artifact), False)


@dataclass(frozen=True, slots=True)
class SnapshotArtifactReader:
    """Resolve artifact bytes already verified on the snapshot that read the references."""

    references: tuple[stored_state.ArtifactReference, ...]
    contents: Mapping[ArtifactRefId, bytes]

    def read(self, reference: ArtifactIdentity) -> bytes:
        selected = next((value for value in self.references if value.selector == reference.selector), None)
        if selected is None or (data := self.contents.get(selected.artifact_ref_id)) is None:
            raise ArtifactError(
                ArtifactErrorCode.STORAGE_INVARIANT_VIOLATION,
                f"Artifact '{reference.selector}' has no verified bytes in the selected snapshot.",
            )
        verify_bytes(reference, data)
        return data
