import os
from collections.abc import Mapping
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path, PurePosixPath
from types import MappingProxyType

from pinboard.adapters.files.errors import (
    ArtifactError,
    ArtifactErrorCode,
    FileIOError,
    FileIOErrorCode,
    ImmutableFilePublishedError,
)
from pinboard.adapters.files.file_io import (
    DurableRoots,
    create_immutable,
    ensure_child_directory,
    ensure_directory_chain,
)
from pinboard.application import stored_state
from pinboard.application.artifact_publication import ArtifactWriteCause, ArtifactWriteFailure, PublishedFailureDetails
from pinboard.application.artifacts import (
    ArtifactPublication,
    ArtifactRef,
    BriefArtifactRef,
    EvidenceArtifactRef,
    NewArtifact,
    ResultArtifactRef,
)
from pinboard.application.hotspot_map import AggregateViewScope
from pinboard.domain import work_models
from pinboard.domain.errors import ChangedSurface, FailureFact, RetryDisposition

_DIRECTORIES: Mapping[work_models.ArtifactKind, str] = MappingProxyType(
    {
        work_models.ArtifactKind.REQUIREMENTS: "requirements",
        work_models.ArtifactKind.BRIEF: "briefs",
        work_models.ArtifactKind.RESULT: "results",
        work_models.ArtifactKind.EVIDENCE: "evidence",
        work_models.ArtifactKind.DESIGN: "designs",
    }
)


class OccupiedArtifactRevision(ArtifactError):
    """The immutable revision already has different bytes. Publication changed nothing."""

    def __init__(self, path: Path) -> None:
        super().__init__(
            ArtifactErrorCode.STORAGE_INVARIANT_VIOLATION,
            f"Artifact revision at '{path}' already contains different bytes.",
        )


def _validate_identity_component(value: str, *, label: str) -> str:
    if not value or value in {".", ".."} or "/" in value or os.sep in value or "\x00" in value:
        raise ArtifactError(
            ArtifactErrorCode.STORAGE_INVARIANT_VIOLATION,
            f"Artifact {label} is not a stable path component.",
        )
    return value


def _validate_suffix(value: str) -> str:
    if not value.startswith(".") or value in {".", ".."} or "/" in value or os.sep in value or "\x00" in value:
        raise ArtifactError(ArtifactErrorCode.STORAGE_INVARIANT_VIOLATION, "Artifact suffix is not canonical.")
    return value


def _build_selector(kind: work_models.ArtifactKind, key: str, revision: int, suffix: str) -> str:
    if revision < 1:
        raise ArtifactError(ArtifactErrorCode.STORAGE_INVARIANT_VIOLATION, "Artifact revision must be positive.")
    return PurePosixPath(
        "artifacts",
        _DIRECTORIES[kind],
        _validate_identity_component(key, label="key"),
        f"{revision}{_validate_suffix(suffix)}",
    ).as_posix()


def _validate_and_resolve_reference_path(
    reference: (
        ArtifactRef
        | BriefArtifactRef
        | EvidenceArtifactRef
        | ResultArtifactRef
        | stored_state.ArtifactReference
        | stored_state.EvidenceArtifactReference
    ),
) -> Path:
    pure = PurePosixPath(reference.selector)
    parts = pure.parts
    if pure.is_absolute() or not parts or any(part in {"", ".", ".."} for part in parts):
        raise ArtifactError(ArtifactErrorCode.STORAGE_INVARIANT_VIOLATION, "Artifact selector is not canonical.")
    if len(parts) != 4 or parts[:3] != (
        "artifacts",
        _DIRECTORIES[reference.kind],
        _validate_identity_component(reference.key, label="key"),
    ):
        raise ArtifactError(
            ArtifactErrorCode.STORAGE_INVARIANT_VIOLATION,
            "Artifact selector does not match its identity.",
        )
    filename = parts[3]
    prefix, separator, suffix = filename.partition(".")
    if not separator or prefix != str(reference.revision) or not suffix:
        raise ArtifactError(
            ArtifactErrorCode.STORAGE_INVARIANT_VIOLATION,
            "Artifact selector does not match its revision.",
        )
    return Path(*parts)


