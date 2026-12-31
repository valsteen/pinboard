"""Exercise both sides of the v23 availability invariant through SQLite itself."""

import sqlite3
from collections import defaultdict
from collections.abc import Generator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

from pinboard.adapters.sqlite import database
from pinboard.adapters.sqlite.migration import schema_procedure
from tests.sqlite_support import downgrade_to_v22
from tests.test_item_status_facts import ItemLifecycleSupport

_PURGE = """
    UPDATE artifact_blobs SET availability = 'purged', content_encoding = NULL, payload = NULL
    WHERE artifact_ref_id = ?
"""
_INSERT_PURGED = "INSERT INTO artifact_blobs (artifact_ref_id, availability) VALUES (?, 'purged')"
_INSERT_ATTEMPT = """
    INSERT INTO attempts
    SELECT '{attempt}', '{item}', 'done', branch, base_revision, provenance, {brief}, 'brief',
           {result}, CASE WHEN {result} IS NOT NULL THEN 'result' END,
           NULL, NULL, accepted_scope_revision, accepted_scope_digest, subject_revision, recorded_at, updated_at
    FROM attempts WHERE attempt_id = 'work-a-1'
"""
_INSERT_NOTE = """
    INSERT INTO item_design_notes
    SELECT item_id, 1, ?, 'design', definition_revision, definition_digest, '{base}'
    FROM work_item_definition_revisions WHERE item_id = '{item}'
"""


_EXEMPT = {
    ("artifact_blobs", (("artifact_ref_id", "artifact_ref_id"),)),
    ("transition_history", (("artifact_ref_id", "artifact_ref_id"), ("artifact_kind", "kind"))),
}


@dataclass(frozen=True, slots=True)
class GuardCase:
    table: str
    columns: tuple[tuple[str, str], ...]
    kind: str
    insert: str
    where: str

    @property
    def update(self) -> str:
        return f"UPDATE {self.table} SET {self.columns[0][0]} = ? WHERE {self.where}"


def _grouped_artifact_foreign_keys(connection: sqlite3.Connection) -> set[tuple[str, tuple[tuple[str, str], ...]]]:
    tables = connection.execute("SELECT name FROM sqlite_schema WHERE type = 'table'").fetchall()
    result = set()
    for (table,) in tables:
        groups: dict[int, list[tuple[int, str, str]]] = defaultdict(list)
        for group, order, target, source_column, target_column, *_rest in connection.execute(
            "SELECT * FROM pragma_foreign_key_list(?)", (table,)
        ):
            if target == "artifact_refs":
                groups[group].append((order, source_column, target_column))
        result.update(
            (table, tuple((source_column, target_column) for _, source_column, target_column in sorted(columns)))
            for columns in groups.values()
        )
    return result


def _composite_fk(reference: str, kind: str) -> tuple[tuple[str, str], ...]:
    return (reference, "artifact_ref_id"), (kind, "kind")


