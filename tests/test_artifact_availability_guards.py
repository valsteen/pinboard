"""Exercise both sides of the v23 availability invariant through SQLite itself."""

import sqlite3
from collections.abc import Generator
from contextlib import closing, contextmanager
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
    SELECT ?, ?, 'done', branch, base_revision, provenance, ?, 'brief', NULL, NULL,
           NULL, NULL, accepted_scope_revision, accepted_scope_digest, subject_revision, recorded_at, updated_at
    FROM attempts WHERE attempt_id = 'work-a-1'
"""
_INSERT_NOTE = """
    INSERT INTO item_design_notes
    SELECT item_id, 1, ?, 'design', definition_revision, definition_digest, ?
    FROM work_item_definition_revisions WHERE item_id = ?
"""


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
                    current_brief = int(
                        connection.execute(
                            "SELECT brief_artifact_ref_id FROM attempts WHERE attempt_id = 'work-a-1'"
                        ).fetchone()[0]
                    )
                    connection.execute(_INSERT_ATTEMPT, ("closed-1", "work-b", current_brief))
                self.exercise_relation_guards(path, current_brief)

    def exercise_relation_guards(self, path: Path, current_brief: int) -> None:
        cases = (
            (
                "attempts",
                "brief",
                _INSERT_ATTEMPT.replace("?, ?, 'done'", "'guard-attempt-1', 'work-c', 'done'"),
                "UPDATE attempts SET brief_artifact_ref_id = ? WHERE attempt_id = 'guard-attempt-1'",
            ),
            (
                "item_design_notes",
                "design",
                _INSERT_NOTE.replace(
                    "?, 'design', definition_revision, definition_digest, ?",
                    f"?, 'design', definition_revision, definition_digest, '{'a' * 40}'",
                ).replace("item_id = ?", "item_id = 'work-c'"),
                "UPDATE item_design_notes SET artifact_ref_id = ? WHERE item_id = 'work-c'",
            ),
            (
                "brief_derivations",
                "brief",
                f"""INSERT INTO brief_derivations VALUES (
                    {current_brief}, 'brief', ?, 'brief', 'work-a-1', (SELECT MIN(history_id) FROM transition_history)
                )""",
                "UPDATE brief_derivations SET parent_brief_artifact_ref_id = ? WHERE attempt_id = 'work-a-1'",
            ),
            (
                "brief_review_bindings",
                "evidence",
                f"""INSERT INTO brief_review_bindings VALUES (
                    {current_brief}, 'brief', 'work-a-1', ?, 'evidence', {current_brief}, 'brief', 'direct'
                )""",
                "UPDATE brief_review_bindings SET review_artifact_ref_id = ? WHERE attempt_id = 'work-a-1'",
            ),
            (
                "attempt_amendments",
                "evidence",
                f"""INSERT INTO attempt_amendments (
                    history_id, attempt_id, prior_attempt_revision, brief_artifact_ref_id, brief_artifact_kind,
                    amendment_class, change, reason, human_decision, base_candidate_revision,
                    base_snapshot_ref_id, base_snapshot_kind, base_review_ref_id, base_review_kind
                ) VALUES (
                    (SELECT MIN(history_id) FROM transition_history), 'work-a-1', 1, {current_brief}, 'brief',
                    'comment-or-name', 'change', 'reason', 'decision', 'candidate',
                    (SELECT MIN(artifact_ref_id) FROM artifact_refs WHERE kind = 'evidence'), 'evidence', ?, 'evidence'
                )""",
                "UPDATE attempt_amendments SET base_review_ref_id = ? WHERE attempt_id = 'work-a-1'",
            ),
            (
                "artifact_ownership",
                "evidence",
                "INSERT INTO artifact_ownership VALUES (?, 'work-a-1', X'01')",
                "UPDATE artifact_ownership SET artifact_ref_id = ? WHERE ownership_json = X'01'",
            ),
        )
        for name, kind, insert, update in cases:
            with self.subTest(relation=name):
                with _write(path) as connection:
                    purged = _seed_artifact(connection, kind, f"{name}-purged")
                    live = _seed_artifact(connection, kind, f"{name}-available")
                    for identity in (purged, live):
                        connection.execute("INSERT INTO artifact_ownership VALUES (?, 'closed-1', X'02')", (identity,))
                    connection.execute(_PURGE, (purged,))
                self.assert_rejected(path, insert, (purged,), "Live artifact owner", reinsert=False)
                with _write(path) as connection:
                    connection.execute(insert, (live,))
                self.assert_rejected(path, update, (purged,), "Live artifact owner", reinsert=False)
                self.assert_rejected(path, _PURGE, (live,), "cannot be purged", reinsert=False)
                self.assert_rejected(path, _INSERT_PURGED, (live,), "cannot be purged", reinsert=True)
                with _write(path) as connection:
                    self.assertEqual(
                        ("purged", None, None),
                        connection.execute(
                            "SELECT availability, content_encoding, payload FROM artifact_blobs WHERE artifact_ref_id = ?",
                            (purged,),
                        ).fetchone(),
                    )

    def test_unbound_preparation_and_liveness_changes_cannot_expose_purged_payloads(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        path = fixture.work / "state.sqlite3"
        with _write(path) as connection:
            unbound = _seed_artifact(connection, "brief", "staged-brief")
            connection.execute("INSERT INTO artifact_ownership VALUES (?, 'work-b', X'02')", (unbound,))
            note = _seed_artifact(connection, "design", "historic-note")
            connection.execute(_INSERT_NOTE, (note, "a" * 40, "work-b"))
            connection.execute(_PURGE, (note,))
        self.assert_rejected(path, _PURGE, (unbound,), "cannot be purged", reinsert=False)
        self.assert_rejected(
            path,
            "UPDATE work_items SET state = 'ready', outcome_evidence = NULL, queue_position = ? WHERE item_id = 'work-b'",
            (100,),
            "Live artifact owner",
            reinsert=False,
        )
