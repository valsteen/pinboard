"""Exact indexed relationship reads and writes on the caller's transaction."""

import sqlite3
from collections.abc import Iterable
from dataclasses import replace

import msgspec

from pinboard.adapters.sqlite.database import decode_row, select_by_ids, stale_write
from pinboard.adapters.sqlite.errors import StorageError, StorageErrorCode
from pinboard.adapters.sqlite.models import ItemIdRow
from pinboard.application import artifact_identity, stored_state
from pinboard.application.ports import StaleWriteCode
from pinboard.domain.errors import DecisionFailure
from pinboard.domain.identifiers import ArtifactRefId, AttemptId


class OwnershipRow(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    artifact_ref_id: ArtifactRefId
    attempt_id: AttemptId
    ownership_json: bytes


def read_ownership(
    connection: sqlite3.Connection, artifact_ids: tuple[ArtifactRefId, ...]
) -> dict[ArtifactRefId, tuple[artifact_identity.Ownership, ...]]:
    selected: dict[ArtifactRefId, list[artifact_identity.Ownership]] = {}
    for row in select_by_ids(
        connection,
        "SELECT artifact_ref_id, attempt_id, ownership_json FROM artifact_ownership WHERE artifact_ref_id IN ({ids}) ORDER BY artifact_ref_id, ownership_json",
        artifact_ids,
    ):
        record = decode_row(row, OwnershipRow)
        try:
            owner = msgspec.json.decode(record.ownership_json, type=artifact_identity.Ownership)
        except msgspec.DecodeError as error:
            raise StorageError(StorageErrorCode.INVALID_STATE, f"Artifact ownership is invalid: {error}") from error
        if (
            owner.attempt_id != record.attempt_id
            or artifact_identity.canonical_ownership(owner) != record.ownership_json
        ):
            raise StorageError(StorageErrorCode.INVALID_STATE, "Artifact ownership differs from its indexed identity.")
        selected.setdefault(record.artifact_ref_id, []).append(owner)
    return {key: tuple(values) for key, values in selected.items()}


def attach_ownership(
    connection: sqlite3.Connection, references: Iterable[stored_state.ArtifactReference]
) -> tuple[stored_state.ArtifactReference, ...]:
    selected = tuple(references)
    owners = read_ownership(connection, tuple(value.artifact_ref_id for value in selected))
    return tuple(replace(value, owners=owners.get(value.artifact_ref_id, ())) for value in selected)


def has_ownership(
    connection: sqlite3.Connection, artifact_ref_id: ArtifactRefId, owner: artifact_identity.ItemArtifactOwner
) -> bool:
    return (
        connection.execute(
            """SELECT 1 FROM artifact_ownership
           WHERE artifact_ref_id = ? AND ownership_json = ? AND item_id = ?""",
            (artifact_ref_id, artifact_identity.canonical_ownership(owner.relationship), owner.item_id),
        ).fetchone()
        is not None
    )


def check_current_owner(
    connection: sqlite3.Connection, owner: artifact_identity.ItemArtifactOwner
) -> DecisionFailure[StaleWriteCode] | None:
    """Refuse a competing staged claim or a nonlive owner in the publication transaction."""

    attempt_id = owner.relationship.attempt_id
    conflicting = connection.execute(
        """SELECT item_id FROM artifact_ownership
           WHERE attempt_id = ? AND item_id != ?
           ORDER BY artifact_ref_id LIMIT 1""",
        (attempt_id, owner.item_id),
    ).fetchone()
    if conflicting is not None:
        item_id = decode_row(conflicting, ItemIdRow).item_id
        return stale_write(f"Attempt '{attempt_id}' already has artifact ownership from item '{item_id}'.")

    if (
        connection.execute(
            """SELECT 1
               FROM work_items AS item LEFT JOIN attempts AS attempt ON attempt.attempt_id = ?
               WHERE item.item_id = ?
                 AND (
                    (attempt.attempt_id IS NULL AND NOT EXISTS (
                        SELECT 1 FROM artifact_closed_items WHERE item_id = item.item_id
                    ))
                    OR (attempt.item_id = item.item_id AND NOT EXISTS (
                        SELECT 1 FROM artifact_closed_attempts WHERE attempt_id = attempt.attempt_id
                    ))
                 )""",
            (attempt_id, owner.item_id),
        ).fetchone()
        is None
    ):
        return stale_write(f"Item '{owner.item_id}' is no longer a live owner for attempt '{attempt_id}'.")
    return None


def accept_ownership(
    connection: sqlite3.Connection, artifact_ref_id: ArtifactRefId, owner: artifact_identity.ItemArtifactOwner
) -> None:
    relationship = owner.relationship
    connection.execute(
        """INSERT INTO artifact_ownership (artifact_ref_id, attempt_id, ownership_json, item_id)
           VALUES (?, ?, ?, ?)""",
        (artifact_ref_id, relationship.attempt_id, artifact_identity.canonical_ownership(relationship), owner.item_id),
    )