def _guard_cases(brief: int, evidence: int) -> tuple[GuardCase, ...]:
    history = "(SELECT MIN(history_id) FROM transition_history)"
    attempt = "attempt_id = 'work-a-1'"
    note = GuardCase(
        "item_design_notes",
        _composite_fk("artifact_ref_id", "artifact_kind"),
        "design",
        _INSERT_NOTE.format(item="work-c", base="a" * 40),
        "item_id = 'work-c'",
    )
    ownership = GuardCase(
        "artifact_ownership",
        (("artifact_ref_id", "artifact_ref_id"),),
        "evidence",
        "INSERT INTO artifact_ownership VALUES (?, 'work-a-1', X'01', 'work-a')",
        "ownership_json = X'01'",
    )
    attempt_brief = GuardCase(
        "attempts",
        _composite_fk("brief_artifact_ref_id", "brief_artifact_kind"),
        "brief",
        _INSERT_ATTEMPT.format(attempt="guard-brief-1", item="work-c", brief="?1", result="NULL"),
        "attempt_id = 'guard-brief-1'",
    )
    attempt_result = GuardCase(
        "attempts",
        _composite_fk("result_artifact_ref_id", "result_artifact_kind"),
        "result",
        _INSERT_ATTEMPT.format(attempt="guard-result-1", item="work-c", brief=brief, result="?1"),
        "attempt_id = 'guard-result-1'",
    )
    derivation = "INSERT INTO brief_derivations VALUES ({}, 'brief', {}, 'brief', 'work-a-1', " + history + ")"
    binding = "INSERT INTO brief_review_bindings VALUES ({}, 'brief', 'work-a-1', {}, 'evidence', {}, 'brief', '{}')"
    amendment = f"""INSERT INTO attempt_amendments VALUES (
        {history}, 'work-a-1', 1, {{brief}}, 'brief', 'comment-or-name', 'change', 'reason', 'decision',
        'cleared-candidate', {{cleared}}, 'evidence', 'base-candidate', {{base}}, 'evidence', {{review}}, 'evidence'
    )"""
    return (
        note,
        ownership,
        attempt_brief,
        attempt_result,
        GuardCase(
            "brief_derivations",
            _composite_fk("brief_artifact_ref_id", "brief_artifact_kind"),
            "brief",
            derivation.format("?", brief),
            attempt,
        ),
        GuardCase(
            "brief_derivations",
            _composite_fk("parent_brief_artifact_ref_id", "parent_brief_artifact_kind"),
            "brief",
            derivation.format(brief, "?"),
            attempt,
        ),
        GuardCase(
            "brief_review_bindings",
            _composite_fk("brief_artifact_ref_id", "brief_artifact_kind"),
            "brief",
            binding.format("?", evidence, brief, "carried"),
            attempt,
        ),
        GuardCase(
            "brief_review_bindings",
            _composite_fk("review_artifact_ref_id", "review_artifact_kind"),
            "evidence",
            binding.format(brief, "?", brief, "direct"),
            attempt,
        ),
        GuardCase(
            "brief_review_bindings",
            _composite_fk("reviewed_brief_artifact_ref_id", "reviewed_brief_artifact_kind"),
            "brief",
            binding.format(brief, evidence, "?", "carried"),
            attempt,
        ),
        GuardCase(
            "attempt_amendments",
            _composite_fk("brief_artifact_ref_id", "brief_artifact_kind"),
            "brief",
            amendment.format(brief="?", cleared=evidence, base=evidence, review=evidence),
            attempt,
        ),
        GuardCase(
            "attempt_amendments",
            _composite_fk("cleared_snapshot_ref_id", "cleared_snapshot_kind"),
            "evidence",
            amendment.format(brief=brief, cleared="?", base=evidence, review=evidence),
            attempt,
        ),
        GuardCase(
            "attempt_amendments",
            _composite_fk("base_snapshot_ref_id", "base_snapshot_kind"),
            "evidence",
            amendment.format(brief=brief, cleared=evidence, base="?", review=evidence),
            attempt,
        ),
        GuardCase(
            "attempt_amendments",
            _composite_fk("base_review_ref_id", "base_review_kind"),
            "evidence",
            amendment.format(brief=brief, cleared=evidence, base=evidence, review="?"),
            attempt,
        ),
    )


@contextmanager
def _write(path: Path) -> Generator[sqlite3.Connection]:
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("PRAGMA foreign_keys = ON")
        yield connection


def _seed_artifact(connection: sqlite3.Connection, kind: str, key: str) -> int:
    result = connection.execute(
        """INSERT INTO artifact_refs
           SELECT NULL, ?, 1, ?, ?, ?, 0, revision, created_at FROM project_meta
           RETURNING artifact_ref_id""",
        (key, kind, f"guard-test/{key}", "0" * 64),
    ).fetchone()
    assert result is not None
    (identity,) = result
    connection.execute(
        "INSERT INTO artifact_blobs VALUES (?, 'available', 'raw', X'')",
        (identity,),
    )
    return int(identity)


def _image(path: Path) -> tuple[str, ...]:
    with closing(sqlite3.connect(path)) as connection:
        return tuple(connection.iterdump())


