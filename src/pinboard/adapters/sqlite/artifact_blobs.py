"""Verify artifact contents on the connection that owns their accepted references."""

import sqlite3
import zlib
from hashlib import sha256
from types import MappingProxyType
from typing import Literal

import msgspec

from pinboard.adapters.files.errors import ArtifactError, ArtifactErrorCode
from pinboard.adapters.sqlite.artifact_reachability import closed_only_artifacts
from pinboard.adapters.sqlite.database import decode_row
from pinboard.application import stored_state
from pinboard.application.artifacts import (
    ArtifactRef,
    BriefArtifactRef,
    EvidenceArtifactRef,
    ResultArtifactRef,
    VerifiedArtifactContents,
)
from pinboard.domain.identifiers import ArtifactRefId

type ArtifactIdentity = (
    ArtifactRef
    | BriefArtifactRef
    | EvidenceArtifactRef
    | ResultArtifactRef
    | stored_state.ArtifactReference
    | stored_state.EvidenceArtifactReference
)


class ArtifactPurgedError(ArtifactError):
    """The selected identity exists and its closed-only content was intentionally purged."""

    def __init__(self, selector: str) -> None:
        super().__init__(ArtifactErrorCode.ARTIFACT_PURGED, f"Artifact '{selector}' was intentionally purged.")


class _BlobRow(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    artifact_ref_id: ArtifactRefId
    encoding: Literal["raw", "zlib", "purged"] | None
    payload: bytes | None


def verify_bytes(reference: ArtifactIdentity, content: bytes) -> None:
    if len(content) != reference.size_bytes or sha256(content).hexdigest() != reference.content_sha256:
        raise ArtifactError(
            ArtifactErrorCode.STORAGE_INVARIANT_VIOLATION,
            f"Artifact '{reference.selector}' does not match accepted size {reference.size_bytes} "
            f"and SHA-256 {reference.content_sha256}.",
        )


def insert_blob(
    connection: sqlite3.Connection, artifact_ref_id: ArtifactRefId, reference: ArtifactIdentity, content: bytes
) -> None:
    verify_bytes(reference, content)
    compressed = zlib.compress(content)
    encoding, payload = ("zlib", compressed) if len(compressed) < len(content) else ("raw", content)
    connection.execute(
        "INSERT INTO artifact_blobs (artifact_ref_id, encoding, payload) VALUES (?, ?, ?)",
        (artifact_ref_id, encoding, payload),
    )


def _read_payload(connection: sqlite3.Connection, reference: ArtifactIdentity) -> bytes | ArtifactRefId:
    row = connection.execute(
        """
        SELECT refs.artifact_ref_id, blobs.encoding, blobs.payload
        FROM artifact_refs AS refs LEFT JOIN artifact_blobs AS blobs USING (artifact_ref_id)
        WHERE refs.kind = ? AND refs.artifact_key = ? AND refs.artifact_revision = ?
          AND refs.relative_path = ? AND refs.content_sha256 = ? AND refs.size_bytes = ?
        """,
        (
            reference.kind.value,
            reference.key,
            reference.revision,
            reference.selector,
            reference.content_sha256,
            reference.size_bytes,
        ),
    ).fetchone()
    if row is None:
        raise ArtifactError(
            ArtifactErrorCode.STORAGE_INVARIANT_VIOLATION,
            f"Artifact '{reference.selector}' does not match an accepted reference.",
        )
    blob = decode_row(row, _BlobRow)
    if blob.encoding == "purged":
        return blob.artifact_ref_id
    if blob.payload is None:
        raise ArtifactError(
            ArtifactErrorCode.STORAGE_INVARIANT_VIOLATION,
            f"Artifact '{reference.selector}' has no stored SQLite payload.",
        )
    try:
        # max_length bounds decoding to the size originally accepted plus an overflow byte.
        if blob.encoding == "zlib":
            decoder = zlib.decompressobj()
            content = decoder.decompress(blob.payload, reference.size_bytes + 1)
            if not decoder.eof or decoder.unused_data or decoder.unconsumed_tail:
                raise zlib.error("expected one complete compressed payload")
        else:
            content = blob.payload
    except (zlib.error, OverflowError) as error:
        raise ArtifactError(
            ArtifactErrorCode.STORAGE_INVARIANT_VIOLATION,
            f"Artifact '{reference.selector}' has invalid compressed bytes: {error}",
        ) from error
    verify_bytes(reference, content)
    return content


def _require_closed_only(connection: sqlite3.Connection, purged: set[ArtifactRefId]) -> None:
    wrongly_purged = purged - closed_only_artifacts(connection)
    if wrongly_purged:
        raise ArtifactError(
            ArtifactErrorCode.STORAGE_INVARIANT_VIOLATION,
            f"Artifacts {sorted(wrongly_purged)} are reachable from live or unbound evidence and cannot be purged.",
        )


def read_blob(connection: sqlite3.Connection, reference: ArtifactIdentity) -> bytes:
    selected = _read_payload(connection, reference)
    if isinstance(selected, bytes):
        return selected
    _require_closed_only(connection, {selected})
    raise ArtifactPurgedError(reference.selector)


def read_verified_contents(
    connection: sqlite3.Connection, references: tuple[stored_state.ArtifactReference, ...]
) -> VerifiedArtifactContents:
    """Validate all available blobs and prove every purged row is closed-only."""
    available: dict[ArtifactRefId, bytes] = {}
    purged: set[ArtifactRefId] = set()
    for reference in references:
        selected = _read_payload(connection, reference)
        if isinstance(selected, bytes):
            available[reference.artifact_ref_id] = selected
        else:
            purged.add(selected)
    if purged:
        _require_closed_only(connection, purged)
    return VerifiedArtifactContents(MappingProxyType(available), frozenset(purged))
