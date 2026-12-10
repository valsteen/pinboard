"""Select map facts inside the aggregate view's existing SQLite read transaction."""

import sqlite3
from datetime import datetime
from typing import Annotated

import msgspec

from pinboard.adapters.sqlite.database import decode_row
from pinboard.application import hotspot_map
from pinboard.domain.history import CanonicalLine
from pinboard.domain.identifiers import WorkItemId


class _EffortRow(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    item_id: WorkItemId
    title: CanonicalLine
    delivered: Annotated[int, msgspec.Meta(ge=0, le=1)]
    delivered_at: datetime | None
    definition_revisions: Annotated[int, msgspec.Meta(gt=0)]
    attempts: Annotated[int, msgspec.Meta(ge=0)]
    lease_generations: Annotated[int, msgspec.Meta(ge=0)]
    checkpoints: Annotated[int, msgspec.Meta(ge=0)]
    artifacts: Annotated[int, msgspec.Meta(ge=0)]
    artifact_bytes: Annotated[int, msgspec.Meta(ge=0)]


class _DependencyRow(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    item_id: WorkItemId
    dependency_id: WorkItemId


# Work-items v17 guarantees a queue position for every live item and only live items.
# Keep displayed sources outermost when reading dependency rows so SQLite searches the edge index by item.
_DISPLAYED = """
SELECT item_id, state = 'done' AS delivered
FROM work_items WHERE queue_position IS NOT NULL OR state = 'done'
"""


def read(connection: sqlite3.Connection) -> hotspot_map.Facts:
    """Read only display metadata and edges between visible items."""

    effort = tuple(
        decode_row(row, _EffortRow)
        for row in connection.execute(
            f"""
            WITH displayed AS MATERIALIZED ({_DISPLAYED}),
            selected_attempts AS MATERIALIZED (
                SELECT a.item_id, a.attempt_id, a.brief_artifact_ref_id, d.delivered FROM attempts AS a
                JOIN displayed AS d USING (item_id)
            ),
            delivery_receipts AS (
                SELECT
                    CASE WHEN h.action_kind = 'complete' THEN a.item_id ELSE h.subject_id END AS item_id,
                    h.project_revision
                FROM transition_history AS h
                LEFT JOIN attempts AS a ON h.action_kind = 'complete' AND a.attempt_id = h.subject_id
                WHERE (
                    h.action_kind = 'complete'
                    AND h.outcome_schema IN ('completion-acceptance/v2', 'transition-receipt/v1')
                    AND json_extract(h.outcome_json, '$.outcome') = 'complete'
                ) OR (
                    h.action_kind = 'close'
                    AND h.outcome_schema = 'transition-receipt/v1'
                    AND json_extract(h.outcome_json, '$.outcome') = 'done'
                ) OR (
                    h.action_kind = 'close-pr-review'
                    AND h.input_schema = 'pinboard-pr-review-close/v1'
                    AND json_extract(h.input_json, '$.outcome') = 'accepted'
                    AND json_extract(h.input_json, '$.item_id') = h.subject_id
                )
            ),
            latest_delivery AS (
                SELECT d.item_id, MAX(receipt.project_revision) AS project_revision
                FROM delivery_receipts AS receipt
                CROSS JOIN displayed AS d ON d.item_id = receipt.item_id AND d.delivered
                GROUP BY d.item_id
            ),
            attempt_counts AS (
                SELECT item_id, COUNT(*) AS count FROM selected_attempts GROUP BY item_id
            ),
            leases AS (
                SELECT a.item_id, COUNT(*) AS count FROM selected_attempts AS a
                JOIN attempt_lease_generations AS g USING (attempt_id)
                WHERE a.delivered GROUP BY a.item_id
            ),
            owned AS (
                SELECT a.item_id, o.artifact_ref_id FROM selected_attempts AS a
                JOIN artifact_ownership AS o USING (attempt_id)
                UNION
                SELECT item_id, brief_artifact_ref_id FROM selected_attempts
            ),
            documents AS (
                SELECT o.item_id, COUNT(*) AS count, SUM(r.size_bytes) AS bytes
                FROM owned AS o JOIN artifact_refs AS r USING (artifact_ref_id) GROUP BY o.item_id
            )
            SELECT d.item_id, json_extract(CAST(def.definition_json AS TEXT), '$.title') AS title,
                   d.delivered, receipt.committed_at AS delivered_at, def.definition_revision AS definition_revisions,
                   COALESCE(a.count, 0) AS attempts, COALESCE(l.count, 0) AS lease_generations,
                   (SELECT COUNT(*) FROM checkpoint_acceptances AS c WHERE c.item_id = d.item_id) AS checkpoints,
                   COALESCE(doc.count, 0) AS artifacts, COALESCE(doc.bytes, 0) AS artifact_bytes
            FROM displayed AS d
            LEFT JOIN work_item_definition_revisions AS def ON def.item_id = d.item_id AND def.definition_revision = (
                SELECT MAX(current.definition_revision) FROM work_item_definition_revisions AS current
                WHERE current.item_id = d.item_id
            )
            LEFT JOIN latest_delivery AS delivery USING (item_id)
            LEFT JOIN transition_history AS receipt ON receipt.project_revision = delivery.project_revision
            LEFT JOIN attempt_counts AS a USING (item_id)
            LEFT JOIN leases AS l USING (item_id)
            LEFT JOIN documents AS doc USING (item_id)
            ORDER BY d.item_id
            """
        )
    )
    items = tuple(
        hotspot_map.Item(
            row.item_id,
            row.title,
            hotspot_map.Delivery(row.delivered_at) if row.delivered else None,
            row.definition_revisions,
            hotspot_map.RecordedEffort(
                row.attempts,
                row.lease_generations,
                row.checkpoints,
                row.artifacts,
                row.artifact_bytes,
            ),
        )
        for row in effort
    )
    dependencies = tuple(
        (value.item_id, value.dependency_id)
        for value in (
            decode_row(row, _DependencyRow)
            for row in connection.execute(
                f"""
                WITH displayed AS MATERIALIZED ({_DISPLAYED})
                SELECT edge.item_id, edge.dependency_id FROM displayed AS source
                CROSS JOIN item_dependencies AS edge ON edge.item_id = source.item_id
                JOIN displayed AS target ON target.item_id = edge.dependency_id
                ORDER BY edge.item_id, edge.dependency_id
                """
            )
        )
    )
    return hotspot_map.Facts(items, dependencies)
