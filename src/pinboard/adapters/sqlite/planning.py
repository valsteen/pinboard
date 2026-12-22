"""Keyset planning reads on the selected SQLite snapshot."""

import sqlite3
from typing import assert_never

import msgspec

from pinboard.adapters.sqlite import overview
from pinboard.adapters.sqlite.database import decode_row, read_project_revisions, select_by_ids
from pinboard.adapters.sqlite.dependencies import DependencyRow
from pinboard.application import planning
from pinboard.domain import history, work_models
from pinboard.domain.identifiers import AttemptId, WorkItemId


class _ItemRow(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    item_id: WorkItemId
    sort_key: planning.Key
    state: planning.State
    position: int | None
    title: str
    objective: str
    effect: str
    unlock: str
    timing: work_models.Timing | None
    attempt_id: AttemptId | None
    off_roadmap: int


_HAS_MEMBERSHIP = """EXISTS (SELECT 1 FROM initiative_memberships AS member
    WHERE member.item_id = item.item_id AND member.removed_json IS NULL)"""
_HAS_DISPOSITION = """EXISTS (SELECT 1 FROM item_off_roadmap_episodes AS episode
    WHERE episode.item_id = item.item_id AND episode.closed_json IS NULL)"""
_STATE = "CASE item.state WHEN 'intake' THEN 'ready' ELSE item.state END"
_CURRENT_DEFINITION = """JOIN work_item_definition_revisions AS definition
    ON definition.item_id = item.item_id AND definition.definition_revision = (
        SELECT max(current.definition_revision) FROM work_item_definition_revisions AS current
        WHERE current.item_id = item.item_id
    )"""


def _placement_predicates(placement: planning.Placement | None) -> tuple[str, ...]:
    match placement:
        case planning.Placement.INITIATIVE:
            return (_HAS_MEMBERSHIP,)
        case planning.Placement.OFF_ROADMAP:
            return (_HAS_DISPOSITION,)
        case planning.Placement.UNASSIGNED:
            return f"NOT {_HAS_MEMBERSHIP}", f"NOT {_HAS_DISPOSITION}"
        case None:
            return ()
        case _ as unreachable:
            assert_never(unreachable)


def item_selection(
    filters: planning.Filters, after: planning.Key | None, limit: int
) -> tuple[str, tuple[str | int, ...]]:
    """Build the indexed selection with only predicates the caller supplied."""
    where: list[str] = []
    values: list[str | int] = []
    match filters.scope:
        case planning.Scope.LIVE:
            where.append("item.queue_position > ?")
            values.append(after if isinstance(after, int) else 0)
            order_by = "item.queue_position"
        case planning.Scope.TERMINAL | planning.Scope.ALL:
            if filters.scope == planning.Scope.TERMINAL:
                where.append("item.queue_position IS NULL")
            where.append("item.item_id > ?")
            values.append(after if isinstance(after, str) else "")
            order_by = "item.item_id"
        case _ as unreachable:
            assert_never(unreachable)

    if filters.states:
        where.append(f"{_STATE} IN ({','.join('?' for _ in filters.states)})")
        values.extend(filters.states)
    where.extend(_placement_predicates(filters.placement))
    if filters.depends_on is not None:
        where.append("item.item_id IN (SELECT item_id FROM item_dependencies WHERE dependency_id = ?)")
        values.append(filters.depends_on)
    if filters.dependency_of is not None:
        where.append("item.item_id IN (SELECT dependency_id FROM item_dependencies WHERE item_id = ?)")
        values.append(filters.dependency_of)
    definition_join = ""
    if filters.text is not None:
        definition_join = _CURRENT_DEFINITION
        where.append(
            """(instr(pinboard_casefold(item.item_id), ?1) > 0
            OR instr(pinboard_casefold(item.notes), ?1) > 0
            OR instr(pinboard_casefold(json_extract(definition.definition_json, '$.title')), ?1) > 0
            OR instr(pinboard_casefold(json_extract(definition.definition_json, '$.objective')), ?1) > 0
            OR instr(pinboard_casefold(json_extract(definition.definition_json, '$.effect')), ?1) > 0
            OR instr(pinboard_casefold(json_extract(definition.definition_json, '$.unlock')), ?1) > 0
            OR EXISTS (SELECT 1 FROM json_each(definition.definition_json, '$.scope') AS entry
                       WHERE instr(pinboard_casefold(entry.value), ?1) > 0))"""
        )
        # The first parameter is named so each text field receives exactly the same literal.
        where.insert(0, where.pop())
        values.insert(0, filters.text.casefold())
    values.append(limit)
    sql = f"""
        WITH selected AS MATERIALIZED (
            SELECT item.item_id FROM work_items AS item
            {definition_join}
            WHERE {" AND ".join(where)}
            ORDER BY {order_by} LIMIT ?
        )
        SELECT item.item_id, {order_by} AS sort_key, {_STATE} AS state, item.queue_position AS position, item.timing,
               substr(json_extract(definition.definition_json, '$.title'), 1, 160) AS title,
               substr(json_extract(definition.definition_json, '$.objective'), 1, 180) AS objective,
               substr(json_extract(definition.definition_json, '$.effect'), 1, 180) AS effect,
               substr(json_extract(definition.definition_json, '$.unlock'), 1, 180) AS unlock,
               attempt.attempt_id, {_HAS_DISPOSITION} AS off_roadmap
        FROM selected JOIN work_items AS item USING (item_id)
        {_CURRENT_DEFINITION}
        LEFT JOIN attempts AS attempt ON attempt.item_id = item.item_id AND attempt.state != 'done'
        ORDER BY {order_by}
    """
    return sql, tuple(values)


def _casefold(value: str | None) -> str | None:
    return None if value is None else value.casefold()


def _dependencies(
    connection: sqlite3.Connection, item_ids: tuple[WorkItemId, ...]
) -> dict[WorkItemId, list[history.DependencyPayload]]:
    rows = select_by_ids(
        connection,
        """SELECT item_id, dependency_id, checkpoint_id FROM item_dependencies
           WHERE item_id IN ({ids}) ORDER BY item_id, position""",
        item_ids,
    )
    by_item: dict[WorkItemId, list[history.DependencyPayload]] = {}
    for raw in rows:
        edge = decode_row(raw, DependencyRow)
        by_item.setdefault(edge.item_id, []).append(history.dependency_payload(edge.target))
    return by_item


def _live_dependents(
    connection: sqlite3.Connection, item_ids: tuple[WorkItemId, ...]
) -> dict[WorkItemId, list[planning.LiveDependent]]:
    rows = select_by_ids(
        connection,
        """SELECT edge.item_id, edge.dependency_id, edge.checkpoint_id FROM item_dependencies AS edge
           JOIN work_items AS dependent ON dependent.item_id = edge.item_id
           WHERE edge.dependency_id IN ({ids}) AND dependent.queue_position IS NOT NULL
           ORDER BY edge.dependency_id, edge.item_id""",
        item_ids,
    )
    by_item: dict[WorkItemId, list[planning.LiveDependent]] = {}
    for raw in rows:
        edge = decode_row(raw, DependencyRow)
        by_item.setdefault(edge.dependency_id, []).append(planning.LiveDependent(edge.item_id, edge.checkpoint_id))
    return by_item


def read_page(
    connection: sqlite3.Connection,
    filters: planning.Filters,
    after: planning.Key | None,
    expected_revision: int | None,
    max_items: int,
) -> planning.Page | planning.StaleRevision:
    revision = read_project_revisions(connection).revision
    if expected_revision is not None and revision != expected_revision:
        return planning.StaleRevision(revision)
    if filters.text is not None:
        connection.create_function("pinboard_casefold", 1, _casefold, deterministic=True)
    sql, parameters = item_selection(filters, after, max_items + 1)
    records = connection.execute(sql, parameters).fetchall()
    rows = tuple(decode_row(row, _ItemRow) for row in records[:max_items])
    item_ids = tuple(row.item_id for row in rows)
    memberships = overview.read_active_membership_ids(connection, item_ids)
    dependencies = _dependencies(connection, item_ids)
    dependents = _live_dependents(connection, item_ids)
    return planning.Page(
        revision,
        tuple(
            planning.Row(
                row.sort_key,
                planning.Item(
                    row.item_id,
                    row.state,
                    row.position,
                    row.title,
                    overview.current_placement(bool(row.off_roadmap), memberships.get(row.item_id)),
                    row.timing,
                    tuple(dependencies.get(row.item_id, ())),
                    tuple(dependents.get(row.item_id, ())),
                    row.attempt_id,
                    planning.Summary(row.objective, row.effect, row.unlock),
                ),
            )
            for row in rows
        ),
        len(records) > max_items,
    )