def read_reference(
    work_root: Path,
    reference: ArtifactRef | BriefArtifactRef | stored_state.ArtifactReference | stored_state.EvidenceArtifactReference,
) -> bytes:
    relative = _validate_and_resolve_reference_path(reference)
    try:
        data = (work_root / relative).read_bytes()
    except OSError as error:
        raise ArtifactError(
            ArtifactErrorCode.STORAGE_INVARIANT_VIOLATION,
            f"Artifact bytes at '{work_root / relative}' could not be read: {error}. Report this exact resource to the human for diagnosis; preserve its accepted reference and do not reconstruct or overwrite accepted bytes.",
        ) from error
    if len(data) != reference.size_bytes or sha256(data).hexdigest() != reference.content_sha256:
        raise ArtifactError(
            ArtifactErrorCode.STORAGE_INVARIANT_VIOLATION,
            f"Artifact '{work_root / relative}' does not match accepted size {reference.size_bytes} and SHA-256 {reference.content_sha256}. Report this exact reference and byte mismatch to the human; do not reconstruct or overwrite accepted bytes.",
        )
    return data


def verify_reference(
    work_root: Path,
    reference: ArtifactRef | BriefArtifactRef | stored_state.ArtifactReference | stored_state.EvidenceArtifactReference,
) -> None:
    read_reference(work_root, reference)


def prepare_reference(artifact: NewArtifact) -> ArtifactRef:
    """Derive the logical identity and its exact bytes before a SQLite acceptance."""
    selector = _build_selector(artifact.kind, artifact.key, artifact.revision, artifact.suffix)
    return ArtifactRef(
        artifact.kind,
        artifact.key,
        artifact.revision,
        selector,
        sha256(artifact.content).hexdigest(),
        len(artifact.content),
        artifact.content,
    )


def _publish_revision(roots: DurableRoots, artifact: NewArtifact) -> ArtifactPublication | ArtifactWriteFailure:
    """Publish immutable bytes; raise OccupiedArtifactRevision on a different immutable preimage."""
    reference = prepare_reference(artifact)
    selector = reference.selector
    try:
        ensure_directory_chain(roots)
        kind_root = ensure_child_directory(roots.artifacts_root, _DIRECTORIES[artifact.kind])
        ensure_child_directory(kind_root, artifact.key)
        path = roots.work_root / selector
        try:
            created = create_immutable(path, artifact.content)
        except ImmutableFilePublishedError as error:
            return ArtifactWriteFailure(
                reference.selector,
                ArtifactWriteCause(error.code, str(error)),
                PublishedFailureDetails(
                    (FailureFact("published_artifact_selector", reference.selector),),
                    (),
                    (ChangedSurface.IMMUTABLE_ARTIFACT,),
                    (),
                    AggregateViewScope.BOARD_ONLY,
                    RetryDisposition.DO_NOT_RETRY,
                ),
            )
        except FileIOError as error:
            if error.code == FileIOErrorCode.FILE_ALREADY_EXISTS:
                raise OccupiedArtifactRevision(path) from error
            raise
        return ArtifactPublication(reference, created)
    except FileIOError as error:
        raise ArtifactError(ArtifactErrorCode.STORAGE_IO_ERROR, str(error)) from error


@dataclass(frozen=True, slots=True)
class ArtifactRepository:
    """Concrete durable artifact access used by outer composition."""

    roots: DurableRoots

    @property
    def work_root(self) -> Path:
        return self.roots.work_root

    def read(
        self, reference: stored_state.ArtifactReference | stored_state.EvidenceArtifactReference | BriefArtifactRef
    ) -> bytes:
        return read_reference(self.work_root, reference)

    def publish(self, artifact: NewArtifact) -> ArtifactPublication | ArtifactWriteFailure:
        return _publish_revision(self.roots, artifact)
