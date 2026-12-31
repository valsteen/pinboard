"""Identify the quiescent current schema without changing the ledger or sidecars."""

from hashlib import file_digest, sha256
from pathlib import Path
from typing import Literal

import msgspec

from pinboard.adapters.sqlite import database
from pinboard.adapters.sqlite.errors import StorageError, StorageErrorCode


class CurrentSchemaPlan(msgspec.Struct, frozen=True, forbid_unknown_fields=True, tag="current", tag_field="kind"):
    database_path: str
    authority: Literal["sqlite-v23"]
    source_sha256: str

    def selection_id(self) -> str:
        return sha256(msgspec.json.encode(self, order="sorted")).hexdigest()


def _require_quiescent_image(path: Path) -> None:
    if (wal := database.wal_file_with_data(path)) is not None:
        raise StorageError(
            StorageErrorCode.OPERATION_FAILED,
            f"Cannot identify a standalone ledger image for {path} while {wal} contains data. "
            "Close all users of the current ledger and retry after SQLite has checkpointed it.",
            retryable=True,
        )


def preview_current_schema(path: Path) -> CurrentSchemaPlan:
    # Check schema before the image requirement so unsupported predecessors receive the same refusal
    # regardless of sidecar contents.
    database.verify_published_schema(path)
    _require_quiescent_image(path)
    with path.open("rb") as source:
        digest = file_digest(source, "sha256").hexdigest()
    _require_quiescent_image(path)
    return CurrentSchemaPlan(str(path), database.SCHEMA_ID, digest)
