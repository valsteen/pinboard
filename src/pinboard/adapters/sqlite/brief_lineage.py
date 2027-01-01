"""Write and read explicit brief-derivation and brief-review-binding rows in SQLite."""

import sqlite3
from collections.abc import Iterable

import msgspec

from pinboard.adapters.sqlite.database import decode_row, select_by_ids
from pinboard.domain import work_models
from pinboard.domain.identifiers import ArtifactRefId, AttemptId, HistoryId


class _BriefDerivationRow(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    brief_artifact_ref_id: ArtifactRefId
    parent_brief_artifact_ref_id: ArtifactRefId
    attempt_id: AttemptId
    history_id: HistoryId


class _BriefReviewBindingRow(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    brief_artifact_ref_id: ArtifactRefId
    attempt_id: AttemptId
    review_artifact_ref_id: ArtifactRefId
    reviewed_brief_artifact_ref_id: ArtifactRefId
    binding_kind: work_models.BriefReviewBindingKind


def _derivation(row: sqlite3.Row) -> work_models.BriefDerivation:
    value = decode_row(row, _BriefDerivationRow)
    return work_models.BriefDerivation(
        value.brief_artifact_ref_id,
        value.parent_brief_artifact_ref_id,
        value.attempt_id,
        value.history_id,
    )


def _binding(row: sqlite3.Row) -> work_models.BriefReviewBinding:
    value = decode_row(row, _BriefReviewBindingRow)
    return work_models.BriefReviewBinding(
        value.brief_artifact_ref_id,
        value.attempt_id,
        value.review_artifact_ref_id,
        value.reviewed_brief_artifact_ref_id,
        value.binding_kind,
    )


def insert_brief_derivation(
    connection: sqlite3.Connection,
    derivation: work_models.BriefDerivation,
) -> None:
    connection.execute(
        """
        INSERT INTO brief_derivations (
            brief_artifact_ref_id, brief_artifact_kind,
            parent_brief_artifact_ref_id, parent_brief_artifact_kind,
            attempt_id, history_id
        ) VALUES (?, 'brief', ?, 'brief', ?, ?)
        """,
        (
            derivation.brief_artifact_ref_id,
            derivation.parent_brief_artifact_ref_id,
            derivation.attempt_id,
            derivation.history_id,
        ),
    )


def upsert_brief_review_binding(
    connection: sqlite3.Connection,
    binding: work_models.BriefReviewBinding,
) -> None:
    connection.execute(
        """
        INSERT INTO brief_review_bindings (
            brief_artifact_ref_id, brief_artifact_kind,
            attempt_id,
            review_artifact_ref_id, review_artifact_kind,
            reviewed_brief_artifact_ref_id, reviewed_brief_artifact_kind,
            binding_kind
        ) VALUES (?, 'brief', ?, ?, 'evidence', ?, 'brief', ?)
        ON CONFLICT (brief_artifact_ref_id) DO UPDATE SET
            attempt_id = excluded.attempt_id,
            review_artifact_ref_id = excluded.review_artifact_ref_id,
            reviewed_brief_artifact_ref_id = excluded.reviewed_brief_artifact_ref_id,
            binding_kind = excluded.binding_kind
        """,
        (
            binding.brief_artifact_ref_id,
            binding.attempt_id,
            binding.review_artifact_ref_id,
            binding.reviewed_brief_artifact_ref_id,
            binding.binding_kind.value,
        ),
    )


def read_brief_derivations_for_attempts(
    connection: sqlite3.Connection, attempt_ids: Iterable[AttemptId]
) -> tuple[work_models.BriefDerivation, ...]:
    return tuple(
        _derivation(row)
        for row in select_by_ids(
            connection,
            """SELECT brief_artifact_ref_id, parent_brief_artifact_ref_id, attempt_id, history_id
               FROM brief_derivations
               WHERE attempt_id IN ({ids})
               ORDER BY attempt_id, brief_artifact_ref_id""",
            attempt_ids,
        )
    )


def read_brief_review_bindings_for_attempts(
    connection: sqlite3.Connection, attempt_ids: Iterable[AttemptId]
) -> tuple[work_models.BriefReviewBinding, ...]:
    return tuple(
        _binding(row)
        for row in select_by_ids(
            connection,
            """SELECT brief_artifact_ref_id, attempt_id, review_artifact_ref_id,
                      reviewed_brief_artifact_ref_id, binding_kind
               FROM brief_review_bindings
               WHERE attempt_id IN ({ids})
               ORDER BY attempt_id, brief_artifact_ref_id""",
            attempt_ids,
        )
    )


def read_brief_review_binding(
    connection: sqlite3.Connection, brief_artifact_ref_id: ArtifactRefId
) -> work_models.BriefReviewBinding | None:
    row = connection.execute(
        """SELECT brief_artifact_ref_id, attempt_id, review_artifact_ref_id,
                  reviewed_brief_artifact_ref_id, binding_kind
           FROM brief_review_bindings
           WHERE brief_artifact_ref_id = ?""",
        (brief_artifact_ref_id,),
    ).fetchone()
    return None if row is None else _binding(row)


def read_brief_derivation_chain(
    connection: sqlite3.Connection, brief_artifact_ref_id: ArtifactRefId
) -> tuple[ArtifactRefId, ...]:
    """Return brief_artifact_ref_id followed by its refresh-base ancestors, newest first."""
    rows = connection.execute(
        """
        WITH RECURSIVE chain(ref_id, depth) AS (
            SELECT ?, 0
            UNION ALL
            SELECT d.parent_brief_artifact_ref_id, chain.depth + 1
            FROM brief_derivations AS d
            JOIN chain ON chain.ref_id = d.brief_artifact_ref_id
            WHERE chain.depth < 128
        )
        SELECT ref_id FROM chain ORDER BY depth ASC
        """,
        (brief_artifact_ref_id,),
    ).fetchall()
    seen: set[ArtifactRefId] = set()
    ordered: list[ArtifactRefId] = []
    for row in rows:
        ref_id = ArtifactRefId(int(row["ref_id"]))
        if ref_id not in seen:
            seen.add(ref_id)
            ordered.append(ref_id)
    return tuple(ordered)


def has_review_ancestor(
    connection: sqlite3.Connection, brief_ref_id: ArtifactRefId, ancestor_ref_id: ArtifactRefId
) -> bool:
    """Follow refresh parents by key until the exact reviewed brief is found."""
    row = connection.execute(
        """
        WITH RECURSIVE chain(ref_id) AS (
            SELECT ?
            UNION
            SELECT d.parent_brief_artifact_ref_id
            FROM brief_derivations AS d
            JOIN chain ON chain.ref_id = d.brief_artifact_ref_id
            JOIN artifact_refs AS newer ON newer.artifact_ref_id = d.brief_artifact_ref_id
            JOIN artifact_refs AS earlier ON earlier.artifact_ref_id = d.parent_brief_artifact_ref_id
            WHERE earlier.accepted_revision < newer.accepted_revision AND earlier.artifact_key = newer.artifact_key
        )
        SELECT 1 FROM chain WHERE ref_id = ? LIMIT 1
        """,
        (brief_ref_id, ancestor_ref_id),
    ).fetchone()
    return row is not None


def read_all_brief_derivations(connection: sqlite3.Connection) -> tuple[work_models.BriefDerivation, ...]:
    return tuple(
        _derivation(row)
        for row in connection.execute(
            """SELECT brief_artifact_ref_id, parent_brief_artifact_ref_id, attempt_id, history_id
               FROM brief_derivations
               ORDER BY brief_artifact_ref_id"""
        ).fetchall()
    )


def read_all_brief_review_bindings(connection: sqlite3.Connection) -> tuple[work_models.BriefReviewBinding, ...]:
    return tuple(
        _binding(row)
        for row in connection.execute(
            """SELECT brief_artifact_ref_id, attempt_id, review_artifact_ref_id,
                      reviewed_brief_artifact_ref_id, binding_kind
               FROM brief_review_bindings
               ORDER BY brief_artifact_ref_id"""
        ).fetchall()
    )
