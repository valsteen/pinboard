"""Verify artifact contents on the connection that owns their accepted references."""

import sqlite3
import zlib
from dataclasses import dataclass
from hashlib import sha256
from types import MappingProxyType
from typing import Literal, assert_never

import msgspec

from pinboard.adapters.files.artifacts import validate_reference_selector
from pinboard.adapters.files.errors import ArtifactError, ArtifactErrorCode
from pinboard.adapters.sqlite.artifact_reachability import closed_only_artifacts
from pinboard.adapters.sqlite.database import decode_row, select_by_ids
from pinboard.adapters.sqlite.models import AttemptIdRow, ItemIdRow
from pinboard.application import stored_state
from pinboard.application.artifacts import (
    ArtifactRef,
    BriefArtifactRef,
    EvidenceArtifactRef,
    ResultArtifactRef,
    VerifiedArtifactContents,
)
from pinboard.domain.identifiers import ArtifactRefId, AttemptId, WorkItemId

type ArtifactIdentity = (
    ArtifactRef
    | BriefArtifactRef
    | EvidenceArtifactRef
    | ResultArtifactRef
    | stored_state.ArtifactReference
    | stored_state.EvidenceArtifactReference
)

PURGE_CLOSED_PAYLOADS_SQL = """
    UPDATE artifact_blobs AS blobs INDEXED BY artifact_blobs_available
    SET availability = 'purged', content_encoding = NULL, payload = NULL
    WHERE availability = 'available'
      AND EXISTS (SELECT 1 FROM artifact_closed_only WHERE artifact_ref_id = blobs.artifact_ref_id)
    RETURNING artifact_ref_id
"""


class ArtifactPurgedError(ArtifactError):
    """The selected identity exists and its SQLite payload has an explicit purge marker."""

    def __init__(self, selector: str) -> None:
        super().__init__(ArtifactErrorCode.ARTIFACT_PURGED, f"Artifact '{selector}' was intentionally purged.")


