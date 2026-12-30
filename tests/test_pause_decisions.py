"""A native decision batch crosses pause persistence, fresh reads and exact human resolution."""

import hashlib
import json
import sqlite3
from contextlib import closing
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import msgspec
from mcp.server.mcpserver.exceptions import UnexpectedToolError

from pinboard import hook_reminders, stop_hook
from pinboard.adapters import review_operations
from pinboard.adapters.files import file_io, views
from pinboard.adapters.files.errors import ArtifactError, ArtifactErrorCode, FileIOError, FileIOErrorCode
from pinboard.adapters.sqlite import database
from pinboard.adapters.sqlite import state as sqlite_state
from pinboard.adapters.sqlite.decision_batches import read_decision_batches
from pinboard.adapters.sqlite.errors import StorageError, StorageErrorCode
from pinboard.adapters.sqlite.migration import schema_procedure
from pinboard.adapters.sqlite.models import OpenMode
from pinboard.adapters.sqlite.store import SQLiteWorkStore
from pinboard.application import decision_batches, queries, query_models, stored_state, work_brief_models
from pinboard.domain import decision_models, decisions, work_models
from pinboard.domain.errors import DecisionFailure, DecisionFailureCode
from pinboard.domain.identifiers import AttemptId, CandidateId, TaskId, WorkItemId
from pinboard.mcp import server
from tests.checkpoint_support import CheckpointFixture, CheckpointPackageSupport
from tests.native_support import call_advertised_tool, validate_advertised_result
from tests.sqlite_support import downgrade_to_v12, downgrade_to_v18, use_v1_pause_receipt
from tests.support import HOLD_UNBLOCKER, JsonObject, JsonValue
from tests.test_codex_hook import _link_default_board
from tests.test_merge_delta_and_refresh_base import (
    _advance_target_and_merge,
    _as_dict,
    _as_int,
    _git,
    _run_refresh_base,
)


def pause_payload() -> JsonObject:
    return {
        "schema": "pinboard-pause-decisions/v2",
        "reason": "Two choices need the human.",
        "decisions": [
            {
                "decision_id": "input-policy",
                "question": "Which input policy?",
                "options": ["Reject", "Replace"],
                "recommendation": "Reject",
                "unblocks": "Input handling",
                "deferral_cost": "Input work waits.",
                "stop_kind": "product-tradeoff",
                "conflicting_authorities": ["Brief Contract 1", "tests/test_input.py:81"],
            },
            {
                "decision_id": "queue-placement",
                "question": "Where should it go?",
                "options": ["Front", "Back"],
                "recommendation": "Back",
                "unblocks": "Queue placement",
                "deferral_cost": "Placement waits.",
                "stop_kind": "product-tradeoff",
                "conflicting_authorities": ["Brief Contract 1", "tests/test_input.py:81"],
            },
        ],
    }


