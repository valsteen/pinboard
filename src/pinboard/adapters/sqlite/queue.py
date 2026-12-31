"""Write live queue positions and apply the queue policy on an existing transaction."""

import sqlite3
from dataclasses import dataclass
from enum import Enum
from typing import assert_never

import msgspec

from pinboard.adapters.sqlite.artifact_blobs import purge_closed_payloads
from pinboard.adapters.sqlite.database import decode_row, require_one_changed_row
from pinboard.application.ports import StaleWriteCode
from pinboard.domain.errors import DecisionFailure, DecisionResult
from pinboard.domain.identifiers import AttemptId, WorkItemId
from pinboard.domain.ordering import OrderChange


@dataclass(frozen=True, slots=True)
class QueueWrite:
    """Apply the selected queue policy across the revision write and the commit tail."""

    queue_revision_increment: int
    _purge_closed_payloads: bool

    def purge_after_writes(
        self, connection: sqlite3.Connection
    ) -> tuple[tuple[WorkItemId, ...], tuple[AttemptId, ...]]:
        if self._purge_closed_payloads:
            return purge_closed_payloads(connection)
        return (), ()


class QueueEffect(Enum):
    """Queue revision and payload cleanup required by a successful lifecycle write."""

    UNCHANGED = "unchanged"
    QUEUE_ONLY = "queue-only"
    ITEMS_CLOSED = "items-closed"

    def write_plan(self) -> QueueWrite:
        match self:
            case QueueEffect.UNCHANGED:
                return QueueWrite(queue_revision_increment=0, _purge_closed_payloads=False)
            case QueueEffect.QUEUE_ONLY:
                return QueueWrite(queue_revision_increment=1, _purge_closed_payloads=False)
            case QueueEffect.ITEMS_CLOSED:
                return QueueWrite(queue_revision_increment=1, _purge_closed_payloads=True)
            case _ as unreachable:
                assert_never(unreachable)


class _QueuePositionRow(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    item_id: WorkItemId
    queue_position: int


def compact_queue(
    connection: sqlite3.Connection,
    removed_position: int,
) -> DecisionFailure[StaleWriteCode] | None:
    rows = connection.execute(
        "SELECT item_id, queue_position FROM work_items WHERE queue_position > ? ORDER BY queue_position",
        (removed_position,),
    ).fetchall()
    for row in rows:
        selected = decode_row(row, _QueuePositionRow)
        item_id = selected.item_id
        position = selected.queue_position
        if (
            failure := require_one_changed_row(
                connection.execute(
                    "UPDATE work_items SET queue_position = ? WHERE item_id = ? AND queue_position = ?",
                    (position - 1, item_id, position),
                ),
                "The live queue changed before terminal persistence.",
            )
        ) is not None:
            return failure
    return None


def persist_order(connection: sqlite3.Connection, change: OrderChange) -> DecisionResult[QueueEffect, StaleWriteCode]:
    moved = change.changed_positions
    # Move changed entries above the live range before assigning unique final positions.
    for position, item in moved:
        if (
            failure := require_one_changed_row(
                connection.execute(
                    "UPDATE work_items SET queue_position = ? WHERE item_id = ? AND queue_position IS NOT NULL",
                    (len(change.before) + position, item),
                ),
                "A reordered live item disappeared.",
            )
        ) is not None:
            return failure
    for position, item in moved:
        if (
            failure := require_one_changed_row(
                connection.execute(
                    "UPDATE work_items SET queue_position = ? WHERE item_id = ? AND queue_position = ?",
                    (position, item, len(change.before) + position),
                ),
                "A reordered live item changed before final positioning.",
            )
        ) is not None:
            return failure
    return QueueEffect.QUEUE_ONLY if moved else QueueEffect.UNCHANGED


def make_queue_space(
    connection: sqlite3.Connection,
    position: int,
) -> DecisionFailure[StaleWriteCode] | None:
    rows = connection.execute(
        "SELECT item_id, queue_position FROM work_items WHERE queue_position >= ? ORDER BY queue_position DESC",
        (position,),
    ).fetchall()
    for row in rows:
        selected = decode_row(row, _QueuePositionRow)
        item_id = selected.item_id
        current = selected.queue_position
        if (
            failure := require_one_changed_row(
                connection.execute(
                    "UPDATE work_items SET queue_position = ? WHERE item_id = ? AND queue_position = ?",
                    (current + 1, item_id, current),
                ),
                "The live queue changed before proposal persistence.",
            )
        ) is not None:
            return failure
    return None
