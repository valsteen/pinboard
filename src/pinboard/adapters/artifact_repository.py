"""Compose current accepted artifact access around SQLite."""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import assert_never

from pinboard.adapters.files.artifacts import prepare_reference
from pinboard.adapters.files.errors import ArtifactError, ArtifactErrorCode
from pinboard.adapters.files.file_io import DurableRoots
from pinboard.adapters.sqlite.artifact_blobs import ArtifactIdentity, read_blob, verify_bytes
from pinboard.adapters.sqlite.artifacts import read_artifact_reference_by_selector
from pinboard.adapters.sqlite.database import open_database, read_operation
from pinboard.adapters.sqlite.models import OpenMode
from pinboard.application import stored_state
from pinboard.application.artifacts import ArtifactRef, NewArtifact, PreparedArtifactIdentity
from pinboard.domain.identifiers import ArtifactRefId


def read_reference(work_root: Path, reference: ArtifactIdentity) -> bytes:
    with (
        closing(
            open_database(DurableRoots(work_root.parent, (work_root.name,)).database_path, OpenMode.READ_ONLY)
        ) as connection,
        read_operation(connection),
    ):
        return read_blob(connection, reference)


@dataclass(frozen=True, slots=True)
class AcceptedReferenceSelection:
    identity: PreparedArtifactIdentity
    artifact_ref_id: ArtifactRefId


@dataclass(frozen=True, slots=True)
class PreparedPublicationSelection:
    identity: PreparedArtifactIdentity


@dataclass(frozen=True, slots=True)
class VerifiedSelectedArtifact:
    artifact_ref_id: ArtifactRefId
    content: bytes


def read_selected_reference(
    database_path: Path, selection: AcceptedReferenceSelection | PreparedPublicationSelection
) -> VerifiedSelectedArtifact | None:
    """Verify one exact accepted identity and read its bytes from the same snapshot."""
    identity = selection.identity
    with closing(open_database(database_path, OpenMode.READ_ONLY)) as connection, read_operation(connection):
        reference = read_artifact_reference_by_selector(connection, identity.selector)
        if (
            reference is None
            or reference.content_sha256 != identity.content_sha256
            or reference.size_bytes != identity.size_bytes
        ):
            return None
        match selection:
            case AcceptedReferenceSelection(artifact_ref_id=artifact_ref_id):
                if reference.artifact_ref_id != artifact_ref_id:
                    return None
            case PreparedPublicationSelection():
                artifact_ref_id = reference.artifact_ref_id
            case _ as unreachable:
                assert_never(unreachable)
        return VerifiedSelectedArtifact(artifact_ref_id, read_blob(connection, reference))


@dataclass(frozen=True, slots=True)
class ArtifactRepository:
    roots: DurableRoots

    @property
    def work_root(self) -> Path:
        return self.roots.work_root

    def read(self, reference: ArtifactIdentity) -> bytes:
        return read_reference(self.work_root, reference)

    def prepare(self, artifact: NewArtifact) -> ArtifactRef:
        """Prepare exact bytes for acceptance without performing an independent write."""
        return prepare_reference(artifact)


@dataclass(frozen=True, slots=True)
class SnapshotArtifactReader:
    """Resolve artifact bytes already verified on the snapshot that read the references."""

    references: Mapping[str, stored_state.ArtifactReference]
    contents: Mapping[ArtifactRefId, bytes | ArtifactError]

    @classmethod
    def from_references(
        cls,
        references: tuple[stored_state.ArtifactReference, ...],
        contents: Mapping[ArtifactRefId, bytes | ArtifactError],
    ) -> SnapshotArtifactReader:
        return cls({reference.selector: reference for reference in references}, contents)

    def read(self, reference: ArtifactIdentity) -> bytes:
        selected = self.references.get(reference.selector)
        if selected is None or (data := self.contents.get(selected.artifact_ref_id)) is None:
            raise ArtifactError(
                ArtifactErrorCode.STORAGE_INVARIANT_VIOLATION,
                f"Artifact '{reference.selector}' has no verified bytes in the selected snapshot.",
            )
        if isinstance(data, ArtifactError):
            raise data
        verify_bytes(reference, data)
        return data
