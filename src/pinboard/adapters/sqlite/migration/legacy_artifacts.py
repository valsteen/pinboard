"""Read and verify released filesystem artifacts during schema migration."""

from hashlib import sha256
from pathlib import Path

from pinboard.adapters.files.artifacts import validate_reference_selector
from pinboard.adapters.files.errors import ArtifactError, ArtifactErrorCode
from pinboard.application import stored_state
from pinboard.application.artifacts import ArtifactRef, BriefArtifactRef


def read_legacy_reference(
    work_root: Path,
    reference: ArtifactRef | BriefArtifactRef | stored_state.ArtifactReference | stored_state.EvidenceArtifactReference,
) -> bytes:
    relative = validate_reference_selector(reference)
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