class _BlobRow(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    artifact_ref_id: ArtifactRefId
    availability: Literal["available", "purged"] | None
    content_encoding: Literal["raw", "zlib"] | None
    payload: bytes | None


def verify_bytes(reference: ArtifactIdentity, content: bytes) -> None:
    if len(content) != reference.size_bytes or sha256(content).hexdigest() != reference.content_sha256:
        raise ArtifactError(
            ArtifactErrorCode.STORAGE_INVARIANT_VIOLATION,
            f"Artifact '{reference.selector}' does not match accepted size {reference.size_bytes} "
            f"and SHA-256 {reference.content_sha256}.",
        )


def _decompress_payload(payload: bytes, accepted_size: int) -> bytes:
    # Bound decoding to the size originally accepted plus an overflow byte.
    decoder = zlib.decompressobj()
    content = decoder.decompress(payload, accepted_size + 1)
    if not decoder.eof or decoder.unused_data or decoder.unconsumed_tail:
        raise zlib.error("expected one complete compressed payload")
    return content


def sqlite_json_payload(encoding: str | None, payload: bytes | None, size: int, digest: str) -> str | None:
    """Expose verified JSON text for a SQLite key selector; actual reads still report payload failures."""
    if payload is None or encoding not in {"zlib", "raw"}:
        return None
    try:
        content = _decompress_payload(payload, size) if encoding == "zlib" else payload
        if len(content) != size or sha256(content).hexdigest() != digest:
            return None
        msgspec.json.decode(content, type=msgspec.Raw)
        return content.decode()
    except zlib.error, OverflowError, msgspec.DecodeError, UnicodeDecodeError:
        return None


def insert_blob(
    connection: sqlite3.Connection, artifact_ref_id: ArtifactRefId, reference: ArtifactIdentity, content: bytes
) -> None:
    verify_bytes(reference, content)
    compressed = zlib.compress(content)
    encoding, payload = ("zlib", compressed) if len(compressed) < len(content) else ("raw", content)
    connection.execute(
        """INSERT INTO artifact_blobs (artifact_ref_id, availability, content_encoding, payload)
           VALUES (?, 'available', ?, ?)""",
        (artifact_ref_id, encoding, payload),
    )


class _DigestRow(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    content_sha256: str


@dataclass(frozen=True, slots=True)
class PurgedPayloads:
    item_ids: tuple[WorkItemId, ...]
    attempt_ids: tuple[AttemptId, ...]
    digests: frozenset[str]


def read_available_digests(connection: sqlite3.Connection) -> frozenset[str]:
    rows = connection.execute(
        """SELECT DISTINCT refs.content_sha256
           FROM artifact_blobs AS blobs INDEXED BY artifact_blobs_available
           JOIN artifact_refs AS refs USING (artifact_ref_id)
           WHERE blobs.availability = 'available'"""
    )
    return frozenset(decode_row(row, _DigestRow).content_sha256 for row in rows)


def read_available_sibling_digests(connection: sqlite3.Connection, digests: frozenset[str]) -> frozenset[str]:
    rows = select_by_ids(
        connection,
        """SELECT DISTINCT refs.content_sha256
           FROM artifact_refs AS refs INDEXED BY artifact_refs_by_digest
           JOIN artifact_blobs AS blobs USING (artifact_ref_id)
           WHERE refs.content_sha256 IN ({ids}) AND blobs.availability = 'available'""",
        digests,
    )
    return frozenset(decode_row(row, _DigestRow).content_sha256 for row in rows)


def purge_closed_payloads(connection: sqlite3.Connection) -> PurgedPayloads:
    """Clear closed-only bytes after the closure writes and identify the views that used them."""
    purged = tuple(ArtifactRefId(row[0]) for row in connection.execute(PURGE_CLOSED_PAYLOADS_SQL))
    item_ids = {
        decode_row(row, ItemIdRow).item_id
        for row in select_by_ids(
            connection, "SELECT item_id FROM item_design_notes WHERE artifact_ref_id IN ({ids})", purged
        )
    }
    attempt_ids = {
        decode_row(row, AttemptIdRow).attempt_id
        for row in select_by_ids(
            connection, "SELECT attempt_id FROM artifact_attempt_bindings WHERE artifact_ref_id IN ({ids})", purged
        )
    }
    digests = frozenset(
        decode_row(row, _DigestRow).content_sha256
        for row in select_by_ids(
            connection, "SELECT content_sha256 FROM artifact_refs WHERE artifact_ref_id IN ({ids})", purged
        )
    )
    return PurgedPayloads(tuple(sorted(item_ids)), tuple(sorted(attempt_ids)), digests)


def _decode_payload(blob: _BlobRow | None, reference: ArtifactIdentity) -> bytes | ArtifactError:
    if blob is None or blob.availability is None:
        return ArtifactError(
            ArtifactErrorCode.STORAGE_INVARIANT_VIOLATION,
            f"Artifact '{reference.selector}' has no stored SQLite payload.",
        )
    match blob.availability:
        case "purged":
            if blob.content_encoding is not None or blob.payload is not None:
                return ArtifactError(
                    ArtifactErrorCode.STORAGE_INVARIANT_VIOLATION,
                    f"Purged artifact '{reference.selector}' has stored content.",
                )
            return ArtifactPurgedError(reference.selector)
        case "available":
            content = _decode_available_payload(blob, reference)
        case _ as unreachable:
            assert_never(unreachable)
    if isinstance(content, ArtifactError):
        return content
    try:
        verify_bytes(reference, content)
    except ArtifactError as error:
        return error
    return content


def _decode_available_payload(blob: _BlobRow, reference: ArtifactIdentity) -> bytes | ArtifactError:
    if blob.payload is None:
        return ArtifactError(
            ArtifactErrorCode.STORAGE_INVARIANT_VIOLATION,
            f"Available artifact '{reference.selector}' has no stored SQLite payload.",
        )
    match blob.content_encoding:
        case "raw":
            return blob.payload
        case "zlib":
            try:
                content = _decompress_payload(blob.payload, reference.size_bytes)
            except (zlib.error, OverflowError) as error:
                return ArtifactError(
                    ArtifactErrorCode.STORAGE_INVARIANT_VIOLATION,
                    f"Artifact '{reference.selector}' has invalid compressed bytes: {error}",
                )
            return content
        case None:
            return ArtifactError(
                ArtifactErrorCode.STORAGE_INVARIANT_VIOLATION,
                f"Available artifact '{reference.selector}' has no content encoding.",
            )
        case _ as unreachable:
            assert_never(unreachable)


def read_blob(connection: sqlite3.Connection, reference: ArtifactIdentity) -> bytes:
    """Read an exact identity and its explicit availability without scanning ownership or history."""

    validate_reference_selector(reference)
    row = connection.execute(
        """
        SELECT refs.artifact_ref_id, blobs.availability, blobs.content_encoding, blobs.payload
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
    accepted = None if row is None else decode_row(row, _BlobRow)
    if accepted is None or (
        isinstance(reference, (stored_state.ArtifactReference, stored_state.EvidenceArtifactReference))
        and reference.artifact_ref_id != accepted.artifact_ref_id
    ):
        raise ArtifactError(
            ArtifactErrorCode.STORAGE_INVARIANT_VIOLATION,
            f"Artifact '{reference.selector}' does not match an accepted reference.",
        )
    selected = _decode_payload(accepted, reference)
    if isinstance(selected, ArtifactError):
        raise selected
    return selected


def read_selected_blob_results(
    connection: sqlite3.Connection, references: tuple[stored_state.ArtifactReference, ...]
) -> dict[ArtifactRefId, bytes | ArtifactError]:
    """Batch-verify exact references already selected on this connection, with individual read failures."""

    selected = select_by_ids(
        connection,
        """SELECT artifact_ref_id, availability, content_encoding, payload
           FROM artifact_blobs WHERE artifact_ref_id IN ({ids})""",
        (reference.artifact_ref_id for reference in references),
    )
    rows = {row.artifact_ref_id: row for row in (decode_row(stored, _BlobRow) for stored in selected)}
    results: dict[ArtifactRefId, bytes | ArtifactError] = {}
    for reference in references:
        try:
            validate_reference_selector(reference)
        except ArtifactError as error:
            results[reference.artifact_ref_id] = error
        else:
            results[reference.artifact_ref_id] = _decode_payload(rows.get(reference.artifact_ref_id), reference)
    return results


def read_selected_contents(
    connection: sqlite3.Connection, references: tuple[stored_state.ArtifactReference, ...]
) -> VerifiedArtifactContents:
    """Verify selected projection bytes, preserving explicit purge markers for historical projections."""

    available: dict[ArtifactRefId, bytes] = {}
    purged: set[ArtifactRefId] = set()
    for identity, selected in read_selected_blob_results(connection, references).items():
        if isinstance(selected, ArtifactPurgedError):
            purged.add(identity)
        elif isinstance(selected, ArtifactError):
            raise selected
        else:
            available[identity] = selected
    return VerifiedArtifactContents(MappingProxyType(available), frozenset(purged))


def read_verified_contents(
    connection: sqlite3.Connection,
    references: tuple[stored_state.ArtifactReference, ...],
) -> VerifiedArtifactContents:
    """Verify complete-state bytes and prove every purged row is closed-only."""

    selected = read_selected_contents(connection, references)
    if not selected.purged:
        return selected

    closed_only = closed_only_artifacts(connection)
    if wrongly_purged := selected.purged - closed_only:
        raise ArtifactError(
            ArtifactErrorCode.STORAGE_INVARIANT_VIOLATION,
            f"Artifacts {sorted(wrongly_purged)} are owned by live work and cannot be purged.",
        )
    return selected
