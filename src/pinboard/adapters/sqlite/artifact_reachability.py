"""Select closed-only payloads using the same direct ownership as the SQLite guards."""

import sqlite3

import msgspec

from pinboard.adapters.sqlite.database import decode_row
from pinboard.domain.identifiers import ArtifactRefId


class _ArtifactId(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    artifact_ref_id: ArtifactRefId


def closed_only_artifacts(connection: sqlite3.Connection) -> frozenset[ArtifactRefId]:
    rows = connection.execute("SELECT artifact_ref_id FROM artifact_closed_only")
    return frozenset(decode_row(row, _ArtifactId).artifact_ref_id for row in rows)