class ArtifactAvailabilityGuardsTest(ItemLifecycleSupport):
    def assert_rejected(self, path: Path, sql: str, values: tuple[int, ...], message: str, *, reinsert: bool) -> None:
        before = _image(path)
        with self.assertRaisesRegex(sqlite3.IntegrityError, message), _write(path) as connection:
            connection.execute("UPDATE project_meta SET revision = revision + 1")
            if reinsert:
                connection.execute("DELETE FROM artifact_blobs WHERE artifact_ref_id = ?", values)
            connection.execute(sql, values)
        self.assertEqual(before, _image(path))

    def test_insert_update_and_purge_guard_each_direct_owner_in_fresh_and_migrated_schema(self) -> None:
        for migrated in (False, True):
            with self.subTest(migrated=migrated):
                fixture = self.checkpoint_fixture(local=True)
                path = fixture.work / "state.sqlite3"
                if migrated:
                    downgrade_to_v22(path)
                    preview = schema_procedure.preview_schema(path)
                    assert isinstance(preview, schema_procedure.PlannedSchema), preview
                    applied = schema_procedure.apply_schema(path, preview.plan_id)
                    assert isinstance(applied, schema_procedure.AppliedSchema), applied
                with _write(path) as connection:
                    database._verify_current_schema(connection)
                    (current_brief,) = connection.execute(
                        "SELECT brief_artifact_ref_id FROM attempts WHERE attempt_id = 'work-a-1'"
                    ).fetchone()
                    evidence = _seed_artifact(connection, "evidence", "guard-companion")
                    cases = _guard_cases(current_brief, evidence)
                    self.assertEqual(len(cases), len({(case.table, case.columns) for case in cases}))
                    self.assertEqual(
                        _grouped_artifact_foreign_keys(connection),
                        {(case.table, case.columns) for case in cases} | _EXEMPT,
                    )
                for case in cases:
                    with self.subTest(table=case.table, columns=case.columns):
                        copy = path.with_name("guard-case.sqlite3")
                        with closing(sqlite3.connect(path)) as original, closing(sqlite3.connect(copy)) as snapshot:
                            original.backup(snapshot)
                        self.exercise_relation_guards(copy, case)
                        copy.unlink()

    def exercise_relation_guards(self, path: Path, case: GuardCase) -> None:
        with _write(path) as connection:
            purged = _seed_artifact(connection, case.kind, "guard-purged")
            live = _seed_artifact(connection, case.kind, "guard-available")
            # With no direct links, either identity can be purged. The test only purges one to exercise both write directions.
            connection.execute(_PURGE, (purged,))
            self.assertEqual(
                ("purged", None, None),
                connection.execute(
                    "SELECT availability, content_encoding, payload FROM artifact_blobs WHERE artifact_ref_id = ?",
                    (purged,),
                ).fetchone(),
            )
        self.assert_rejected(path, case.insert, (purged,), "Live artifact owner", reinsert=False)
        with _write(path) as connection:
            self.assertEqual(1, connection.execute(case.insert, (live,)).rowcount)
            self.assertEqual(
                [(1,)],
                connection.execute(
                    "SELECT is_live FROM artifact_owner_liveness WHERE artifact_ref_id = ?",
                    (live,),
                ).fetchall(),
            )
        self.assert_rejected(path, case.update, (purged,), "Live artifact owner", reinsert=False)
        self.assert_rejected(path, _PURGE, (live,), "cannot be purged", reinsert=False)
        self.assert_rejected(path, _INSERT_PURGED, (live,), "cannot be purged", reinsert=True)

    def test_unbound_preparation_and_liveness_changes_cannot_expose_purged_payloads(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        path = fixture.work / "state.sqlite3"
        with _write(path) as connection:
            staged_live = _seed_artifact(connection, "brief", "staged-live")
            connection.execute("INSERT INTO artifact_ownership VALUES (?, 'work-c-1', X'02', 'work-c')", (staged_live,))
            staged_closed = _seed_artifact(connection, "brief", "staged-closed")
            connection.execute(
                "INSERT INTO artifact_ownership VALUES (?, 'work-b-1', X'02', 'work-b')", (staged_closed,)
            )
            connection.execute(_PURGE, (staged_closed,))
        self.assert_rejected(path, _PURGE, (staged_live,), "cannot be purged", reinsert=False)
        self.assert_rejected(
            path,
            "UPDATE work_items SET state = 'ready', outcome_evidence = NULL, queue_position = ? WHERE item_id = 'work-b'",
            (100,),
            "Live artifact owner",
            reinsert=False,
        )
        self.assert_rejected(
            path,
            _INSERT_ATTEMPT.format(attempt="work-b-1", item="work-c", brief="?1", result="NULL"),
            (staged_live,),
            "item differs",
            reinsert=False,
        )
