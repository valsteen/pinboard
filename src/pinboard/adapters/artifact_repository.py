"""Compose current accepted artifact access around SQLite."""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import assert_never

import msgspec

from pinboard.adapters.files.artifacts import prepare_reference
from pinboard.adapters.files.errors import ArtifactError, ArtifactErrorCode
from pinboard.adapters.files.file_io import STATE_DATABASE_FILENAME, DurableRoots
from pinboard.adapters.sqlite.artifact_blobs import ArtifactIdentity, read_blob
from pinboard.adapters.sqlite.artifacts import read_artifact_reference_by_selector
from pinboard.adapters.sqlite.database import decode_row, open_database, read_operation, select_by_ids
from pinboard.adapters.sqlite.models import OpenMode
from pinboard.application import stored_state
from pinboard.application.artifacts import ArtifactRef, NewArtifact, PreparedArtifactIdentity
from pinboard.domain.identifiers import ArtifactRefId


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


class _AvailableProjectionInput(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    selector: str
    content_sha256: str
    size_bytes: int


def available_projection_inputs(work_root: Path, selectors: tuple[str, ...]) -> frozenset[PreparedArtifactIdentity]:
    """Revalidate immutable native inputs under the board lock without rereading their payloads."""
    with (
        closing(open_database(work_root / STATE_DATABASE_FILENAME, OpenMode.READ_ONLY)) as connection,
        read_operation(connection),
    ):
        rows = select_by_ids(
            connection,
            """SELECT relative_path AS selector, content_sha256, size_bytes
               FROM artifact_refs JOIN artifact_blobs USING (artifact_ref_id)
               WHERE relative_path IN ({ids}) AND availability = 'available'""",
            selectors,
        )
        return frozenset(
            PreparedArtifactIdentity(value.selector, value.content_sha256, value.size_bytes)
            for value in (decode_row(row, _AvailableProjectionInput) for row in rows)
        )


@dataclass(frozen=True, slots=True)
class ArtifactRepository:
    roots: DurableRoots

    @property
    def work_root(self) -> Path:
        return self.roots.work_root

    def read(self, reference: ArtifactIdentity) -> bytes:
        with (
            closing(open_database(self.roots.database_path, OpenMode.READ_ONLY)) as connection,
            read_operation(connection),
        ):
            return read_blob(connection, reference)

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
        if (
            selected is None
            or (selected.kind, selected.key, selected.revision, selected.size_bytes, selected.content_sha256)
            != (reference.kind, reference.key, reference.revision, reference.size_bytes, reference.content_sha256)
            or (data := self.contents.get(selected.artifact_ref_id)) is None
        ):
            raise ArtifactError(
                ArtifactErrorCode.STORAGE_INVARIANT_VIOLATION,
                f"Artifact '{reference.selector}' has no verified bytes for its identity in the selected snapshot.",
            )
        if isinstance(data, ArtifactError):
            raise data
        return data