class PauseDecisionsTest(CheckpointPackageSupport):
    def test_pending_batch_rejects_partial_duplicate_unknown_and_dependency_bypasses(self) -> None:
        fixture = replace(self.active_fixture(), call_native_tool=call_advertised_tool)
        self.assertEqual(
            "committed",
            self.transition_result(fixture, self.project_action(fixture, "pause:work-a-1"), pause_payload())["status"],
        )
        answers: JsonObject = {
            "schema": "pinboard-resolve-pause-decisions/v1",
            "brief_artifact_ref_id": None,
            "resolutions": [
                {"kind": "answer", "decision_id": "input-policy", "human_decision": "Reject."},
                {
                    "kind": "defer",
                    "decision_id": "queue-placement",
                    "human_decision": "Defer.",
                    "reopen_condition": "After input handling ships.",
                },
            ],
        }
        before = fixture.store.validated_snapshot()
        selected = fixture.store.read_item_status(WorkItemId("work-a"))
        assert selected is not None
        unavailable = fixture.call_advertised_tool(
            server.TRANSITION_TOOL,
            {
                "request": {
                    "project_root": str(fixture.project),
                    "work_root": str(fixture.work),
                    "role": "project",
                    "receipt": {
                        "action_id": {"kind": "resume", "subject": "work-a"},
                        "subject_revision": str(selected.work_item.subject_revision),
                    },
                    "payload": answers,
                    "actor_task_id": "review-owner",
                    "actor_host_id": "local",
                }
            },
        )
        self.assertEqual("ACTION_NOT_AVAILABLE", unavailable["code"], unavailable)
        self.assertEqual(before, fixture.store.validated_snapshot())
        self.assertEqual(
            0,
            self.run_cli(
                *fixture.common,
                "close",
                "work-c",
                "--outcome",
                "done",
                "--reason",
                "Prerequisite done.",
                "--task-id",
                "review-owner",
                "--host-id",
                "local",
            )[0],
        )
        action = self.project_action(fixture, "resume:work-a")
        before = fixture.store.validated_snapshot()
        for condition in ("partial", "duplicate", "unknown", "missing-condition", "missing-words"):
            with self.subTest(condition=condition):
                malformed = deepcopy(answers)
                rows = self.json_array(malformed["resolutions"])
                if condition == "partial":
                    rows.pop()
                elif condition == "duplicate":
                    rows.append(rows[0])
                elif condition == "unknown":
                    rows.append({"kind": "answer", "decision_id": "unrelated", "human_decision": "Unknown."})
                elif condition == "missing-condition":
                    self.json_object(rows[1]).pop("reopen_condition")
                else:
                    self.json_object(rows[0]).pop("human_decision")
                rejected = self.transition_result(fixture, action, malformed)
                self.assertEqual("TRANSITION_INPUT_INVALID", rejected["code"], rejected)
                if condition == "partial":
                    self.assertIn("queue-placement", str(rejected["message"]))
                self.assertEqual(before, fixture.store.validated_snapshot())

    def test_batch_receipt_and_reference_roll_back_together(self) -> None:
        fixture = self.active_fixture()
        action = self.project_action(fixture, "pause:work-a-1")
        before = fixture.store.validated_snapshot()
        append = sqlite_state.append_history

        def append_then_fail(
            connection: sqlite3.Connection, records: tuple[stored_state.StoredTransitionReceipt, ...]
        ) -> None:
            append(connection, records)
            raise RuntimeError("Controlled failure after receipt and reference writes.")

        with (
            patch.object(sqlite_state, "append_history", side_effect=append_then_fail),
            self.assertRaises(UnexpectedToolError),
        ):
            self.transition_result(fixture, action, pause_payload())
        self.assertEqual(before, SQLiteWorkStore(fixture.work / "state.sqlite3").validated_snapshot())

    def test_selected_batch_read_is_indexed_and_full_validation_finds_missing_projection(self) -> None:
        fixture = self.active_fixture()
        self.assertEqual(
            "committed",
            self.transition_result(fixture, self.project_action(fixture, "pause:work-a-1"), pause_payload())["status"],
        )
        before = fixture.store.validated_snapshot()
        with closing(database.open_database(fixture.work / "state.sqlite3", OpenMode.READ_WRITE)) as connection:
            statements: list[str] = []
            connection.set_trace_callback(statements.append)
            expected = read_decision_batches(connection, (AttemptId("work-a-1"),))
            selected_count = len(statements)
            connection.execute("BEGIN")
            for index in range(40):
                connection.execute(
                    """INSERT INTO transition_history(history_id, project_revision, action_id, action_kind,
                    subject_id, authorization_kind, input_schema, input_json, outcome_schema, outcome_json, committed_at)
                    SELECT ?, ?, ?, action_kind, 'unrelated-attempt', authorization_kind, 'decision/v1', '{}', outcome_schema,
                    outcome_json, committed_at FROM transition_history WHERE history_id = ?""",
                    (
                        100000 + index,
                        100000 + index,
                        f"unrelated-{index}",
                        expected[AttemptId("work-a-1")].pause_history_id,
                    ),
                )
            statements.clear()
            self.assertEqual(expected, read_decision_batches(connection, (AttemptId("work-a-1"),)))
            selected_statements = tuple(statements)
            self.assertEqual(selected_count, len(selected_statements))
            connection.set_trace_callback(None)
            for statement in selected_statements:
                details = [str(row[3]).upper() for row in connection.execute(f"EXPLAIN QUERY PLAN {statement}")]
                self.assertTrue(any("SEARCH " in detail for detail in details), details)
                self.assertFalse(any("SCAN " in detail for detail in details), details)
            connection.rollback()
            connection.execute("BEGIN")
            connection.execute("DELETE FROM attempt_decision_batches")
            with self.assertRaises(StorageError):
                sqlite_state.read_state(connection)
            with self.assertRaises(StorageError):
                sqlite_state.read_project_export_state(connection)
            connection.rollback()
            connection.execute("BEGIN")
            connection.execute(
                "UPDATE transition_history SET input_json = '{}' WHERE input_schema = 'pinboard-pause-decisions/v2'"
            )
            with self.assertRaises(StorageError):
                read_decision_batches(connection, (AttemptId("work-a-1"),))
            connection.rollback()
            malformed = pause_payload()
            self.json_object(self.json_array(malformed["decisions"])[0])["conflicting_authorities"] = [
                "Brief Contract 1"
            ]
            connection.execute("BEGIN")
            connection.execute(
                "UPDATE transition_history SET input_json = ? WHERE input_schema = 'pinboard-pause-decisions/v2'",
                (msgspec.json.encode(malformed, order="sorted").decode(),),
            )
            with self.assertRaisesRegex(StorageError, "Decision 'input-policy' conflicting_authorities"):
                read_decision_batches(connection, (AttemptId("work-a-1"),))
            connection.rollback()
        self.assertEqual(before, fixture.store.validated_snapshot())

    def assert_current_batch(self, fixture: CheckpointFixture, question: str, answer: str | None) -> None:
        roots = {"project_root": str(fixture.project), "work_root": str(fixture.work)}
        inspected = fixture.call_advertised_tool(
            server.ATTEMPT_INSPECT_TOOL, {**roots, "attempt_id": "work-a-1", "reconciliation": None}
        )
        batch = self.json_object(self.json_object(inspected["continuation"])["decision_batch"])
        self.assertEqual(question, self.json_object(self.json_array(batch["decisions"])[0])["question"])
        for name in ("items/work-a.md", "board.md", "board.html"):
            text = (fixture.work / "views" / name).read_text()
            self.assertIn(question, text, name)
            self.assertIn("Input work waits.", text, name)
            if answer is not None:
                self.assertIn(answer.splitlines()[0], text, name)
        validated, stdout, stderr = self.run_cli(*fixture.common, "validate", "--json")
        self.assertEqual(0, validated, f"{stdout}\n{stderr}")

    def assert_decision_handoff(self, fixture: CheckpointFixture, expected: JsonObject) -> None:
        roots = {"project_root": str(fixture.project), "work_root": str(fixture.work)}
        inspect = fixture.call_advertised_tool(
            server.ATTEMPT_INSPECT_TOOL, {**roots, "attempt_id": "work-a-1", "reconciliation": None}
        )
        status = fixture.call_advertised_tool(
            server.ITEM_STATUS_TOOL, {"request": {**roots, "operation": "item", "item_id": "work-a"}}
        )
        for tool, response, owner in (
            (server.ATTEMPT_INSPECT_TOOL, inspect, self.json_object(inspect["continuation"])),
            (server.ITEM_STATUS_TOOL, status, self.json_object(self.json_array(status["attempts"])[0])),
        ):
            batch = self.json_object(owner["decision_batch"])
            decision = self.json_object(self.json_array(batch["decisions"])[0])
            self.assertEqual(expected, decision)
            if "stop_kind" in decision:
                for field in ("stop_kind", "conflicting_authorities"):
                    known = decision.pop(field)
                    with self.subTest(tool=tool, missing=field), self.assertRaises(RuntimeError):
                        validate_advertised_result(tool, response)
                    decision[field] = known

        view_root = fixture.work / "views"
        html = (view_root / "board.html").read_text()
        data = html.split('<script id="board-data" type="application/json">', 1)[1].split("</script>", 1)[0]
        item = next(item for item in json.loads(data)["items"] if item["item_id"] == "work-a")
        self.assertEqual(expected, item["standing"]["decision_batch"]["decisions"][0])
        for name in ("items/work-a.md", "board.md"):
            lines = (line.strip() for line in (view_root / name).read_text().splitlines())
            markdown = "\n".join(lines)
            if "stop_kind" in expected:
                self.assertIn("- Stop kind: product-tradeoff\n- Conflicting authorities:\n", markdown)
                self.assertIn("- tests/test_input.py:81", markdown)
            else:
                self.assertNotIn("- Stop kind:", markdown)
                self.assertNotIn("- Conflicting authorities:", markdown)

    def test_v12_preview_apply_reload_export_validate_and_exact_reversal(self) -> None:  # noqa: PLR0915 - one persisted migration, refresh and reversal journey
        fixture = self.checkpoint_fixture()
        path = fixture.work / "state.sqlite3"
        expected = fixture.store.validated_snapshot()
        rebuilt, stdout, stderr = self.run_cli(*fixture.common, "views", "rebuild")
        self.assertEqual(0, rebuilt, f"{stdout}\n{stderr}")
        markdown_views = tuple(
            view for view in (fixture.work / "views").rglob("*.md") if "authority: sqlite-v22" in view.read_text()
        )
        self.assertTrue(markdown_views)
        for view in markdown_views:
            current = view.read_text()
            self.assertIn("authority: sqlite-v22", current)
            stale = current.replace("authority: sqlite-v22", "authority: sqlite-v12")
            view.write_text(stale)
            self.assertEqual(stale, view.read_text())
        downgrade_to_v12(path)
        original = path.read_bytes()
        with self.assertRaises(StorageError) as refused:
            database.open_database(path, OpenMode.READ_ONLY)
        self.assertEqual(StorageErrorCode.SCHEMA_UNSUPPORTED, refused.exception.code)
        self.assertEqual(original, path.read_bytes())
        preview = self.run_json_cli(*fixture.common, "migrate-schema")
        plan_id = str(preview["plan_id"])
        self.assertEqual("unblockers-advance", self.json_object(preview["plan"])["kind"])
        self.assertEqual(original, path.read_bytes())
        verify = database._verify_v13_schema

        def fail_before_commit(connection: sqlite3.Connection) -> None:
            verify(connection)
            if connection.execute("PRAGMA database_list").fetchone()[2] == str(path):
                raise StorageError(StorageErrorCode.INVALID_STATE, "Controlled pre-commit failure.")

        with patch.object(database, "_verify_v13_schema", side_effect=fail_before_commit):
            failed = schema_procedure.apply_schema(path, plan_id)
        self.assertIsInstance(failed, schema_procedure.SchemaProcedureFailure)
        self.assertEqual(original, path.read_bytes())
        self.assertEqual(original, (fixture.work / "migration" / f"{plan_id}.v12").read_bytes())
        migrated = self.run_json_cli(*fixture.common, "migrate-schema", "--apply", plan_id)
        self.assertEqual("sqlite-v13", migrated["authority"])
        self.assertIsNone(migrated["warning"])
        intermediate = path.read_bytes()
        amendments = self.run_json_cli(*fixture.common, "migrate-schema")
        self.assertEqual("amendments-advance", self.json_object(amendments["plan"])["kind"])
        amendment_plan = str(amendments["plan_id"])
        migrated_v14 = self.run_json_cli(*fixture.common, "migrate-schema", "--apply", amendment_plan)
        self.assertEqual("sqlite-v14", migrated_v14["authority"])
        self.assertIsNone(migrated_v14["warning"])
        intermediate_v14 = path.read_bytes()
        holds = self.run_json_cli(*fixture.common, "migrate-schema")
        self.assertEqual("hold-releases-advance", self.json_object(holds["plan"])["kind"])
        holds_plan = str(holds["plan_id"])
        migrated_v15 = self.run_json_cli(*fixture.common, "migrate-schema", "--apply", holds_plan)
        self.assertEqual("sqlite-v15", migrated_v15["authority"])
        self.assertIsNone(migrated_v15["warning"])
        intermediate_v15 = path.read_bytes()
        lifetime = self.run_json_cli(*fixture.common, "migrate-schema")
        lifetime_plan = str(lifetime["plan_id"])
        migrated_v16 = self.run_json_cli(*fixture.common, "migrate-schema", "--apply", lifetime_plan)
        self.assertEqual("sqlite-v16", migrated_v16["authority"])
        self.assertIsNone(migrated_v16["warning"])
        intermediate_v16 = path.read_bytes()
        behavioral = self.run_json_cli(*fixture.common, "migrate-schema")
        behavioral_plan = str(behavioral["plan_id"])
        self.run_json_cli(*fixture.common, "migrate-schema", "--apply", behavioral_plan)
        intermediate_v17 = path.read_bytes()
        checkpoint_plan = str(self.run_json_cli(*fixture.common, "migrate-schema")["plan_id"])
        migrated_v18 = self.run_json_cli(*fixture.common, "migrate-schema", "--apply", checkpoint_plan)
        self.assertEqual("sqlite-v18", migrated_v18["authority"])
        self.assertIsNone(migrated_v18["warning"])
        intermediate_v18 = path.read_bytes()
        lineage_plan = str(self.run_json_cli(*fixture.common, "migrate-schema")["plan_id"])
        lineage = self.run_json_cli(*fixture.common, "migrate-schema", "--apply", lineage_plan)
        self.assertEqual("sqlite-v19", lineage["authority"])
        intermediate_v19 = path.read_bytes()
        queue_plan = str(self.run_json_cli(*fixture.common, "migrate-schema")["plan_id"])
        queue_migrated = self.run_json_cli(*fixture.common, "migrate-schema", "--apply", queue_plan)
        self.assertEqual("sqlite-v20", queue_migrated["authority"])
        self.assertIsNone(queue_migrated["warning"])
        intermediate_v20 = path.read_bytes()
        design_plan = str(self.run_json_cli(*fixture.common, "migrate-schema")["plan_id"])
        design_migrated = self.run_json_cli(*fixture.common, "migrate-schema", "--apply", design_plan)
        self.assertEqual("sqlite-v21", design_migrated["authority"])
        self.assertIsNone(design_migrated["warning"])
        intermediate_v21 = path.read_bytes()
        review_pause_plan = str(self.run_json_cli(*fixture.common, "migrate-schema")["plan_id"])
        current = self.run_json_cli(*fixture.common, "migrate-schema", "--apply", review_pause_plan)
        self.assertEqual("sqlite-v22", current["authority"])
        self.assertIsNone(current["warning"])
        for view in markdown_views:
            self.assertIn("authority: sqlite-v22", view.read_text())
            self.assertNotIn("authority: sqlite-v12", view.read_text())
        self.assertEqual(expected, SQLiteWorkStore(path).validated_snapshot())
        exported = self.run_json_cli(*fixture.common, "export")
        self.assertEqual(22, self.json_object(exported["project"])["schema_version"])
        validated = self.run_json_cli(*fixture.common, "validate")
        self.assertTrue(validated["valid"])
        self.assertNotIn(
            "VIEW_REFRESH_REQUIRED",
            [self.json_object(value)["code"] for value in self.json_array(validated["diagnostics"])],
        )
        for forward, authority, restored in (
            (review_pause_plan, "sqlite-v21", intermediate_v21),
            (design_plan, "sqlite-v20", intermediate_v20),
            (queue_plan, "sqlite-v19", intermediate_v19),
            (lineage_plan, "sqlite-v18", intermediate_v18),
            (checkpoint_plan, "sqlite-v17", intermediate_v17),
            (behavioral_plan, "sqlite-v16", intermediate_v16),
            (lifetime_plan, "sqlite-v15", intermediate_v15),
            (holds_plan, "sqlite-v14", intermediate_v14),
            (amendment_plan, "sqlite-v13", intermediate),
            (plan_id, "sqlite-v12", original),
        ):
            reverse = self.run_json_cli(*fixture.common, "migrate-schema", "--reverse", forward)
            reversed_result = self.run_json_cli(*fixture.common, "migrate-schema", "--apply", str(reverse["plan_id"]))
            self.assertEqual(authority, reversed_result["authority"])
            self.assertIsNone(reversed_result["warning"])
            self.assertEqual(restored, path.read_bytes())
        self.run_json_cli(*fixture.common, "migrate-schema", "--apply", plan_id)
        self.run_json_cli(*fixture.common, "migrate-schema", "--apply", amendment_plan)
        self.run_json_cli(*fixture.common, "migrate-schema", "--apply", holds_plan)
        self.run_json_cli(*fixture.common, "migrate-schema", "--apply", lifetime_plan)
        self.run_json_cli(*fixture.common, "migrate-schema", "--apply", behavioral_plan)
        self.run_json_cli(*fixture.common, "migrate-schema", "--apply", checkpoint_plan)
        self.run_json_cli(*fixture.common, "migrate-schema", "--apply", lineage_plan)
        self.run_json_cli(*fixture.common, "migrate-schema", "--apply", queue_plan)
        self.run_json_cli(*fixture.common, "migrate-schema", "--apply", design_plan)
        self.run_json_cli(*fixture.common, "migrate-schema", "--apply", review_pause_plan)
        changed = self.transition_result(
            fixture,
            self.project_action(fixture, "return-for-correction:work-a-1"),
            {"reason": "A later supported write."},
        )
        self.assertEqual("committed", changed["status"], changed)
        later = path.read_bytes()
        self.assertIsInstance(
            schema_procedure.preview_schema(path, holds_plan), schema_procedure.SchemaProcedureFailure
        )
        self.assertIsInstance(
            schema_procedure.preview_schema(path, amendment_plan), schema_procedure.SchemaProcedureFailure
        )
        self.assertEqual(later, path.read_bytes())

    def test_committed_migration_to_current_reports_committed_when_the_view_refresh_after_it_fails(self) -> None:
        for failure in (
            ArtifactError(ArtifactErrorCode.STORAGE_IO_ERROR, "Controlled brief read failure."),
            FileIOError(FileIOErrorCode.FILE_PUBLISH_FAILED, "Controlled view write failure."),
        ):
            with self.subTest(failure=type(failure).__name__):
                fixture = self.checkpoint_fixture()
                path = fixture.work / "state.sqlite3"
                expected = fixture.store.validated_snapshot()
                downgrade_to_v18(path)
                lineage_plan = str(self.run_json_cli(*fixture.common, "migrate-schema")["plan_id"])
                self.run_json_cli(*fixture.common, "migrate-schema", "--apply", lineage_plan)
                queue_plan = str(self.run_json_cli(*fixture.common, "migrate-schema")["plan_id"])
                self.run_json_cli(*fixture.common, "migrate-schema", "--apply", queue_plan)
                design_plan = str(self.run_json_cli(*fixture.common, "migrate-schema")["plan_id"])
                self.run_json_cli(*fixture.common, "migrate-schema", "--apply", design_plan)
                plan_id = str(self.run_json_cli(*fixture.common, "migrate-schema")["plan_id"])
                with patch("pinboard.cli.migration.schema_migration.work_views.rebuild", side_effect=failure):
                    migrated = self.run_json_cli(*fixture.common, "migrate-schema", "--apply", plan_id)
                self.assertEqual(
                    ("migrated", "committed", "do-not-retry", True, "sqlite-v22"),
                    (
                        migrated["status"],
                        migrated["effect"],
                        migrated["retry"],
                        migrated["state_changed"],
                        migrated["authority"],
                    ),
                )
                warning = str(migrated["warning"])
                self.assertIn("Schema migration committed", warning)
                self.assertIn("pinboard views rebuild", warning)
                self.assertIn("do not replay the migration", warning)
                self.assertEqual(expected, SQLiteWorkStore(path).validated_snapshot())

    def test_native_pause_reloads_and_resolves_mixed_versions_without_rewriting_evidence(self) -> None:  # noqa: PLR0915 - one persisted two-batch journey
        fixture = replace(self.active_fixture(), call_native_tool=call_advertised_tool)
        closed, stdout, stderr = self.run_cli(
            *fixture.common,
            "close",
            "work-c",
            "--outcome",
            "done",
            "--reason",
            "The prerequisite is satisfied.",
            "--task-id",
            "review-owner",
            "--host-id",
            "local",
        )
        self.assertEqual(0, closed, f"{stdout}\n{stderr}")
        payload = pause_payload()
        paused = self.transition_result(fixture, self.project_action(fixture, "pause:work-a-1"), payload)
        self.assertEqual("committed", paused["status"], paused)
        fresh = SQLiteWorkStore(fixture.work / "state.sqlite3")
        context = fresh.read_item_status(WorkItemId("work-a"))
        assert context is not None
        batch = context.batches_by_attempt[next(iter(context.batches_by_attempt))]
        self.assertEqual(["input-policy", "queue-placement"], [row.decision_id for row in batch.decisions])
        self.assertIsNone(batch.resolution)
        self.assert_current_batch(fixture, "Which input policy?", None)
        first = batch.decisions[0]
        assert isinstance(first, decision_batches.CurrentDecisionView)
        self.assertEqual(work_models.PauseStopKind.PRODUCT_TRADEOFF, first.stop_kind)
        self.assertEqual(("Brief Contract 1", "tests/test_input.py:81"), first.conflicting_authorities)
        expected = self.json_object(self.json_array(payload["decisions"])[0])
        self.assert_decision_handoff(fixture, expected)

        legacy_bytes = use_v1_pause_receipt(fixture.work / "state.sqlite3", batch.pause_history_id)
        legacy_batch = fresh.read_attempt_context(AttemptId("work-a-1"))
        assert isinstance(legacy_batch, query_models.NonterminalAttemptContextFacts)
        assert legacy_batch.decision_batch is not None
        self.assertIsInstance(legacy_batch.decision_batch.decisions[0], decision_batches.HistoricalDecisionView)
        rebind = self.transition_result(
            fixture,
            self.project_action(fixture, "rebind-attempt:work-a-1"),
            {
                "branch": fixture.brief.branch,
                "base_revision": fixture.brief.base_revision,
                "brief_artifact_ref_id": int(legacy_batch.brief_artifact_ref_id),
            },
        )
        self.assertEqual("committed", rebind["status"], rebind)
        self.assert_current_batch(fixture, "Which input policy?", None)
        self.assert_decision_handoff(
            fixture,
            {key: value for key, value in expected.items() if key not in {"stop_kind", "conflicting_authorities"}},
        )
        before = fresh.validated_snapshot()
        resume = self.project_action(fixture, "resume:work-a")
        refused = self.transition_result(fixture, resume, {})
        self.assertEqual("TRANSITION_INPUT_INVALID", refused["code"], refused)
        self.assertIn("input-policy", str(refused["message"]))
        self.assertEqual(before, fresh.validated_snapshot())
        words = "Reject it exactly as supplied.\nKeep the human's words."
        resumed = self.transition_result(
            fixture,
            resume,
            {
                "schema": "pinboard-resolve-pause-decisions/v1",
                "brief_artifact_ref_id": None,
                "resolutions": [
                    {"kind": "answer", "decision_id": "input-policy", "human_decision": words},
                    {
                        "kind": "defer",
                        "decision_id": "queue-placement",
                        "human_decision": "Defer placement.",
                        "reopen_condition": "Reopen when the next queue item is chosen.",
                    },
                ],
            },
        )
        self.assertEqual("committed", resumed["status"], resumed)
        status = fixture.call_advertised_tool(
            server.ITEM_STATUS_TOOL,
            {
                "request": {
                    "operation": "item",
                    "item_id": "work-a",
                    "project_root": str(fixture.project),
                    "work_root": str(fixture.work),
                }
            },
        )
        attempt = self.json_object(self.json_array(status["attempts"])[0])
        resolved = self.json_object(self.json_object(attempt["decision_batch"])["resolution"])
        self.assertEqual(words, self.json_object(self.json_array(resolved["resolutions"])[0])["human_decision"])
        self.assertEqual("review-owner", resolved["actor_task_id"])
        self.assertEqual("local", resolved["actor_host_id"])
        self.assert_current_batch(fixture, "Which input policy?", words)
        plain = self.transition_result(
            fixture,
            self.project_action(fixture, "pause:work-a-1"),
            {"reason": "A plain pause.", "unblocker": HOLD_UNBLOCKER},
        )
        self.assertEqual("committed", plain["status"], plain)
        self.assert_current_batch(fixture, "Which input policy?", words)
        rebind = self.transition_result(
            fixture,
            self.project_action(fixture, "rebind-attempt:work-a-1"),
            {
                "branch": fixture.brief.branch,
                "base_revision": fixture.brief.base_revision,
                "brief_artifact_ref_id": int(fresh.validated_snapshot().lifecycle.attempts[0].brief_artifact_ref_id),
            },
        )
        self.assertEqual("committed", rebind["status"], rebind)
        self.assert_current_batch(fixture, "Which input policy?", words)
        plain_resume = self.transition_result(fixture, self.project_action(fixture, "resume:work-a"), {})
        self.assertEqual("committed", plain_resume["status"], plain_resume)
        second = pause_payload()
        decisions = self.json_array(second["decisions"])
        self.json_object(decisions[0])["question"] = "Which input policy now?"
        self.assertEqual(
            "committed",
            self.transition_result(fixture, self.project_action(fixture, "pause:work-a-1"), second)["status"],
        )
        self.assert_current_batch(fixture, "Which input policy now?", None)
        before = fresh.validated_snapshot()
        stale = self.transition_result(fixture, resume, {})
        self.assertEqual("rejected", stale["status"], stale)
        self.assertEqual(before, fresh.validated_snapshot())
        exported = self.run_json_cli(*fixture.common, "export")
        transitions = [self.json_object(row) for row in self.json_array(exported["transitions"])]
        (historical,) = (row for row in transitions if row["input_schema"] == "pinboard-pause-decisions/v1")
        (current,) = (row for row in transitions if row["input_schema"] == "pinboard-pause-decisions/v2")
        self.assertEqual(legacy_bytes, msgspec.json.encode(historical["input"], order="sorted"))
        current_decision = self.json_object(self.json_array(self.json_object(current["input"])["decisions"])[0])
        self.assertEqual("Which input policy now?", current_decision["question"])
        self.assertEqual(["Brief Contract 1", "tests/test_input.py:81"], current_decision["conflicting_authorities"])
        with closing(sqlite3.connect(fixture.work / "state.sqlite3")) as connection:
            (recorded,) = connection.execute(
                "SELECT input_json FROM transition_history WHERE history_id = ?", (batch.pause_history_id,)
            ).fetchone()
        self.assertEqual(legacy_bytes, recorded.encode())
        history_text = (fixture.work / "views" / "history" / f"{batch.pause_history_id}.md").read_text()
        self.assertIn("Which input policy?", history_text)
        self.assertIn("Reject", history_text)

    def test_strict_batches_and_own_worker_pause_preserve_independent_inputs(self) -> None:
        fixture = replace(self.active_fixture(), call_native_tool=call_advertised_tool)
        action = self.project_action(fixture, "pause:work-a-1")
        before = fixture.store.validated_snapshot()
        for condition in ("missing", "duplicate-id", "invalid-id", "duplicate-option", "recommendation", "unknown"):
            with self.subTest(condition=condition):
                malformed = deepcopy(pause_payload())
                decisions = self.json_array(malformed["decisions"])
                first = self.json_object(decisions[0])
                if condition == "missing":
                    first.pop("question")
                elif condition == "duplicate-id":
                    self.json_object(decisions[1])["decision_id"] = first["decision_id"]
                elif condition == "invalid-id":
                    first["decision_id"] = "Invalid ID"
                elif condition == "duplicate-option":
                    first["options"] = ["Reject", "Reject"]
                elif condition == "recommendation":
                    first["recommendation"] = "Unknown option"
                else:
                    malformed["extra"] = True
                rejected = self.transition_result(fixture, action, malformed)
                self.assertEqual("TRANSITION_INPUT_INVALID", rejected["code"], rejected)
                self.assertEqual(before, fixture.store.validated_snapshot())
        lease = self.native_attempt_acquire(fixture, "batch-worker")
        own = self.native_actions(fixture, "pause", "work-a-1", role="worker", lease=lease)
        paused = self.transition_result(fixture, own, pause_payload())
        self.assertEqual("committed", paused["status"], paused)
        fresh = SQLiteWorkStore(fixture.work / "state.sqlite3").read_attempt_context(AttemptId("work-a-1"))
        assert isinstance(fresh, query_models.NonterminalAttemptContextFacts) and fresh.decision_batch is not None
        self.assertEqual("batch-worker", fresh.decision_batch.actor_task_id)
        first = fresh.decision_batch.decisions[0]
        assert isinstance(first, decision_batches.CurrentDecisionView)
        self.assertEqual(work_models.PauseStopKind.PRODUCT_TRADEOFF, first.stop_kind)
        paused_snapshot = fixture.store.validated_snapshot()
        replay = self.transition_result(fixture, own, pause_payload())
        self.assertEqual("rejected", replay["status"], replay)
        self.assertEqual(paused_snapshot, fixture.store.validated_snapshot())
        other = self.checkpoint_fixture()
        before = other.store.validated_snapshot()
        rejected = self.transition_result(
            other, self.project_action(other, "return-for-correction:work-a-1"), pause_payload()
        )
        self.assertEqual("TRANSITION_INPUT_INVALID", rejected["code"], rejected)
        self.assertEqual(before, other.store.validated_snapshot())

    def test_current_pause_rejects_legacy_or_invalid_provenance_without_effect(self) -> None:
        fixture = replace(self.active_fixture(), call_native_tool=call_advertised_tool)
        action = self.project_action(fixture, "pause:work-a-1")
        before = fixture.store.validated_snapshot()
        for condition, diagnostic in (
            ("v1", "schema"),
            ("missing-kind", "stop_kind"),
            ("unknown-kind", "stop_kind"),
            ("missing-locators", "conflicting_authorities"),
            ("empty-locators", "conflicting_authorities"),
            ("blank-locator", "conflicting_authorities"),
            ("duplicate-locators", "Decision 'input-policy' conflicting_authorities must be unique."),
            ("product-tradeoff", "Decision 'input-policy' conflicting_authorities must contain at least 2 locators"),
            (
                "brief-or-contract-amendment",
                "Decision 'input-policy' conflicting_authorities must contain at least 2 locators",
            ),
            ("scope-expansion", "Decision 'input-policy' conflicting_authorities must contain at least 2 locators"),
            ("one-tradeoff-option", "Decision 'input-policy' options must contain at least 2 choices"),
            ("empty-decisions", "decisions"),
        ):
            with self.subTest(condition=condition):
                malformed = pause_payload()
                decisions = self.json_array(malformed["decisions"])
                first = self.json_object(decisions[0])
                match condition:
                    case "v1":
                        malformed["schema"] = "pinboard-pause-decisions/v1"
                    case "missing-kind":
                        first.pop("stop_kind")
                    case "unknown-kind":
                        first["stop_kind"] = "local-preference"
                    case "missing-locators":
                        first.pop("conflicting_authorities")
                    case "empty-locators":
                        self.json_array(first["conflicting_authorities"]).clear()
                    case "blank-locator":
                        first["conflicting_authorities"] = [" "]
                    case "duplicate-locators":
                        first["conflicting_authorities"] = ["Brief Contract 1", "Brief Contract 1"]
                    case "product-tradeoff" | "brief-or-contract-amendment" | "scope-expansion":
                        first["stop_kind"] = condition
                        first["conflicting_authorities"] = ["Brief Contract 1"]
                    case "one-tradeoff-option":
                        first["options"] = ["Reject"]
                    case "empty-decisions":
                        decisions.clear()
                rejected = self.transition_result(fixture, action, malformed)
                self.assertEqual("TRANSITION_INPUT_INVALID", rejected["code"], rejected)
                self.assertIn(diagnostic, str(rejected["message"]), rejected)
                self.assertEqual(
                    ("unchanged", False, []),
                    (rejected["effect"], rejected["state_changed"], rejected["changed_surfaces"]),
                    rejected,
                )
                self.assertEqual(before, fixture.store.validated_snapshot())

    def test_published_pause_reloads_tradeoff_and_external_ceiling_at_their_minima(self) -> None:
        fixture = replace(self.active_fixture(), call_native_tool=call_advertised_tool)
        payload = pause_payload()
        external = self.json_object(self.json_array(payload["decisions"])[1])
        external.update(
            stop_kind="external-ceiling",
            conflicting_authorities=["Host API requirement 1"],
            options=["Back"],
        )
        paused = self.transition_result(fixture, self.project_action(fixture, "pause:work-a-1"), payload)
        self.assertEqual("committed", paused["status"], paused)

        fresh = SQLiteWorkStore(fixture.work / "state.sqlite3").read_attempt_context(AttemptId("work-a-1"))
        assert isinstance(fresh, query_models.NonterminalAttemptContextFacts) and fresh.decision_batch is not None
        tradeoff, ceiling = fresh.decision_batch.decisions
        assert isinstance(tradeoff, decision_batches.CurrentDecisionView)
        assert isinstance(ceiling, decision_batches.CurrentDecisionView)
        self.assertEqual(work_models.PauseStopKind.PRODUCT_TRADEOFF, tradeoff.stop_kind)
        self.assertEqual(("Brief Contract 1", "tests/test_input.py:81"), tradeoff.conflicting_authorities)
        self.assertEqual(("Reject", "Replace"), tradeoff.options)
        self.assertEqual(work_models.PauseStopKind.EXTERNAL_CEILING, ceiling.stop_kind)
        self.assertEqual(("Host API requirement 1",), ceiling.conflicting_authorities)
        self.assertEqual(("Back",), ceiling.options)

    def test_worker_pause_in_review_rejects_without_effect(self) -> None:
        fixture = replace(self.checkpoint_fixture(), call_native_tool=call_advertised_tool)
        lease = self.native_attempt_acquire(fixture, "review-worker")
        action = self.project_action(fixture, "pause:work-a-1")
        before = fixture.store.validated_snapshot()
        payload = pause_payload()
        payload["schema"] = "pinboard-pause-decisions/v3"
        self.json_object(self.json_array(payload["decisions"])[0])["stop_kind"] = "review-loop-circuit-breaker"
        rejected = fixture.call_advertised_tool(
            server.TRANSITION_TOOL,
            {
                "request": {
                    "project_root": str(fixture.project),
                    "work_root": str(fixture.work),
                    "role": "worker",
                    "receipt": {
                        "action_id": action["action_id"],
                        "subject_revision": action["subject_revision"],
                    },
                    "lease_id": lease["lease_id"],
                    "generation": lease["generation"],
                    "payload": payload,
                }
            },
        )
        self.assertEqual(
            ("ATTEMPT_LEASE_REQUIRED", False, []),
            (rejected["code"], rejected["state_changed"], rejected["changed_surfaces"]),
            rejected,
        )
        self.assertIn("active item", str(rejected["message"]))
        self.assertEqual(before, fixture.store.validated_snapshot())

    def _attempt_candidate_row(self, db: Path, attempt_id: str) -> tuple[str, str | None, str | None]:
        with closing(sqlite3.connect(db)) as conn:
            row = conn.execute(
                "SELECT state, candidate_revision, candidate_recorded_at FROM attempts WHERE attempt_id = ?",
                (attempt_id,),
            ).fetchone()
        assert row is not None
        return row[0], row[1], row[2]

    def _review_pause_setup(self) -> tuple[CheckpointFixture, Path, str, str]:
        fixture = replace(self.checkpoint_fixture(), call_native_tool=call_advertised_tool)
        db = fixture.work / "state.sqlite3"
        state, candidate, recorded_at = self._attempt_candidate_row(db, "work-a-1")
        assert state == "review" and candidate is not None and recorded_at is not None
        return fixture, db, candidate, recorded_at

    def test_review_pause_preserves_candidate_and_resumes_back_to_review(self) -> None:
        fixture, db, original_candidate, original_recorded_at = self._review_pause_setup()
        durable = file_io.resolve_durable_roots(fixture.project, fixture.work)
        now = datetime.now(UTC)

        # Pause is legal on REVIEW; block is not.
        before_block = fixture.store.validated_snapshot()
        selected_attempt = fixture.store.read_attempt_context(AttemptId("work-a-1"))
        assert isinstance(selected_attempt, query_models.NonterminalAttemptContextFacts)
        blocked_review = fixture.call_advertised_tool(
            server.TRANSITION_TOOL,
            {
                "request": {
                    "project_root": str(fixture.project),
                    "work_root": str(fixture.work),
                    "role": "project",
                    "receipt": {
                        "action_id": {"kind": "block", "subject": "work-a-1"},
                        "subject_revision": selected_attempt.subject_revision,
                    },
                    "payload": {"unblocker": HOLD_UNBLOCKER},
                    "actor_task_id": "review-owner",
                    "actor_host_id": "local",
                }
            },
        )
        self.assertEqual("ACTION_NOT_AVAILABLE", blocked_review["code"], blocked_review)
        self.assertEqual(before_block, fixture.store.validated_snapshot())

        paused = self.transition_result(fixture, self.project_action(fixture, "pause:work-a-1"), pause_payload())
        self.assertEqual("committed", paused["status"], paused)
        self.assertEqual(
            ("paused", original_candidate, original_recorded_at),
            self._attempt_candidate_row(db, "work-a-1"),
        )

        # Status and overview report paused; Stop hook stays silent.
        reader = review_operations.AttemptStatusArtifactReader(durable, fixture.store)
        board = views.board_pages(fixture.work)
        status_item = queries.project_item_status(fixture.store, reader, WorkItemId("work-a"), now, board)
        assert isinstance(status_item, query_models.ItemStatus)
        self.assertEqual(
            ("paused", original_candidate), (status_item.state.value, status_item.attempts[0].candidate_revision)
        )
        overview = fixture.call_advertised_tool(
            server.OVERVIEW_TOOL,
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "max_items": 20,
                "continuation": None,
            },
        )
        overview_states = {
            self.json_object(entry)["item_id"]: self.json_object(entry)["state"]
            for entry in self.json_array(overview["items"])
        }
        self.assertEqual("paused", overview_states["work-a"])
        inspected = fixture.call_advertised_tool(
            server.ATTEMPT_INSPECT_TOOL,
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "attempt_id": "work-a-1",
                "reconciliation": None,
            },
        )
        self.assertEqual("paused", self.json_object(inspected["continuation"])["state"])
        self.assertIsNone(inspected["turn_continuation"])
        self.assertIsNone(
            stop_hook._attempt_stop_reason(
                "work-a",
                status_item.attempts[0].branch,
                original_candidate,
                fixture.project,
                status_item.attempts[0],
                hook_reminders.ReviewPhase.PENDING,
                None,
                True,
                False,
            )
        )

        self.run_cli(
            *fixture.common,
            "close",
            "work-c",
            "--outcome",
            "done",
            "--reason",
            "Prerequisite done.",
            "--task-id",
            "review-owner",
            "--host-id",
            "local",
        )
        resume_action = self.project_action(fixture, "resume:work-a")
        self.assertIn("to review", str(resume_action["label"]))
        listed_actions = fixture.call_advertised_tool(
            server.ACTIONS_TOOL,
            {
                "request": {
                    "role": "project",
                    "project_root": str(fixture.project),
                    "work_root": str(fixture.work),
                    "subject": {"kind": "attempt", "attempt_id": "work-a-1"},
                }
            },
        )
        self.assertNotIn(
            "rebind-attempt",
            {self.json_object(entry)["kind"] for entry in self.json_array(listed_actions["actions"])},
        )

        answers: JsonObject = {
            "schema": "pinboard-resolve-pause-decisions/v1",
            "brief_artifact_ref_id": None,
            "resolutions": [
                {"kind": "answer", "decision_id": "input-policy", "human_decision": "Reject."},
                {
                    "kind": "defer",
                    "decision_id": "queue-placement",
                    "human_decision": "Defer.",
                    "reopen_condition": "After input handling ships.",
                },
            ],
        }
        reloaded = SQLiteWorkStore(db).read_attempt_context(AttemptId("work-a-1"))
        assert isinstance(reloaded, query_models.NonterminalAttemptContextFacts)
        revised_answers = deepcopy(answers)
        revised_answers["brief_artifact_ref_id"] = int(reloaded.brief_artifact_ref_id) + 9999
        self.assertEqual(
            "TRANSITION_INPUT_INVALID", self.transition_result(fixture, resume_action, revised_answers)["code"]
        )

        resumed = self.transition_result(fixture, resume_action, answers)
        self.assertEqual("committed", resumed["status"], resumed)
        self.assertEqual(
            ("review", original_candidate, original_recorded_at),
            self._attempt_candidate_row(db, "work-a-1"),
        )
        resumed_status = queries.project_item_status(fixture.store, reader, WorkItemId("work-a"), now, board)
        assert isinstance(resumed_status, query_models.ItemStatus)
        self.assertEqual("review", resumed_status.state.value)
        self.assertIsNotNone(
            stop_hook._attempt_stop_reason(
                "work-a",
                resumed_status.attempts[0].branch,
                original_candidate,
                fixture.project,
                resumed_status.attempts[0],
                hook_reminders.ReviewPhase.PENDING,
                None,
                True,
                False,
            )
        )

    def _revise_item(
        self,
        fixture: CheckpointFixture,
        *,
        objective: str,
        dependencies: list[JsonValue] | None = None,
    ) -> None:
        snapshot = fixture.store.validated_snapshot()
        definitions = tuple(
            value for value in snapshot.lifecycle.definition_revisions if value.item_id == WorkItemId("work-a")
        )
        current = definitions[-1]
        definition_bytes = stored_state.stored_definition_bytes(current.definition)
        assert isinstance(definition_bytes, bytes)
        definition = self.json_object(json.loads(definition_bytes))
        definition["objective"] = objective
        if dependencies is not None:
            definition["dependencies"] = dependencies
        revised = self.transition_result(
            fixture,
            self.project_action(fixture, "revise-item:work-a"),
            {
                "schema": "pinboard-item-revision/v1",
                "expected_revision": current.revision,
                "expected_digest": current.digest,
                "source_task": "review-owner",
                "reason": objective,
                "definition": definition,
            },
        )
        self.assertEqual("committed", revised["status"], revised)

    def test_predecessor_pause_resolves_into_protected_review(self) -> None:
        for brief_version, pause_version, explicit_reference, stale in (
            ("v4", "v2", False, False),
            ("v4", "v3", True, True),
            ("v5", "v2", True, False),
            ("v5", "v3", False, True),
        ):
            with self.subTest(brief=brief_version, pause=pause_version, explicit=explicit_reference, stale=stale):
                self._assert_predecessor_review_resume(brief_version, pause_version, explicit_reference, stale)

    def _predecessor_review_fixture(self, brief_version: str) -> CheckpointFixture:
        def predecessor_bytes(brief: work_brief_models.WorkBrief) -> bytes:
            raw = self.json_object(msgspec.to_builtins(brief))
            raw["schema"] = f"pinboard-work-brief/{brief_version}"
            if brief_version == "v4":
                del raw["edit_boundaries"], raw["exclusions"]
                raw["non_goals"] = ["Old note"]
            return msgspec.json.encode(raw, order="sorted") + b"\n"

        with patch("tests.checkpoint_support.canonical_work_brief_bytes", side_effect=predecessor_bytes):
            return replace(
                self.checkpoint_fixture(review_condition="missing", candidate_form="current-head"),
                call_native_tool=call_advertised_tool,
            )

    def _assert_predecessor_review_resume(
        self, brief_version: str, pause_version: str, explicit_reference: bool, stale: bool
    ) -> None:
        fixture = self._predecessor_review_fixture(brief_version)
        self.run_json_cli(
            *fixture.common,
            "close",
            "work-c",
            "--outcome",
            "done",
            "--reason",
            "Prerequisite done.",
            "--task-id",
            "review-owner",
            "--host-id",
            "local",
        )
        _link_default_board(fixture)
        database_path = fixture.work / "state.sqlite3"
        attempt = AttemptId("work-a-1")

        def inspect() -> JsonObject:
            return fixture.call_advertised_tool(
                server.ATTEMPT_INSPECT_TOOL,
                {
                    "project_root": str(fixture.project),
                    "work_root": str(fixture.work),
                    "attempt_id": attempt,
                    "reconciliation": None,
                },
            )

        original = self.json_object(inspect()["accepted_brief"])
        original_path = fixture.work / str(original["selector"])
        original_bytes = original_path.read_bytes()
        original_candidate = self._attempt_candidate_row(database_path, attempt)
        replacement = self._publish_replacement_brief(fixture, 2)
        payload = pause_payload()
        payload["schema"] = f"pinboard-pause-decisions/{pause_version}"
        if pause_version == "v3":
            self.json_object(self.json_array(payload["decisions"])[0])["stop_kind"] = "review-loop-circuit-breaker"
        paused = self.transition_result(fixture, self.project_action(fixture, f"pause:{attempt}"), payload)
        self.assertEqual("committed", paused["status"], paused)
        held = self.json_object(inspect()["continuation"])
        self.assertEqual("resume", self.json_object(self.json_object(held["next_operation"])["action"])["action_kind"])
        self.assertIsNone(stop_hook.evaluate_stop(fixture.project, None, "Current candidate is held."))
        answers: JsonObject = {
            "schema": "pinboard-resolve-pause-decisions/v1",
            "brief_artifact_ref_id": original["artifact_ref_id"] if explicit_reference else None,
            "resolutions": [
                {"kind": "answer", "decision_id": "input-policy", "human_decision": "Reject."},
                {"kind": "answer", "decision_id": "queue-placement", "human_decision": "Back."},
            ],
        }
        before = fixture.store.validated_snapshot()
        resume_action = self.project_action(fixture, "resume:work-a")
        for invalid in (
            answers | {"brief_artifact_ref_id": replacement},
            answers | {"resolutions": self.json_array(answers["resolutions"])[:1]},
        ):
            refused = self.transition_result(fixture, resume_action, invalid)
            self.assertEqual("TRANSITION_INPUT_INVALID", refused["code"], refused)
            self.assertEqual(before, fixture.store.validated_snapshot())
        if stale:
            self._revise_item(fixture, objective="Approved intent changed while the predecessor review waited.")
        resumed = self.transition_result(fixture, self.project_action(fixture, "resume:work-a"), answers)
        self.assertEqual("committed", resumed["status"], resumed)
        reopened = SQLiteWorkStore(database_path)
        restored = reopened.read_attempt_context(attempt)
        assert isinstance(restored, query_models.NonterminalAttemptContextFacts) and restored.decision_batch is not None
        self.assertIsNotNone(restored.decision_batch.resolution)
        self.assertEqual(original_candidate, self._attempt_candidate_row(database_path, attempt))
        after = reopened.validated_snapshot()
        pause_receipt = next(
            receipt for receipt in before.transition_receipts if receipt.history_id == paused["history_id"]
        )
        self.assertEqual(payload["schema"], pause_receipt.input_schema)
        self.assertIn(pause_receipt, after.transition_receipts)
        self.assertEqual("pinboard-same-brief-resume/v1", after.transition_receipts[-1].input_schema)
        current = inspect()
        self.assertEqual(original, current["accepted_brief"])
        operation = self.json_object(self.json_object(current["continuation"])["next_operation"])
        expected = "rebind-attempt" if stale else "return-for-correction"
        self.assertEqual(expected, self.json_object(operation["action"])["action_kind"])
        self._assert_restored_review_upgrade(fixture, stale, replacement)
        self.assertEqual(original_bytes, original_path.read_bytes())

    def _assert_restored_review_upgrade(self, fixture: CheckpointFixture, stale: bool, replacement: int) -> None:
        reminder = stop_hook.evaluate_stop(fixture.project, None, "The review candidate is available.")
        assert reminder is not None
        self.assertIn(
            "stale-definition rebind-attempt" if stale else "return a protected candidate for correction", reminder
        )
        self.assertIsNone(stop_hook.evaluate_stop(fixture.project, None, "Which option should we use?"))
        attempt = fixture.brief.attempt_id
        if stale:
            replacement = self._publish_replacement_brief(fixture, 3)
        else:
            before = fixture.store.validated_snapshot()
            review = self.review_result(fixture, {"kind": "initial", "candidate_revision": fixture.candidate_revision})
            self.assertEqual("rejected", review["status"], review)
            self.assertIn("are read-only", str(review["message"]))
            self.assertEqual(before, fixture.store.validated_snapshot())
            returned = self.transition_result(
                fixture,
                self.project_action(fixture, f"return-for-correction:{attempt}"),
                {"reason": "Bind the current brief before fresh review."},
            )
            self.assertEqual("committed", returned["status"], returned)
        rebound = self.transition_result(
            fixture,
            self.project_action(fixture, f"rebind-attempt:{attempt}"),
            {
                "branch": fixture.brief.branch,
                "base_revision": fixture.brief.base_revision,
                "brief_artifact_ref_id": replacement,
            },
        )
        self.assertEqual("committed", rebound["status"], rebound)
        reloaded = SQLiteWorkStore(fixture.work / "state.sqlite3").read_attempt_context(AttemptId(attempt))
        assert isinstance(reloaded, query_models.NonterminalAttemptContextFacts)
        self.assertEqual(
            ("active", None, replacement),
            (reloaded.state.value, reloaded.candidate_revision, reloaded.brief_artifact_ref_id),
        )

    def _publish_replacement_brief(self, fixture: CheckpointFixture, revision: int) -> int:
        snapshot = fixture.store.validated_snapshot()
        definitions = tuple(
            value for value in snapshot.lifecycle.definition_revisions if value.item_id == WorkItemId("work-a")
        )
        current = definitions[-1]
        new_scope = msgspec.structs.replace(
            fixture.brief.accepted_scope, revision=current.revision, digest=current.digest
        )
        checkpoint = fixture.brief.checkpoint
        if isinstance(checkpoint, work_brief_models.CrossBoundaryCheckpoint):
            checkpoint = msgspec.structs.replace(
                checkpoint,
                contracts=tuple(
                    msgspec.structs.replace(
                        contract,
                        authorization_basis=msgspec.structs.replace(
                            contract.authorization_basis, scope_revision=current.revision
                        )
                        if isinstance(contract.authorization_basis, work_brief_models.AcceptedScopeAuthorization)
                        else contract.authorization_basis,
                    )
                    for contract in checkpoint.contracts
                ),
                verification=tuple(
                    msgspec.structs.replace(
                        record,
                        authorization_basis=msgspec.structs.replace(
                            record.authorization_basis, scope_revision=current.revision
                        )
                        if isinstance(record.authorization_basis, work_brief_models.AcceptedScopeAuthorization)
                        else record.authorization_basis,
                    )
                    for record in checkpoint.verification
                ),
            )
        brief = msgspec.structs.replace(
            fixture.brief,
            artifact_revision=revision,
            accepted_scope=new_scope,
            checkpoint=checkpoint,
            testing_strategy=f"Verify revised scope brief {revision}.",
        )
        published = fixture.call_advertised_tool(
            server.BRIEF_PUBLISH_TOOL,
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "brief": self.json_object(msgspec.json.decode(msgspec.json.encode(brief))),
            },
        )
        self.assertEqual("committed", published["status"], published)
        reference = self.json_object(published["reference"])["artifact_ref_id"]
        assert isinstance(reference, int)
        return reference

    def test_review_plain_pause_preserves_candidate_and_rejects_mismatched_complete(self) -> None:
        fixture = replace(self.checkpoint_fixture(), call_native_tool=call_advertised_tool)
        fixture = self.terminalize_brief(fixture)
        db = fixture.work / "state.sqlite3"
        state, original_candidate, original_recorded_at = self._attempt_candidate_row(db, "work-a-1")
        assert state == "review" and original_candidate is not None and original_recorded_at is not None
        now = datetime.now(UTC)
        plain_paused = self.transition_result(
            fixture,
            self.project_action(fixture, "pause:work-a-1"),
            {"reason": "Waiting on human decision.", "unblocker": HOLD_UNBLOCKER},
        )
        self.assertEqual("committed", plain_paused["status"], plain_paused)
        self.assertEqual(
            ("paused", original_candidate, original_recorded_at),
            self._attempt_candidate_row(db, "work-a-1"),
        )
        listed = fixture.call_advertised_tool(
            server.ACTIONS_TOOL,
            {
                "request": {
                    "role": "project",
                    "project_root": str(fixture.project),
                    "work_root": str(fixture.work),
                    "subject": {"kind": "attempt", "attempt_id": "work-a-1"},
                }
            },
        )
        self.assertNotIn("complete", {self.json_object(entry)["kind"] for entry in self.json_array(listed["actions"])})

        plain_reloaded = SQLiteWorkStore(db).read_attempt_context(AttemptId("work-a-1"))
        assert isinstance(plain_reloaded, query_models.NonterminalAttemptContextFacts)
        snapshot = SQLiteWorkStore(db).read_current_action_snapshot(now)
        complete_action = decision_models.CompleteAction(
            decision_models.MutationActionCapability(
                AttemptId("work-a-1"),
                "Complete work-a",
                plain_reloaded.subject_revision,
                decision_models.AuthorizationKind.PROJECT,
                None,
            )
        )
        paused_complete = decisions._complete(
            snapshot,
            decision_models.CoveredCompleteCommand(
                complete_action,
                work_models.CoveredCompleteInput(
                    "Human approved paused candidate.",
                    CandidateId(original_candidate),
                    "Evidence.",
                    TaskId("reviewer-1"),
                    "a" * 64,
                    "b" * 64,
                    (),
                    None,
                    None,
                ),
            ),
            now,
        )
        self.assertIsInstance(paused_complete, DecisionFailure)
        assert isinstance(paused_complete, DecisionFailure)
        self.assertEqual(DecisionFailureCode.ACTION_NOT_AVAILABLE, paused_complete.code)
        self.assertIn("resume it back to review first", paused_complete.message)

        # Resume back to review restores completion discovery.
        self.run_cli(
            *fixture.common,
            "close",
            "work-c",
            "--outcome",
            "done",
            "--reason",
            "Prerequisite done.",
            "--task-id",
            "review-owner",
            "--host-id",
            "local",
        )
        resumed = self.transition_result(fixture, self.project_action(fixture, "resume:work-a"), {})
        self.assertEqual("committed", resumed["status"], resumed)
        listed_review = fixture.call_advertised_tool(
            server.ACTIONS_TOOL,
            {
                "request": {
                    "role": "project",
                    "project_root": str(fixture.project),
                    "work_root": str(fixture.work),
                    "subject": {"kind": "attempt", "attempt_id": "work-a-1"},
                }
            },
        )
        self.assertIn(
            "complete", {self.json_object(entry)["kind"] for entry in self.json_array(listed_review["actions"])}
        )
        resumed_reloaded = SQLiteWorkStore(db).read_attempt_context(AttemptId("work-a-1"))
        assert isinstance(resumed_reloaded, query_models.NonterminalAttemptContextFacts)
        review_snapshot = SQLiteWorkStore(db).read_current_action_snapshot(now)
        review_complete_action = decision_models.CompleteAction(
            decision_models.MutationActionCapability(
                AttemptId("work-a-1"),
                "Complete work-a",
                resumed_reloaded.subject_revision,
                decision_models.AuthorizationKind.PROJECT,
                None,
            )
        )
        wrong_review_complete = decisions._complete(
            review_snapshot,
            decision_models.CoveredCompleteCommand(
                review_complete_action,
                work_models.CoveredCompleteInput(
                    "Human approved wrong candidate.",
                    CandidateId("0" * 40),
                    "Evidence.",
                    TaskId("reviewer-1"),
                    "a" * 64,
                    "b" * 64,
                    (),
                    None,
                    None,
                ),
            ),
            now,
        )
        self.assertIsInstance(wrong_review_complete, DecisionFailure)
        assert isinstance(wrong_review_complete, DecisionFailure)
        self.assertEqual(DecisionFailureCode.TRANSITION_INPUT_INVALID, wrong_review_complete.code)
        self.record_commissioned_review(fixture, original_candidate, "reviewer-one")
        attempt_root = fixture.work / "attempts" / "work-a-1"
        completed = self.transition_result(
            fixture,
            self.project_action(fixture, "complete:work-a-1"),
            {
                "schema": "pinboard-reviewed-completion/v3",
                "human_decision": "Complete after resuming back to review.",
                "candidate": original_candidate,
                "evidence": "Reviewed candidate completed cleanly after resume.",
                "reviewer_task_id": "reviewer-one",
                "result_sha256": hashlib.sha256((attempt_root / "result.md").read_bytes()).hexdigest(),
                "review_sha256": hashlib.sha256((attempt_root / "review.md").read_bytes()).hexdigest(),
                "packages": [],
            },
        )
        self.assertEqual("committed", completed["status"], completed)
        self.assertEqual(
            ("done", original_candidate, original_recorded_at), self._attempt_candidate_row(db, "work-a-1")
        )

    def test_paused_ready_review_verdict_and_validate_catches_snapshot_mismatch(self) -> None:
        fixture, db, original_candidate, _ = self._review_pause_setup()
        self.record_commissioned_review(fixture, original_candidate, "reviewer-one")
        paused = self.transition_result(fixture, self.project_action(fixture, "pause:work-a-1"), pause_payload())
        self.assertEqual("committed", paused["status"], paused)

        durable = file_io.resolve_durable_roots(fixture.project, fixture.work)
        reader = review_operations.AttemptStatusArtifactReader(durable, fixture.store)
        board = views.board_pages(fixture.work)
        status_item = queries.project_item_status(fixture.store, reader, WorkItemId("work-a"), datetime.now(UTC), board)
        assert isinstance(status_item, query_models.ItemStatus)
        self.assertEqual("paused", status_item.state.value)
        self.assertIsInstance(status_item.review_verdict, query_models.ReadyReviewVerdict)
        assert isinstance(status_item.review_verdict, query_models.ReadyReviewVerdict)
        self.assertEqual(original_candidate, status_item.review_verdict.candidate_revision)
        self.assertIsNone(status_item.merge_readiness)
        self.assertIsNone(
            stop_hook._attempt_stop_reason(
                "work-a",
                status_item.attempts[0].branch,
                original_candidate,
                fixture.project,
                status_item.attempts[0],
                status_item.review_verdict,
                status_item.merge_readiness,
                True,
                False,
            )
        )
        inspected = fixture.call_advertised_tool(
            server.ATTEMPT_INSPECT_TOOL,
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "attempt_id": "work-a-1",
                "reconciliation": None,
            },
        )
        self.assertEqual("paused", self.json_object(inspected["continuation"])["state"])
        self.assertIsNone(inspected["turn_continuation"])

        ok_rc, ok_out, ok_err = self.run_cli(*fixture.common, "validate", "--json")
        self.assertEqual(0, ok_rc, f"{ok_out}\n{ok_err}")

        # Corrupting candidate_revision on a paused attempt must fail validate and export.
        with closing(database.open_database(db, OpenMode.READ_WRITE)) as conn:
            conn.execute("UPDATE attempts SET candidate_revision = ? WHERE attempt_id = 'work-a-1'", ("f" * 40,))
            conn.commit()
        bad_rc, _, _ = self.run_cli(*fixture.common, "validate", "--json")
        self.assertNotEqual(0, bad_rc)
        export_rc, _, _ = self.run_cli(
            *fixture.common, "export", "--out", str(fixture.work / "bad-export.json"), "--json"
        )
        self.assertNotEqual(0, export_rc)

        # Restoring candidate_revision and removing the snapshot artifact must also fail validate and export.
        with closing(database.open_database(db, OpenMode.READ_WRITE)) as conn:
            conn.execute(
                "UPDATE attempts SET candidate_revision = ? WHERE attempt_id = 'work-a-1'", (original_candidate,)
            )
            row = conn.execute(
                "SELECT relative_path FROM artifact_refs WHERE artifact_key LIKE '%-candidate-snapshot-%' "
                "ORDER BY artifact_ref_id DESC LIMIT 1"
            ).fetchone()
            conn.commit()
        assert row is not None
        (fixture.work / str(row[0])).unlink()
        missing_rc, _, _ = self.run_cli(*fixture.common, "validate", "--json")
        self.assertNotEqual(0, missing_rc)
        missing_export_rc, _, _ = self.run_cli(
            *fixture.common, "export", "--out", str(fixture.work / "missing-export.json"), "--json"
        )
        self.assertNotEqual(0, missing_export_rc)

    def test_moved_target_after_protected_pause_uses_refresh_base_when_definition_is_current(self) -> None:
        fixture = replace(
            self.checkpoint_fixture(local=True, candidate_form="current-head"), call_native_tool=call_advertised_tool
        )
        self.run_cli(
            *fixture.common,
            "close",
            "work-c",
            "--outcome",
            "done",
            "--reason",
            "Done.",
            "--task-id",
            "review-owner",
            "--host-id",
            "local",
        )
        candidate = fixture.candidate_revision
        ready = self.record_commissioned_review(fixture, candidate, "reviewer-before-target-advance")
        prior_review_ref = _as_int(_as_dict(ready["candidate_review"])["artifact_ref_id"])
        paused = self.transition_result(
            fixture,
            self.project_action(fixture, "pause:work-a-1"),
            {"reason": "Wait for the operator's handling of local target movement.", "unblocker": HOLD_UNBLOCKER},
        )
        self.assertEqual("committed", paused["status"], paused)
        listed = self.actions_result(
            fixture, {"role": "project", "subject": {"kind": "attempt", "attempt_id": "work-a-1"}}
        )
        self.assertNotIn(
            "refresh-base", {self.json_object(entry)["kind"] for entry in self.json_array(listed["actions"])}
        )
        new_base, new_candidate = _advance_target_and_merge(
            fixture,
            base_revision=fixture.brief.base_revision,
            target_file="unrelated-target.txt",
            target_content="Task-independent change.\n",
        )
        _link_default_board(fixture)
        _git(fixture.project, "branch", "main", new_base)
        self.assertIsNone(stop_hook.evaluate_stop(fixture.project, None, "Current candidate is held."))
        resumed = self.transition_result(fixture, self.project_action(fixture, "resume:work-a"), {})
        self.assertEqual("committed", resumed["status"], resumed)
        self.assertEqual(
            ("review", candidate), self._attempt_candidate_row(fixture.work / "state.sqlite3", "work-a-1")[:2]
        )
        inspected = fixture.call_advertised_tool(
            server.ATTEMPT_INSPECT_TOOL,
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "attempt_id": "work-a-1",
                "reconciliation": {"relation": "target-stale", "target_revision": new_base},
            },
        )
        operation = self.json_object(self.json_object(inspected["continuation"])["next_operation"])
        self.assertEqual(("refresh-target", new_base), (operation["kind"], operation["target_revision"]))
        refreshed = _run_refresh_base(
            fixture, new_base_revision=new_base, candidate=new_candidate, prior_candidate_review_ref_id=prior_review_ref
        )
        self.assertEqual("committed", refreshed["status"], refreshed)
        self.assertEqual(
            ("review", new_candidate), self._attempt_candidate_row(fixture.work / "state.sqlite3", "work-a-1")[:2]
        )
        self.assertTrue(self.run_json_cli(*fixture.common, "validate")["valid"])

    def test_unprotected_paused_attempt_binds_moved_target_only_through_rebind(self) -> None:
        for rebind_first in (True, False):
            with self.subTest(rebind_first=rebind_first):
                self._assert_unprotected_moved_base_resume(rebind_first)

    def _assert_unprotected_moved_base_resume(self, rebind_first: bool) -> None:
        fixture = replace(self.active_fixture(), call_native_tool=call_advertised_tool)
        self.run_cli(
            *fixture.common,
            "close",
            "work-c",
            "--outcome",
            "done",
            "--reason",
            "Done.",
            "--task-id",
            "review-owner",
            "--host-id",
            "local",
        )
        paused = self.transition_result(fixture, self.project_action(fixture, "pause:work-a-1"), pause_payload())
        self.assertEqual("committed", paused["status"], paused)
        (fixture.project / "tracked.txt").write_text("Candidate changed before the pause.\n")
        self.commit_all(fixture.project, "Save active candidate")
        base, _ = _advance_target_and_merge(
            fixture,
            base_revision=fixture.brief.base_revision,
            target_file="unrelated-target.txt",
            target_content="Target content.\n",
        )
        brief = msgspec.structs.replace(fixture.brief, base_revision=base)
        reference = self._publish_replacement_brief(replace(fixture, brief=brief), 2)
        inspected = fixture.call_advertised_tool(
            server.ATTEMPT_INSPECT_TOOL,
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "attempt_id": "work-a-1",
                "reconciliation": {"relation": "target-stale", "target_revision": base},
            },
        )
        continuation = self.json_object(inspected["continuation"])
        operation = self.json_object(continuation["next_operation"])
        self.assertEqual("resume", self.json_object(operation["action"])["action_kind"])
        self.assertIn(fixture.brief.base_revision, str(operation["condition"]))
        self.assertIn("rebind-attempt", str(operation["condition"]))
        self.assertIn(
            "rebind-attempt",
            {self.json_object(value)["action_kind"] for value in self.json_array(continuation["legal_actions"])},
        )
        answers: JsonObject = {
            "schema": "pinboard-resolve-pause-decisions/v1",
            "brief_artifact_ref_id": None,
            "resolutions": [
                {"kind": "answer", "decision_id": "input-policy", "human_decision": "Reject."},
                {"kind": "answer", "decision_id": "queue-placement", "human_decision": "Back."},
            ],
        }
        store = SQLiteWorkStore(fixture.work / "state.sqlite3")
        before = store.validated_snapshot()
        resume_action = self.project_action(fixture, "resume:work-a")
        rejected = self.transition_result(fixture, resume_action, answers | {"brief_artifact_ref_id": reference})
        self.assertEqual("TRANSITION_INPUT_INVALID", rejected["code"], rejected)
        self.assertIn("base_revision", str(rejected["mismatches"]))
        self.assertEqual(before, store.validated_snapshot())
        if not rebind_first:
            resumed = self.transition_result(fixture, resume_action, answers)
            self.assertEqual("committed", resumed["status"], resumed)
            active = store.read_attempt_context(AttemptId("work-a-1"))
            assert isinstance(active, query_models.NonterminalAttemptContextFacts)
            self.assertEqual(("active", fixture.brief.base_revision), (active.state.value, active.base_revision))
        rebound = self.transition_result(
            fixture,
            self.project_action(fixture, "rebind-attempt:work-a-1"),
            {"branch": fixture.brief.branch, "base_revision": base, "brief_artifact_ref_id": reference},
        )
        self.assertEqual("committed", rebound["status"], rebound)
        reloaded = store.read_attempt_context(AttemptId("work-a-1"))
        assert isinstance(reloaded, query_models.NonterminalAttemptContextFacts) and reloaded.decision_batch is not None
        expected_state = "paused" if rebind_first else "active"
        self.assertEqual(
            (expected_state, base, None), (reloaded.state.value, reloaded.base_revision, reloaded.candidate_revision)
        )
        if rebind_first:
            self.assertIsNone(reloaded.decision_batch.resolution)
            resumed = self.transition_result(fixture, self.project_action(fixture, "resume:work-a"), answers)
            self.assertEqual("committed", resumed["status"], resumed)
        else:
            self.assertIsNotNone(reloaded.decision_batch.resolution)
        self.assertEqual(("active", None), self._attempt_candidate_row(fixture.work / "state.sqlite3", "work-a-1")[:2])
        self.assertTrue(self.run_json_cli(*fixture.common, "validate")["valid"])

    def test_stale_paused_review_resumes_and_rebinds_after_local_target_movement(self) -> None:
        # Path 1: REVIEW -> pause -> revise + local target advance -> same-brief resume -> rebind.
        fixture_rev = replace(
            self.checkpoint_fixture(candidate_form="current-head"), call_native_tool=call_advertised_tool
        )
        db_rev = fixture_rev.work / "state.sqlite3"
        _, candidate_rev, _ = self._attempt_candidate_row(db_rev, "work-a-1")
        assert candidate_rev is not None
        self.record_commissioned_review(fixture_rev, candidate_rev, "reviewer-before-pause")
        _link_default_board(fixture_rev)
        payload = pause_payload()
        payload["schema"] = "pinboard-pause-decisions/v3"
        self.json_object(self.json_array(payload["decisions"])[0])["stop_kind"] = "review-loop-circuit-breaker"
        paused = self.transition_result(fixture_rev, self.project_action(fixture_rev, "pause:work-a-1"), payload)
        self.assertEqual("committed", paused["status"], paused)
        self.run_cli(
            *fixture_rev.common,
            "close",
            "work-c",
            "--outcome",
            "done",
            "--reason",
            "Done.",
            "--task-id",
            "review-owner",
            "--host-id",
            "local",
        )
        self._revise_item(fixture_rev, objective="Redesigned objective while protected review waits.")
        _git(fixture_rev.project, "checkout", "-B", "main", fixture_rev.brief.base_revision)
        (fixture_rev.project / "target-only.txt").write_text("New local target content.\n")
        moved_target = self.commit_all(fixture_rev.project, "Advance local target")
        _git(fixture_rev.project, "checkout", fixture_rev.brief.branch)
        self.assertIsNone(stop_hook.evaluate_stop(fixture_rev.project, None, "Current candidate is held."))
        resumed = self.transition_result(
            fixture_rev,
            self.project_action(fixture_rev, "resume:work-a"),
            {
                "schema": "pinboard-resolve-pause-decisions/v1",
                "brief_artifact_ref_id": None,
                "resolutions": [
                    {"kind": "answer", "decision_id": "input-policy", "human_decision": "Redesign."},
                    {
                        "kind": "defer",
                        "decision_id": "queue-placement",
                        "human_decision": "Defer.",
                        "reopen_condition": "After redesign.",
                    },
                ],
            },
        )
        self.assertEqual("committed", resumed["status"], resumed)
        resumed_context = SQLiteWorkStore(db_rev).read_attempt_context(AttemptId("work-a-1"))
        assert isinstance(resumed_context, query_models.NonterminalAttemptContextFacts)
        assert resumed_context.decision_batch is not None
        self.assertEqual(candidate_rev, resumed_context.candidate_revision)
        self.assertIsNotNone(resumed_context.decision_batch.resolution)
        inspected = fixture_rev.call_advertised_tool(
            server.ATTEMPT_INSPECT_TOOL,
            {
                "project_root": str(fixture_rev.project),
                "work_root": str(fixture_rev.work),
                "attempt_id": "work-a-1",
                "reconciliation": {"relation": "target-stale", "target_revision": moved_target},
            },
        )
        continuation = self.json_object(inspected["continuation"])
        action = self.json_object(self.json_object(continuation["next_operation"])["action"])
        self.assertEqual("rebind-attempt", action["action_kind"])
        self.assertNotIn(
            "refresh-base",
            {self.json_object(value)["action_kind"] for value in self.json_array(continuation["legal_actions"])},
        )
        reminder = stop_hook.evaluate_stop(fixture_rev.project, None, "The review candidate is available.")
        assert reminder is not None
        self.assertIn("stale-definition rebind-attempt", reminder)
        self.assertNotIn("refresh-base", reminder)
        status = fixture_rev.call_advertised_tool(
            server.ITEM_STATUS_TOOL,
            {
                "request": {
                    "operation": "item",
                    "item_id": "work-a",
                    "project_root": str(fixture_rev.project),
                    "work_root": str(fixture_rev.work),
                }
            },
        )
        self.assertEqual(candidate_rev, self.json_object(status["review_verdict"])["candidate_revision"])
        self.assertIsNone(status["merge_readiness"])
        _git(fixture_rev.project, "merge", "--no-edit", "main")
        new_brief = msgspec.structs.replace(fixture_rev.brief, base_revision=moved_target)
        ref_rev = self._publish_replacement_brief(replace(fixture_rev, brief=new_brief), 2)
        rebound_rev = self.transition_result(
            fixture_rev,
            self.project_action(fixture_rev, "rebind-attempt:work-a-1"),
            {
                "branch": fixture_rev.brief.branch,
                "base_revision": moved_target,
                "brief_artifact_ref_id": ref_rev,
            },
        )
        self.assertEqual("committed", rebound_rev["status"], rebound_rev)
        self.assertEqual(("active", None, None), self._attempt_candidate_row(db_rev, "work-a-1"))

    def test_stale_definition_rebind_from_review_and_paused_clears_protected_candidate(self) -> None:
        # Path 2a: unresolved decision_batch refuses stale-definition rebind-attempt while PAUSED.
        fixture_batch, _, _, _ = self._review_pause_setup()
        self.assertEqual(
            "committed",
            self.transition_result(
                fixture_batch, self.project_action(fixture_batch, "pause:work-a-1"), pause_payload()
            )["status"],
        )
        self._revise_item(fixture_batch, objective="Revised while decision batch is still unresolved.")
        listed_batch = fixture_batch.call_advertised_tool(
            server.ACTIONS_TOOL,
            {
                "request": {
                    "role": "project",
                    "project_root": str(fixture_batch.project),
                    "work_root": str(fixture_batch.work),
                    "subject": {"kind": "attempt", "attempt_id": "work-a-1"},
                }
            },
        )
        self.assertNotIn(
            "rebind-attempt", {self.json_object(entry)["kind"] for entry in self.json_array(listed_batch["actions"])}
        )
        batch_ctx = fixture_batch.store.read_attempt_context(AttemptId("work-a-1"))
        assert isinstance(batch_ctx, query_models.NonterminalAttemptContextFacts)
        ref_batch = self._publish_replacement_brief(fixture_batch, 2)
        rejected_batch = fixture_batch.call_advertised_tool(
            server.TRANSITION_TOOL,
            {
                "request": {
                    "project_root": str(fixture_batch.project),
                    "work_root": str(fixture_batch.work),
                    "role": "project",
                    "receipt": {
                        "action_id": {"kind": "rebind-attempt", "subject": "work-a-1"},
                        "subject_revision": batch_ctx.subject_revision,
                    },
                    "payload": {
                        "branch": fixture_batch.brief.branch,
                        "base_revision": fixture_batch.brief.base_revision,
                        "brief_artifact_ref_id": ref_batch,
                    },
                    "actor_task_id": "review-owner",
                    "actor_host_id": "local",
                }
            },
        )
        self.assertEqual("rejected", rejected_batch["status"], rejected_batch)
        self.assertEqual("ACTION_NOT_AVAILABLE", rejected_batch["code"], rejected_batch)

        # Path 2b: plain PAUSE + revise-item adding unsatisfied dependency -> rebind-attempt stays PAUSED and clears candidate.
        fixture_paused, db_paused, _, _ = self._review_pause_setup()
        plain_paused = self.transition_result(
            fixture_paused,
            self.project_action(fixture_paused, "pause:work-a-1"),
            {"reason": "Descope pending dependency.", "unblocker": HOLD_UNBLOCKER},
        )
        self.assertEqual("committed", plain_paused["status"], plain_paused)
        self._revise_item(
            fixture_paused,
            objective="Revised with unsatisfied dependency while paused.",
            dependencies=["work-c"],
        )
        ref_paused = self._publish_replacement_brief(fixture_paused, 2)
        rebound_paused = self.transition_result(
            fixture_paused,
            self.project_action(fixture_paused, "rebind-attempt:work-a-1"),
            {
                "branch": fixture_paused.brief.branch,
                "base_revision": fixture_paused.brief.base_revision,
                "brief_artifact_ref_id": ref_paused,
            },
        )
        self.assertEqual("committed", rebound_paused["status"], rebound_paused)
        self.assertEqual(("paused", None, None), self._attempt_candidate_row(db_paused, "work-a-1"))
        with closing(sqlite3.connect(db_paused)) as conn:
            item_state = conn.execute("SELECT state FROM work_items WHERE item_id = 'work-a'").fetchone()
            unblocker = conn.execute(
                "SELECT unblocker_json FROM work_item_unblockers WHERE item_id = 'work-a'"
            ).fetchone()
        assert item_state is not None and unblocker is not None
        self.assertEqual("paused", item_state[0])
        self.assertIsNotNone(unblocker[0])

        # Path 3: REVIEW + stale definition + unresolved planned replacement reports replacement, not definition change.
        fixture_rep, _, _, _ = self._review_pause_setup()
        self._revise_item(fixture_rep, objective="Revised with unresolved planned replacement.")
        replacement_recorded = self.transition_result(
            fixture_rep,
            self.project_action(fixture_rep, "record-replacement:work-a"),
            {
                "schema": "pinboard-planned-replacement/v1",
                "expected_relation_revision": 0,
                "replacement_item": "work-b",
                "replacement_cost": "One owner.",
                "status": "current",
                "recorded_by": "review-owner",
            },
        )
        self.assertEqual("committed", replacement_recorded["status"], replacement_recorded)
        refused_rep = fixture_rep.call_advertised_tool(
            server.ACTIONS_TOOL,
            {
                "request": {
                    "role": "project",
                    "project_root": str(fixture_rep.project),
                    "work_root": str(fixture_rep.work),
                    "action_id": {"kind": "rebind-attempt", "subject": "work-a-1"},
                }
            },
        )
        self.assertEqual("rejected", refused_rep["status"], refused_rep)
        self.assertIn("unresolved planned replacement by 'work-b'", str(refused_rep["message"]))
        self.assertNotIn("item definition changed", str(refused_rep["message"]))
        self.assertNotIn("return-for-correction", str(refused_rep["message"]))

    def test_attempt_inspect_steers_stale_definition_review_to_rebind(self) -> None:
        # Unreviewed stale-definition REVIEW steers directly to rebind-attempt (not return-for-correction).
        fixture_unrev, _, _, _ = self._review_pause_setup()
        self._revise_item(fixture_unrev, objective="Revised objective while unreviewed in review.")
        inspected_unrev = fixture_unrev.call_advertised_tool(
            server.ATTEMPT_INSPECT_TOOL,
            {
                "project_root": str(fixture_unrev.project),
                "work_root": str(fixture_unrev.work),
                "attempt_id": "work-a-1",
                "reconciliation": None,
            },
        )
        next_unrev = self.json_object(self.json_object(inspected_unrev["continuation"])["next_operation"])
        self.assertEqual("action", next_unrev["kind"], next_unrev)
        self.assertEqual(
            "rebind-attempt",
            self.json_object(next_unrev["action"])["action_kind"],
            next_unrev,
        )

        # Ready-reviewed stale-definition REVIEW also steers to rebind-attempt (not reconcile-repository).
        fixture_ready, _, candidate_ready, _ = self._review_pause_setup()
        self.record_commissioned_review(fixture_ready, candidate_ready, "reviewer-one")
        self._revise_item(fixture_ready, objective="Revised objective after ready review.")
        inspected_ready = fixture_ready.call_advertised_tool(
            server.ATTEMPT_INSPECT_TOOL,
            {
                "project_root": str(fixture_ready.project),
                "work_root": str(fixture_ready.work),
                "attempt_id": "work-a-1",
                "reconciliation": None,
            },
        )
        next_ready = self.json_object(self.json_object(inspected_ready["continuation"])["next_operation"])
        self.assertEqual("action", next_ready["kind"], next_ready)
        self.assertEqual(
            "rebind-attempt",
            self.json_object(next_ready["action"])["action_kind"],
            next_ready,
        )

        # When RebindAttemptAction is absent (unresolved planned replacement), fall back to return-for-correction.
        fixture_rep, _, _, _ = self._review_pause_setup()
        self._revise_item(fixture_rep, objective="Revised objective with unresolved replacement.")
        replacement_recorded = self.transition_result(
            fixture_rep,
            self.project_action(fixture_rep, "record-replacement:work-a"),
            {
                "schema": "pinboard-planned-replacement/v1",
                "expected_relation_revision": 0,
                "replacement_item": "work-b",
                "replacement_cost": "One owner.",
                "status": "current",
                "recorded_by": "review-owner",
            },
        )
        self.assertEqual("committed", replacement_recorded["status"], replacement_recorded)
        inspected_rep = fixture_rep.call_advertised_tool(
            server.ATTEMPT_INSPECT_TOOL,
            {
                "project_root": str(fixture_rep.project),
                "work_root": str(fixture_rep.work),
                "attempt_id": "work-a-1",
                "reconciliation": None,
            },
        )
        next_rep = self.json_object(self.json_object(inspected_rep["continuation"])["next_operation"])
        self.assertEqual("action", next_rep["kind"], next_rep)
        self.assertEqual(
            "return-for-correction",
            self.json_object(next_rep["action"])["action_kind"],
            next_rep,
        )
