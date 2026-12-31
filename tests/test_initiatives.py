"""Installed initiative facts, independent assessment context, and selected offline roadmap behavior."""

import re
import sqlite3
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import chdir
from dataclasses import replace
from datetime import timedelta
from html import escape
from pathlib import Path
from threading import Barrier, Event
from unittest.mock import patch

import msgspec

from pinboard.adapters import generated_views
from pinboard.adapters.files import initiative_history, map_page
from pinboard.adapters.files.errors import FileIOError, FileIOErrorCode
from pinboard.adapters.files.models import AffectedViews
from pinboard.adapters.sqlite import hotspot_map as sqlite_map
from pinboard.adapters.sqlite import initiatives as initiative_storage
from pinboard.adapters.sqlite import store as sqlite_store
from pinboard.adapters.sqlite.errors import StorageError, StorageErrorCode
from pinboard.adapters.sqlite.lifecycle import move_item_state_count
from pinboard.adapters.sqlite.models import OpenMode
from pinboard.adapters.sqlite.queue import compact_queue
from pinboard.adapters.sqlite.store import SQLiteWorkStore
from pinboard.application import (
    authority_operations,
    hotspot_map,
    initiative_records,
    project_export,
    roadmap,
    stored_state,
)
from pinboard.application import initiatives as initiative_application
from pinboard.application.hotspot_map import AggregateViewScope
from pinboard.cli import work_views
from pinboard.domain import initiatives
from pinboard.domain.identifiers import HostId, LeaseId, TaskId, WorkItemId
from pinboard.mcp import server as mcp_server
from tests.checkpoint_support import CheckpointFixture, CheckpointPackageSupport
from tests.domain_support import expect_success
from tests.native_support import call_advertised_tool
from tests.sqlite_support import (
    inspect_project_export_state,
    inspect_state,
)
from tests.support import SQLITE_NOW, JsonObject, JsonValue, work_root_durable
from tests.test_proposals import proposal


class InitiativeTest(CheckpointPackageSupport):
    def operation(self, fixture: CheckpointFixture, operation: str, fields: JsonObject) -> JsonObject:
        return call_advertised_tool(
            mcp_server.INITIATIVE_TOOL,
            {
                "request": {
                    "project_root": str(fixture.project),
                    "work_root": str(fixture.work),
                    "operation": operation,
                    **fields,
                }
            },
        )

    def mutate(self, fixture: CheckpointFixture, operation: str, fields: JsonObject) -> JsonObject:
        return self.operation(
            fixture,
            operation,
            {
                "initiative_id": "workflow",
                "human": "Project owner",
                "date": "2026-10-16",
                "reason": "Make the observed workflow easier",
                "actor_task_id": "initiative-test",
                "actor_host_id": "local",
                **fields,
            },
        )

    def create(self, fixture: CheckpointFixture) -> JsonObject:
        result = self.mutate(
            fixture,
            "create",
            {
                "title": "A reliable workflow",
                "goal": "Finish the observed workflow",
                "rationale": "Connect existing work to its purpose",
                "success_signal": "The owner observes a complete workflow",
                "project_references": ["docs/vision.md"],
            },
        )
        self.assertEqual("committed", result["status"], result)
        return result

    def read(self, fixture: CheckpointFixture) -> initiatives.Initiative:
        value = SQLiteWorkStore(fixture.work / "state.sqlite3").read_initiative(initiatives.InitiativeId("workflow"))
        assert value is not None
        return value

    def revise(self, fixture: CheckpointFixture, definition: initiatives.Definition) -> None:
        result = self.mutate(
            fixture,
            "revise",
            {
                "expected_revision": self.read(fixture).subject_revision,
                "title": definition.title,
                "goal": definition.goal,
                "rationale": definition.rationale,
                "success_signal": definition.success_signal,
                "project_references": list[JsonValue](definition.project_references),
            },
        )
        self.assertEqual("committed", result["status"], result)

    def test_membership_decision_and_assessment_survive_application_reload_and_export(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        code, stdout, stderr = self.run_cli(*fixture.common, "views", "rebuild")
        self.assertEqual(0, code, stdout + stderr)
        self.create(fixture)
        operations: tuple[tuple[str, JsonObject], ...] = (
            ("member-add", {"item_id": "work-a"}),
            (
                "decision",
                {"decision": "Retain the observed target", "supporting_links": ["https://example.com/evidence"]},
            ),
            ("assess", {"evaluation_context": 1, "judgment": "met", "supporting_links": ["session.txt"]}),
            ("member-remove", {"item_id": "work-a"}),
            ("member-add", {"item_id": "work-a"}),
        )
        map_path = fixture.work / "views" / "map.html"
        for operation, fields in operations:
            before = (map_path.read_bytes(), map_path.stat().st_ino, map_path.stat().st_mtime_ns)
            with patch.object(sqlite_map, "read", wraps=sqlite_map.read) as map_reads:
                result = self.mutate(
                    fixture, operation, {"expected_revision": self.read(fixture).subject_revision, **fields}
                )
                self.assertEqual("committed", result["status"], result)
                if operation in ("decision", "assess"):
                    map_reads.assert_not_called()
                    self.assertEqual(
                        before, (map_path.read_bytes(), map_path.stat().st_ino, map_path.stat().st_mtime_ns)
                    )
                else:
                    map_reads.assert_called_once()
                    self.assertNotEqual(before[0], map_path.read_bytes())
        value = self.read(fixture)
        self.assertEqual(6, value.subject_revision)
        self.assertEqual((1, 2), tuple(member.episode for member in value.memberships))
        self.assertIsNotNone(value.memberships[0].removed)
        self.assertIsNone(value.memberships[1].removed)
        self.assertEqual("Retain the observed target", value.decisions[0].decision)
        self.assertEqual(initiatives.Judgment.MET, value.assessments[0].judgment)
        self.assertEqual("2026-10-16", value.assessments[0].provenance.reason.date.isoformat())
        self.assertEqual("Project owner", value.assessments[0].provenance.reason.human)
        self.assertEqual("initiative-test", value.assessments[0].provenance.task_id)
        snapshot = inspect_state(fixture.store)
        self.assertEqual((value,), snapshot.initiatives)
        exported = inspect_project_export_state(fixture.store)
        self.assertEqual((value,), exported.initiatives)
        code, output, error = self.run_cli(*fixture.common, "export", "--json")
        self.assertEqual(0, code, error)
        package = msgspec.json.decode(output, type=project_export.ProjectExportV13)
        self.assertEqual((initiative_records.initiative_record(value),), package.initiatives)
        result = self.operation(fixture, "read", {"initiative_id": "workflow"})
        self.assertEqual("ok", result["status"], result)
        projected = self.operation(fixture, "roadmap", {})
        self.assertEqual("ok", projected["status"], projected)
        self.assertEqual({"delivered": 0, "unfinished": 4, "cancelled": 0, "superseded": 0}, projected["totals"])
        self.assertEqual(value.assessments[0].judgment, self.read(fixture).assessments[0].judgment)
        self.assertEqual((0, "OK WORK_STATE_VALID\n", ""), self.run_cli(*fixture.common, "validate"))

    def test_overview_cursor_keeps_order_across_page_placement_changes(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        request: JsonObject = {
            "project_root": str(fixture.project),
            "work_root": str(fixture.work),
            "max_items": 2,
            "continuation": None,
        }
        first = call_advertised_tool("pinboard_overview", request)
        self.create(fixture)
        fields: JsonObject = {
            "initiative_id": "observations",
            "title": "Collect workflow observations",
            "goal": "Understand tool usage",
            "rationale": "Link observations to work",
            "success_signal": "The project has verified usage examples",
            "project_references": ["docs/vision.md"],
        }
        created = self.mutate(fixture, "create", fields)
        self.assertEqual("committed", created["status"], created)
        for initiative in ("observations", "workflow"):
            added = self.mutate(
                fixture,
                "member-add",
                {
                    "item_id": "work-c",
                    "initiative_id": initiative,
                    "expected_revision": 1,
                },
            )
            self.assertEqual("committed", added["status"], added)
        marked = self.operation(
            fixture,
            "mark-off-roadmap",
            {
                "item_id": "zz-proposal-a",
                "expected_disposition_revision": 0,
                "human": "Project owner",
                "date": "2026-10-18",
                "reason": "Discuss separately from the workflow",
                "actor_task_id": "initiative-test",
                "actor_host_id": "local",
            },
        )
        self.assertEqual("committed", marked["status"], marked)
        next_page = call_advertised_tool("pinboard_overview", request | {"continuation": first["continuation"]})
        self.assertEqual(first["queue_revision"], next_page["queue_revision"])
        self.assertNotEqual(first["revision"], next_page["revision"])
        self.assertEqual(0, first["initiative_count"])
        self.assertEqual(2, next_page["initiative_count"])
        self.assertEqual(1, next_page["off_roadmap_count"])
        rows = [self.json_object(value) for value in self.json_array(next_page["items"])]
        self.assertEqual(["work-c", "zz-proposal-a"], [row["item_id"] for row in rows])
        self.assertEqual({"kind": "initiative", "initiative_ids": ["observations", "workflow"]}, rows[0]["placement"])
        self.assertEqual({"kind": "off-roadmap"}, rows[1]["placement"])
        self.assertEqual(
            {"kind": "unassigned"},
            self.json_object(self.json_array(first["items"])[0])["placement"],
        )

    def test_explicit_creation_intents_and_off_roadmap_lifecycle_reload_atomically(self) -> None:  # noqa: PLR0915 - one end-to-end disposition lifecycle
        fixture = self.checkpoint_fixture(local=True)
        self.create(fixture)
        initial_queue = fixture.store.read_overview_page(0, 1).queue_revision

        assigned = proposal()
        assigned["proposal_id"] = "assigned-proposal"
        assigned["membership_intent"] = {
            "kind": "initiative",
            "initiative_id": "workflow",
            "expected_revision": 1,
            "attribution": {"human": "Project owner", "date": "2026-10-16", "reason": "Deliver the workflow"},
        }
        created = call_advertised_tool(
            mcp_server.PROPOSAL_CREATE_TOOL,
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "proposal": assigned,
                "actor_task_id": "initiative-test",
                "actor_host_id": "local",
            },
        )
        self.assertEqual("committed", created["status"], created)
        self.assertEqual(
            initial_queue + 1, SQLiteWorkStore(fixture.work / "state.sqlite3").read_overview_page(0, 1).queue_revision
        )

        off_roadmap = proposal()
        off_roadmap["proposal_id"] = "off-roadmap-proposal"
        off_roadmap["membership_intent"] = {
            "kind": "off-roadmap",
            "attribution": {"human": "Project owner", "date": "2026-10-17", "reason": "Keep outside initiatives"},
        }
        created_off_roadmap = call_advertised_tool(
            mcp_server.PROPOSAL_CREATE_TOOL,
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "proposal": off_roadmap,
                "actor_task_id": "initiative-test",
                "actor_host_id": "local",
            },
        )
        self.assertEqual("committed", created_off_roadmap["status"], created_off_roadmap)
        self.assertEqual(
            initial_queue + 2, SQLiteWorkStore(fixture.work / "state.sqlite3").read_overview_page(0, 1).queue_revision
        )

        reloaded = inspect_state(SQLiteWorkStore(fixture.work / "state.sqlite3"))
        workflow = reloaded.initiatives[0]
        self.assertEqual(
            (WorkItemId("assigned-proposal"),),
            tuple(member.item_id for member in workflow.memberships if member.removed is None),
        )
        episode = next(
            value for value in reloaded.off_roadmap_episodes if value.item_id == WorkItemId("off-roadmap-proposal")
        )
        self.assertIsNone(episode.closed)
        self.assertEqual("Project owner", episode.opened.reason.human)
        self.assertEqual("Keep outside initiatives", episode.opened.reason.reason)

        no_initiatives = proposal()
        no_initiatives["proposal_id"] = "stale-no-initiatives"
        before = reloaded
        rejected = call_advertised_tool(
            mcp_server.PROPOSAL_CREATE_TOOL,
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "proposal": no_initiatives,
                "actor_task_id": "initiative-test",
                "actor_host_id": "local",
            },
        )
        self.assertEqual("PROPOSAL_INVALID", rejected["code"], rejected)
        self.assertEqual(before, inspect_state(fixture.store))

        cleared = self.operation(
            fixture,
            "clear-off-roadmap",
            {
                "item_id": "off-roadmap-proposal",
                "expected_disposition_revision": episode.opened.project_revision,
                "expected_episode": episode.episode,
                "human": "Project owner",
                "date": "2026-10-18",
                "reason": "Return to ordinary planning",
                "actor_task_id": "initiative-test",
                "actor_host_id": "local",
            },
        )
        self.assertEqual("committed", cleared["status"], cleared)
        after_clear = inspect_state(SQLiteWorkStore(fixture.work / "state.sqlite3"))
        closed = next(
            value for value in after_clear.off_roadmap_episodes if value.item_id == WorkItemId("off-roadmap-proposal")
        )
        self.assertIsNotNone(closed.closed)
        roadmap_result = self.operation(fixture, "roadmap", {})
        self.assertIn("off-roadmap-proposal", self.json_array(roadmap_result["unassigned"]))
        self.assertIn("off-roadmap-proposal", str(roadmap_result["off_roadmap"]))
        self.assertIn("closed", str(roadmap_result["off_roadmap"]))

        marked = self.operation(
            fixture,
            "mark-off-roadmap",
            {
                "item_id": "work-a",
                "expected_disposition_revision": 0,
                "human": "Project owner",
                "date": "2026-10-18",
                "reason": "Defer from the roadmap",
                "actor_task_id": "initiative-test",
                "actor_host_id": "local",
            },
        )
        self.assertEqual("committed", marked["status"], marked)
        active_roadmap = self.operation(fixture, "roadmap", {})
        self.assertEqual("pinboard-roadmap-result/v2", active_roadmap["schema"])
        self.assertNotIn("wave", str(active_roadmap).lower())
        roadmap_items = {
            self.json_object(item)["item_id"]: self.json_object(item)
            for item in self.json_array(active_roadmap["items"])
        }
        self.assertIn("work-a", roadmap_items)
        self.assertEqual({"kind": "in-progress", "preparing": False}, roadmap_items["work-a"]["status"])
        self.assertIn("work-a", str(active_roadmap["off_roadmap"]))
        added = self.mutate(
            fixture,
            "member-add",
            {"expected_revision": self.read(fixture).subject_revision, "item_id": "work-a"},
        )
        self.assertEqual("committed", added["status"], added)
        after_add = inspect_state(SQLiteWorkStore(fixture.work / "state.sqlite3"))
        work_a_episode = next(
            value for value in after_add.off_roadmap_episodes if value.item_id == WorkItemId("work-a")
        )
        self.assertIsNotNone(work_a_episode.closed)
        assert work_a_episode.closed is not None
        conflict = self.operation(
            fixture,
            "mark-off-roadmap",
            {
                "item_id": "work-a",
                "expected_disposition_revision": work_a_episode.closed.project_revision,
                "human": "Project owner",
                "date": "2026-10-18",
                "reason": "Invalid conflict",
                "actor_task_id": "initiative-test",
                "actor_host_id": "local",
            },
        )
        self.assertEqual("ROADMAP_DISPOSITION_CONFLICT", conflict["code"], conflict)

        removed = self.mutate(
            fixture,
            "member-remove",
            {"expected_revision": self.read(fixture).subject_revision, "item_id": "work-a"},
        )
        self.assertEqual("committed", removed["status"], removed)
        final = inspect_state(SQLiteWorkStore(fixture.work / "state.sqlite3"))
        self.assertFalse(
            any(value.item_id == WorkItemId("work-a") and value.closed is None for value in final.off_roadmap_episodes)
        )
        exported = inspect_project_export_state(fixture.store)
        self.assertEqual(final.off_roadmap_episodes, exported.off_roadmap_episodes)

        before_rollback = inspect_state(fixture.store)
        original_persist = initiative_storage.persist_disposition

        def persist_then_fail(
            connection: sqlite3.Connection,
            change: initiatives.DispositionChange,
            provenance: initiatives.Provenance,
        ) -> int:
            original_persist(connection, change, provenance)
            raise RuntimeError("injected off-roadmap persistence failure")

        with (
            patch.object(initiative_storage, "persist_disposition", persist_then_fail),
            self.assertRaisesRegex(RuntimeError, "injected off-roadmap persistence failure"),
        ):
            initiative_application.change_disposition(
                fixture.store,
                initiatives.MarkOffRoadmap(0, WorkItemId("work-b")),
                initiatives.HumanReason("Project owner", SQLITE_NOW.date(), "Test atomic rollback"),
                TaskId("initiative-test"),
                HostId("local"),
                SQLITE_NOW,
            )
        self.assertEqual(before_rollback, inspect_state(fixture.store))

    def test_board_without_initiatives_requires_exact_no_initiatives_intent(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        before = inspect_state(fixture.store)
        intents: tuple[tuple[str, JsonObject], ...] = (
            (
                "initiative",
                {
                    "kind": "initiative",
                    "initiative_id": "missing",
                    "expected_revision": 1,
                    "attribution": {
                        "human": "Project owner",
                        "date": "2026-10-16",
                        "reason": "Assign the work",
                    },
                },
            ),
            (
                "off-roadmap",
                {
                    "kind": "off-roadmap",
                    "attribution": {
                        "human": "Project owner",
                        "date": "2026-10-16",
                        "reason": "Keep outside initiatives",
                    },
                },
            ),
        )
        for name, intent in intents:
            with self.subTest(intent=name):
                value = proposal()
                value["proposal_id"] = f"invalid-{name}"
                value["membership_intent"] = intent
                rejected = call_advertised_tool(
                    mcp_server.PROPOSAL_CREATE_TOOL,
                    {
                        "project_root": str(fixture.project),
                        "work_root": str(fixture.work),
                        "proposal": value,
                        "actor_task_id": "initiative-test",
                        "actor_host_id": "local",
                    },
                )
                self.assertEqual("PROPOSAL_INVALID", rejected["code"], rejected)
                self.assertEqual("unchanged", rejected["effect"])
                self.assertEqual("correct-input", rejected["retry"])
                message = rejected["message"]
                assert isinstance(message, str)
                self.assertIn("exact no-initiatives intent", message)
                self.assertEqual(before, inspect_state(fixture.store))

        accepted = proposal()
        accepted["proposal_id"] = "valid-no-initiatives"
        committed = call_advertised_tool(
            mcp_server.PROPOSAL_CREATE_TOOL,
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "proposal": accepted,
                "actor_task_id": "initiative-test",
                "actor_host_id": "local",
            },
        )
        self.assertEqual("committed", committed["status"], committed)

    def test_relative_project_root_references_use_resolved_checkout_for_create_and_revise(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        nested = fixture.project / "docs"
        nested.mkdir()
        url = "HTTPS://example.test/plan?q=board&phase=two"
        disallowed = "javascript:alert(1)"
        for operation, reference, revision in (("create", "docs/vision.md", None), ("revise", "docs/plan:phase.md", 1)):
            with self.subTest(operation=operation), chdir(nested):
                fields: JsonObject = {
                    "project_root": ".",
                    "title": "Workflow",
                    "goal": "Goal",
                    "rationale": "Reason",
                    "success_signal": "Signal",
                    "project_references": [reference, url, disallowed],
                }
                if revision is not None:
                    fields["expected_revision"] = revision
                result = self.mutate(fixture, operation, fields)
                self.assertEqual("committed", result["status"], result)
                targets = (str(fixture.project / reference), url)
                self.assertEqual((*targets, disallowed), self.read(fixture).revisions[-1].definition.project_references)
                page = (fixture.work / "views" / "board.html").read_text()
                for target in targets:
                    self.assertIn(f'<a href="{escape(target, quote=True)}">{escape(target)}</a>', page)
                self.assertNotIn(f'href="{disallowed}"', page)

    def test_goal_signal_changes_and_reversions_create_new_context_while_metadata_preserves_it(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        self.create(fixture)
        original = self.read(fixture).revisions[-1].definition
        assessed = self.mutate(
            fixture,
            "assess",
            {"expected_revision": 1, "evaluation_context": 1, "judgment": "not-met", "supporting_links": []},
        )
        self.assertEqual("committed", assessed["status"], assessed)
        self.revise(fixture, replace(original, title="Renamed workflow", rationale="More context"))
        self.assertEqual(1, self.read(fixture).revisions[-1].evaluation_context)
        for expected_context, definition in enumerate(
            (
                replace(original, goal="A different goal"),
                original,
                replace(original, success_signal="A different signal"),
                original,
            ),
            start=2,
        ):
            self.revise(fixture, definition)
            value = self.read(fixture)
            self.assertEqual(expected_context, value.revisions[-1].evaluation_context)
            self.assertFalse(any(assessment.evaluation_context == expected_context for assessment in value.assessments))
            self.assertEqual(original.goal, value.assessments[0].evaluated_goal)
            self.assertEqual(original.success_signal, value.assessments[0].evaluated_signal)
        before = inspect_state(fixture.store)
        refused = self.mutate(
            fixture,
            "assess",
            {
                "expected_revision": self.read(fixture).subject_revision,
                "evaluation_context": 1,
                "judgment": "met",
                "supporting_links": [],
            },
        )
        self.assertEqual("ASSESSMENT_CONTEXT_STALE", refused["code"], refused)
        self.assertEqual(before, inspect_state(fixture.store))
        page = (fixture.work / "views" / "board.html").read_text()
        self.assertIn("Not assessed", page)
        self.assertIn(original.success_signal, page)

    def test_unchanged_refusals_strict_decode_and_failed_transaction(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        before = inspect_state(fixture.store)
        self.assertEqual("rejected", self.operation(fixture, "read", {"initiative_id": "absent"})["status"])
        self.assertEqual(
            "rejected", self.mutate(fixture, "member-add", {"expected_revision": 1, "item_id": "work-a"})["status"]
        )
        self.assertEqual("rejected", self.operation(fixture, "roadmap", {"extra": True})["status"])
        self.assertEqual(before, inspect_state(fixture.store))
        self.create(fixture)
        refusals: tuple[tuple[str, JsonObject, str], ...] = (
            (
                "create",
                {
                    "title": "Duplicate",
                    "goal": "Goal",
                    "rationale": "Why",
                    "success_signal": "Signal",
                    "project_references": [],
                },
                "INITIATIVE_EXISTS",
            ),
            ("member-add", {"expected_revision": 99, "item_id": "work-a"}, "INITIATIVE_STALE"),
            ("member-add", {"expected_revision": 1, "item_id": "absent"}, "ITEM_NOT_FOUND"),
            ("member-remove", {"expected_revision": 1, "item_id": "work-a"}, "MEMBERSHIP_ABSENT"),
        )
        for operation, fields, code in refusals:
            before = inspect_state(fixture.store)
            result = self.mutate(fixture, operation, fields)
            self.assertEqual(code, result["code"], result)
            self.assertEqual(before, inspect_state(fixture.store))
        before = inspect_state(fixture.store)
        original_persist = initiative_storage.persist

        def fail_after_effect(
            connection: sqlite3.Connection,
            initiative_id: initiatives.InitiativeId,
            change: initiatives.Change,
            accepted: initiatives.Accepted,
            provenance: initiatives.Provenance,
        ) -> int:
            original_persist(connection, initiative_id, change, accepted, provenance)
            raise RuntimeError("injected transaction failure")

        with (
            patch("pinboard.adapters.sqlite.initiatives.persist", side_effect=fail_after_effect),
            self.assertRaisesRegex(RuntimeError, "injected transaction failure"),
            fixture.store.write() as transaction,
        ):
            provenance = initiatives.Provenance(
                initiatives.HumanReason("Owner", SQLITE_NOW.date(), "Reason"),
                TaskId("test-task"),
                HostId("test-host"),
                SQLITE_NOW,
                transaction.read_mutation_allocation().project_revision + 1,
            )
            transaction.commit_initiative(
                initiatives.InitiativeId("workflow"),
                initiatives.AddMember(1, WorkItemId("work-a")),
                initiatives.Accepted(2, 1),
                provenance,
            )
        self.assertEqual(before, inspect_state(fixture.store))
        result = self.mutate(fixture, "member-add", {"expected_revision": 1, "item_id": "work-a"})
        self.assertEqual("committed", result["status"], result)
        duplicate = self.mutate(fixture, "member-add", {"expected_revision": 2, "item_id": "work-a"})
        self.assertEqual("MEMBERSHIP_EXISTS", duplicate["code"], duplicate)

    def test_refresh_warning_preserves_committed_facts_and_explicit_rebuild_repairs(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        with patch(
            "pinboard.adapters.files.views.atomic_replace",
            side_effect=FileIOError(FileIOErrorCode.FILE_PUBLISH_FAILED, "board.html unavailable"),
        ):
            result = self.mutate(
                fixture,
                "create",
                {
                    "title": "Workflow",
                    "goal": "Goal",
                    "rationale": "Reason",
                    "success_signal": "Signal",
                    "project_references": [],
                },
            )
        self.assertEqual("committed-with-warning", result["status"], result)
        self.assertEqual("do-not-retry", result["retry"])
        self.assertEqual(1, self.read(fixture).subject_revision)
        repaired = work_views.rebuild(work_root_durable(fixture.work), fixture.store, SQLITE_NOW)
        self.assertIsNone(repaired.warning)
        self.assertIn("Workflow", (fixture.work / "views" / "board.html").read_text())

    def test_projection_read_failure_after_commit_reports_rebuild_without_fabricated_revision(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        with patch.object(
            SQLiteWorkStore,
            "read_generated_view_snapshot",
            side_effect=StorageError(StorageErrorCode.IO_ERROR, "projection read unavailable"),
        ):
            result = self.mutate(
                fixture,
                "create",
                {
                    "title": "Workflow",
                    "goal": "Goal",
                    "rationale": "Reason",
                    "success_signal": "Signal",
                    "project_references": [],
                },
            )
        self.assertEqual("committed-with-warning", result["status"], result)
        self.assertEqual("do-not-retry", result["retry"])
        self.assertEqual(1, self.read(fixture).subject_revision)
        self.assertIn(str(fixture.work), str(result["warning"]))
        self.assertIsNone(work_views.rebuild(work_root_durable(fixture.work), fixture.store, SQLITE_NOW).warning)

    def test_full_validation_and_export_reject_damaged_evaluation_context(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        self.create(fixture)
        with fixture.store.write() as transaction:
            transaction.connection.execute(
                "UPDATE initiative_contexts SET goal = 'another goal' WHERE initiative_id = 'workflow'"
            )
        for read in (
            lambda store=fixture.store: inspect_state(store),
            lambda store=fixture.store: inspect_project_export_state(store),
        ):
            with self.assertRaises(StorageError) as damaged:
                read()
            self.assertEqual(StorageErrorCode.INVALID_STATE, damaged.exception.code)

    def test_full_validation_and_export_reject_conflicting_decision_and_assessment_commit_revisions(self) -> None:
        cases: tuple[tuple[str, JsonObject, JsonObject, str], ...] = (
            (
                "decision",
                {"decision": "Keep the target", "supporting_links": []},
                {"decision": "Revise the target", "supporting_links": []},
                "UPDATE initiative_decisions SET project_revision = 999999999 WHERE project_revision = ?",
            ),
            (
                "assess",
                {"evaluation_context": 1, "judgment": "met", "supporting_links": []},
                {"evaluation_context": 1, "judgment": "not-met", "supporting_links": []},
                "UPDATE initiative_assessments SET project_revision = 999999999 WHERE project_revision = ?",
            ),
        )
        for operation, first, second, damage in cases:
            with self.subTest(operation=operation):
                fixture = self.checkpoint_fixture(local=True)
                self.create(fixture)
                result = self.mutate(fixture, operation, {"expected_revision": 1, **first})
                self.assertEqual("committed", result["status"], result)
                first_revision = inspect_state(fixture.store).lifecycle.project.revision
                result = self.mutate(fixture, operation, {"expected_revision": 2, **second})
                self.assertEqual("committed", result["status"], result)
                with fixture.store.write() as transaction:
                    transaction.connection.execute(damage, (first_revision,))
                for read in (
                    lambda store=fixture.store: inspect_state(store),
                    lambda store=fixture.store: inspect_project_export_state(store),
                ):
                    with self.assertRaises(StorageError) as damaged:
                        read()
                    self.assertEqual(StorageErrorCode.INVALID_STATE, damaged.exception.code)
                    self.assertIn("workflow", str(damaged.exception))

    def test_full_validation_rejects_definition_revision_outside_subject_history(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        self.create(fixture)
        with fixture.store.write() as transaction:
            transaction.connection.execute(
                "UPDATE initiative_revisions SET revision = 999 WHERE initiative_id = 'workflow'"
            )
        with self.assertRaises(StorageError):
            inspect_state(fixture.store)

    def test_malformed_link_remains_safe_text_without_losing_committed_assessment(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        self.create(fixture)
        result = self.mutate(
            fixture,
            "assess",
            {"expected_revision": 1, "evaluation_context": 1, "judgment": "met", "supporting_links": ["http://["]},
        )
        self.assertEqual("committed", result["status"], result)
        self.assertIn("http://[", (fixture.work / "views" / "board.html").read_text())
        self.assertEqual(("http://[",), self.read(fixture).assessments[0].supporting_links)

    def test_offline_text_escaping_complete_history_and_selected_archive_scope(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        hostile = '</script><img src=x onerror="alert(1)"> & café'
        self.mutate(
            fixture,
            "create",
            {
                "title": hostile,
                "goal": hostile,
                "rationale": hostile,
                "success_signal": hostile,
                "project_references": ["javascript:alert(1)"],
            },
        )
        self.mutate(fixture, "member-add", {"expected_revision": 1, "item_id": "work-a"})
        self.mutate(fixture, "member-remove", {"expected_revision": 2, "item_id": "work-a", "reason": hostile})
        projection = fixture.store.read_roadmap(SQLITE_NOW)
        html = (fixture.work / "views" / "board.html").read_bytes()
        self.assertNotIn(b"<img", html)
        self.assertNotIn(b'href="javascript:', html)
        self.assertIn(b"&lt;img", html)
        self.assertIn(b"removed:", html)
        self.assertNotIn(b"<script src=", html)
        self.assertIn(b"width=device-width", html)
        with patch("pinboard.adapters.files.views.datetime"):
            self.assertEqual(
                initiative_history.render(projection), initiative_history.render(fixture.store.read_roadmap(SQLITE_NOW))
            )
        with fixture.store.write() as transaction:
            transaction.connection.executemany(
                "INSERT INTO work_items VALUES (?, 'done', NULL, NULL, 'unrelated archive', NULL, NULL, 0, ?, ?, NULL)",
                (
                    (f"unrelated-archive-{index}", SQLITE_NOW.isoformat(), SQLITE_NOW.isoformat())
                    for index in range(1000)
                ),
            )
        self.assertEqual(projection, fixture.store.read_roadmap(SQLITE_NOW))
        self.assertNotIn(b"unrelated-archive", initiative_history.render(fixture.store.read_roadmap(SQLITE_NOW)))

    def test_shared_terminal_member_removal_and_readdition_use_single_item_identity(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        self.create(fixture)
        self.mutate(
            fixture,
            "create",
            {
                "initiative_id": "controls",
                "title": "Controls",
                "goal": "Control targets",
                "rationale": "Shared discovery",
                "success_signal": "Observed controls",
                "project_references": [],
            },
        )
        for initiative_id in ("workflow", "controls"):
            result = self.mutate(
                fixture, "member-add", {"initiative_id": initiative_id, "expected_revision": 1, "item_id": "work-a"}
            )
            self.assertEqual("committed", result["status"], result)
        # Simulate the existing item's successful terminal disposition; initiative writes never own it.
        removed_position = next(
            item.queue_position
            for item in inspect_state(fixture.store).lifecycle.work_items
            if item.item_id == "work-a"
        )
        assert removed_position is not None
        with fixture.store.write() as transaction:
            connection = transaction.connection
            connection.execute(
                "UPDATE work_items SET state = 'done', outcome_evidence = 'successful fixture completion', queue_position = NULL WHERE item_id = 'work-a'"
            )
            connection.execute("UPDATE attempts SET state = 'done' WHERE attempt_id = 'work-a-1'")
            self.assertIsNone(compact_queue(connection, removed_position))
            move_item_state_count(
                connection, stored_state.StoredWorkItemState.REVIEW, stored_state.StoredWorkItemState.DONE
            )
        value = SQLiteWorkStore(fixture.work / "state.sqlite3").read_roadmap(SQLITE_NOW)
        self.assertEqual(1, value.totals.delivered)
        self.assertEqual((), next(item.dependencies for item in value.facts.items if item.item_id == "work-a"))
        self.assertEqual(value, roadmap.from_state(inspect_state(fixture.store), SQLITE_NOW))
        code, output, error = self.run_cli(*fixture.common, "views", "rebuild")
        self.assertEqual(0, code, (output, error))
        page = (fixture.work / "views" / "board.html").read_text()
        delivered = re.findall(r"<summary>Delivered \(1\)</summary><ul>(.*?)</ul>", page)
        self.assertEqual(2, len(delivered))
        title = next(item.title for item in value.facts.items if item.item_id == "work-a")
        for entries in delivered:
            self.assertEqual(1, entries.count("</li>"))
            self.assertIn('href="items/work-a.md">work-a</a>', entries)
            self.assertIn("Shared across initiatives", entries)
            self.assertIn(escape(title), entries)
        code, output, error = self.run_cli(*fixture.common, "validate", "--json")
        self.assertEqual(0, code, (output, error))
        self.assertTrue(all(not initiative.assessments for initiative in value.facts.initiatives))
        self.assertEqual(
            "committed", self.mutate(fixture, "member-remove", {"expected_revision": 2, "item_id": "work-a"})["status"]
        )
        self.assertEqual(1, fixture.store.read_roadmap(SQLITE_NOW).totals.delivered)
        self.assertEqual(
            "committed", self.mutate(fixture, "member-add", {"expected_revision": 3, "item_id": "work-a"})["status"]
        )
        self.assertEqual(1, fixture.store.read_roadmap(SQLITE_NOW).totals.delivered)
        self.assertEqual(
            "committed", self.mutate(fixture, "member-add", {"expected_revision": 4, "item_id": "work-b"})["status"]
        )
        reloaded = fixture.store.read_roadmap(SQLITE_NOW)
        self.assertEqual((1, 1), (reloaded.totals.delivered, reloaded.totals.superseded))
        self.assertEqual(3, len(self.read(fixture).memberships))
        self.assertIsNotNone(self.read(fixture).memberships[0].removed)

    def test_live_summary_projects_current_initiatives_and_live_placements(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        self.create(fixture)
        empty = self.mutate(
            fixture,
            "create",
            {
                "initiative_id": "empty",
                "title": "No live members",
                "goal": "Preserve the goal",
                "rationale": "Future planning",
                "success_signal": "A later signal",
                "project_references": [],
            },
        )
        self.assertEqual("committed", empty["status"], empty)
        for expected, operation, item in (
            (1, "member-add", "work-c"),
            (2, "member-remove", "work-c"),
            (3, "member-add", "work-b"),
            (4, "member-add", "intake-work"),
        ):
            changed = self.mutate(fixture, operation, {"expected_revision": expected, "item_id": item})
            self.assertEqual("committed", changed["status"], changed)
        removed = next(member.removed for member in self.read(fixture).memberships if member.item_id == "work-c")
        assert removed is not None
        off_roadmap = self.operation(
            fixture,
            "mark-off-roadmap",
            {
                "item_id": "work-c",
                "expected_disposition_revision": removed.project_revision,
                "human": "Owner",
                "reason": "Independent work",
                "date": "2026-10-16",
                "actor_task_id": "initiative-test",
                "actor_host_id": "local",
            },
        )
        self.assertEqual("committed", off_roadmap["status"], off_roadmap)
        with patch.object(initiative_storage, "read_roadmap", side_effect=AssertionError("read full history")):
            live = self.operation(fixture, "live-summary", {})
        summaries = [self.json_object(value) for value in self.json_array(live["initiatives"])]
        self.assertEqual(1, self.read(fixture).revisions[-1].revision)
        self.assertEqual(
            [
                {
                    "initiative_id": "empty",
                    "revision": 1,
                    "title": "No live members",
                    "goal": "Preserve the goal",
                    "success_signal": "A later signal",
                    "live_member_ids": [],
                },
                {
                    "initiative_id": "workflow",
                    "revision": 5,
                    "title": "A reliable workflow",
                    "goal": "Finish the observed workflow",
                    "success_signal": "The owner observes a complete workflow",
                    "live_member_ids": ["intake-work"],
                },
            ],
            summaries,
        )
        self.assertEqual(["work-c"], live["off_roadmap"])
        self.assertEqual(["work-a", "zz-proposal-a"], live["unassigned"])
        full = self.operation(fixture, "roadmap", {})
        workflow = self.json_object(self.json_array(full["initiatives"])[1])
        self.assertEqual(3, len(self.json_array(workflow["memberships"])))
        self.assertIn("work-b", [self.json_object(row)["item_id"] for row in self.json_array(full["items"])])
        for placement, expected in (
            ("initiative", ["intake-work"]),
            ("unassigned", ["work-a", "zz-proposal-a"]),
            ("off-roadmap", ["work-c"]),
        ):
            query = call_advertised_tool(
                mcp_server.QUERY_TOOL,
                {
                    "request": {
                        "project_root": str(fixture.project),
                        "work_root": str(fixture.work),
                        "placement": placement,
                    }
                },
            )
            self.assertEqual(expected, [self.json_object(row)["item_id"] for row in self.json_array(query["items"])])
        rebound = self.mutate(
            fixture, "member-add", {"expected_revision": summaries[1]["revision"], "item_id": "work-c"}
        )
        self.assertEqual("committed", rebound["status"], rebound)

    def test_concurrent_stale_initiative_changes_reject_without_partial_effect(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        self.create(fixture)
        barrier = Barrier(2)

        def add(item_id: str) -> int | initiatives.Rejected:
            barrier.wait(5)
            return initiative_application.change(
                SQLiteWorkStore(fixture.work / "state.sqlite3"),
                initiatives.InitiativeId("workflow"),
                initiatives.AddMember(1, WorkItemId(item_id)),
                initiatives.HumanReason("Owner", SQLITE_NOW.date(), "Shared discovery"),
                TaskId(item_id),
                HostId("local"),
                SQLITE_NOW,
            )

        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(add, item_id) for item_id in ("work-a", "work-c")]
            results = [future.result(timeout=10) for future in futures]
        self.assertEqual(1, sum(isinstance(result, int) for result in results))
        self.assertEqual(
            [initiatives.RejectionCode.INITIATIVE_STALE],
            [result.code for result in results if isinstance(result, initiatives.Rejected)],
        )
        value = self.read(fixture)
        self.assertEqual((2, 1), (value.subject_revision, len(value.memberships)))
        self.assertEqual((value,), inspect_state(fixture.store).initiatives)

    def test_older_refresh_cannot_overwrite_newer_snapshot(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        self.create(fixture)
        self.mutate(fixture, "member-add", {"expected_revision": 1, "item_id": "work-a"})
        initiative = self.read(fixture)
        definition = replace(initiative.revisions[-1].definition, title="A revised workflow")
        old_revision = fixture.store.read_roadmap(SQLITE_NOW).facts.project_revision
        snapshot_read, release, second_started = Event(), Event(), Event()
        real_render = map_page.render

        def render(facts: hotspot_map.Facts, value: roadmap.Projection, live: Mapping[WorkItemId, str]) -> bytes:
            if value.facts.project_revision == old_revision:
                snapshot_read.set()
                if not release.wait(10):
                    raise AssertionError("Old refresh was never released")
            return real_render(facts, value, live)

        def refresh(second: bool) -> None:
            if second:
                second_started.set()
            result = generated_views.refresh(
                work_root_durable(fixture.work),
                fixture.store,
                AffectedViews((), (), (), AggregateViewScope.BOARD_AND_MAP, frozenset()),
                SQLITE_NOW,
            )
            self.assertIsNone(result.warning)

        with (
            patch("pinboard.adapters.files.map_page.render", side_effect=render),
            ThreadPoolExecutor(max_workers=2) as executor,
        ):
            first = executor.submit(refresh, False)
            try:
                self.assertTrue(snapshot_read.wait(10))
                changed = initiative_application.change(
                    fixture.store,
                    initiatives.InitiativeId("workflow"),
                    initiatives.Revise(initiative.subject_revision, definition),
                    initiatives.HumanReason("Owner", SQLITE_NOW.date(), "Observed evidence"),
                    TaskId("test"),
                    HostId("local"),
                    SQLITE_NOW,
                )
                self.assertIsInstance(changed, int)
                second = executor.submit(refresh, True)
                self.assertTrue(second_started.wait(10))
            finally:
                release.set()
            first.result(timeout=10)
            second.result(timeout=10)
        page = (fixture.work / "views" / "board.html").read_text()
        self.assertIn(definition.title, page)
        map_html = (fixture.work / "views" / "map.html").read_text()
        self.assertIn(definition.title, map_html)
        self.assertNotIn(initiative.revisions[-1].definition.title, map_html)

    def test_roadmap_queries_are_batched_and_use_selected_indexes(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        self.create(fixture)
        self.mutate(fixture, "member-add", {"expected_revision": 1, "item_id": "work-a"})
        statements: list[str] = []
        real_open = sqlite_store.open_database

        def opened(path: Path, mode: OpenMode) -> sqlite3.Connection:
            connection = real_open(path, mode)
            connection.set_trace_callback(statements.append)
            return connection

        with patch("pinboard.adapters.sqlite.store.open_database", side_effect=opened):
            fixture.store.read_roadmap(SQLITE_NOW)
        baseline = len(statements)
        with fixture.store.write() as transaction:
            connection = transaction.connection
            connection.executemany(
                "INSERT INTO work_items VALUES (?, 'done', NULL, NULL, 'unrelated archive', NULL, NULL, 0, ?, ?, NULL)",
                ((f"query-archive-{index}", SQLITE_NOW.isoformat(), SQLITE_NOW.isoformat()) for index in range(1000)),
            )
            plan = connection.execute(
                "EXPLAIN QUERY PLAN SELECT item_id FROM initiative_memberships WHERE initiative_id = ? AND removed_json IS NULL",
                ("workflow",),
            ).fetchall()
            self.assertTrue(any("initiative_active_member" in str(tuple(row)) for row in plan))
        statements.clear()
        with patch("pinboard.adapters.sqlite.store.open_database", side_effect=opened):
            value = fixture.store.read_roadmap(SQLITE_NOW)
        self.assertEqual(baseline, len(statements))
        self.assertFalse(any(item.item_id.startswith("query-archive-") for item in value.facts.items))
        self.assertLess(baseline, 25)

    def test_roadmap_preparing_matches_from_state_across_preparation_lease_states_and_keeps_mcp_schema(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        self.create(fixture)
        self.mutate(fixture, "member-add", {"expected_revision": 1, "item_id": "work-c"})
        item_id = WorkItemId("work-c")
        acquired_at = SQLITE_NOW
        expires_at = acquired_at + timedelta(minutes=30)

        def item_preparing(projection: roadmap.Projection) -> bool:
            return next(item.preparing for item in projection.facts.items if item.item_id == item_id)

        # Absent lease.
        live = fixture.store.read_roadmap(acquired_at)
        self.assertEqual(roadmap.from_state(inspect_state(fixture.store), acquired_at), live)
        self.assertFalse(item_preparing(live))

        # Active non-expired lease.
        started = expect_success(
            authority_operations.start_preparation_authority(
                fixture.store,
                work_item_id=item_id,
                task_id=TaskId("prep-task"),
                host_id=HostId("local"),
                lease_id=LeaseId("prep-lease-roadmap-1"),
                acquired_at=acquired_at,
                expires_at=expires_at,
            )
        )
        active_now = acquired_at + timedelta(minutes=5)
        live = fixture.store.read_roadmap(active_now)
        self.assertEqual(roadmap.from_state(inspect_state(fixture.store), active_now), live)
        self.assertTrue(item_preparing(live))
        self.assertEqual(roadmap.InProgress(True), live.statuses[item_id])
        history_html = initiative_history.render(live)
        self.assertNotIn(b'href="items/work-c.md"', history_html)
        self.assertNotIn(b"wave", history_html.lower())

        # MCP roadmap operation succeeds and uses pinboard-roadmap-result/v2 without waves.
        mcp_roadmap = self.operation(fixture, "roadmap", {})
        self.assertEqual("ok", mcp_roadmap["status"])
        self.assertEqual("pinboard-roadmap-result/v2", mcp_roadmap["schema"])
        self.assertNotIn("wave", str(mcp_roadmap).lower())
        mcp_items = self.json_array(mcp_roadmap["items"])
        mcp_work_c = next(
            self.json_object(entry) for entry in mcp_items if self.json_object(entry)["item_id"] == "work-c"
        )
        self.assertNotIn("preparing", mcp_work_c)
        self.assertNotIn("placement", mcp_work_c)
        self.assertIn("status", mcp_work_c)

        # Expired lease (at and after expires_at).
        for expired_now in (expires_at, expires_at + timedelta(seconds=1)):
            live = fixture.store.read_roadmap(expired_now)
            self.assertEqual(roadmap.from_state(inspect_state(fixture.store), expired_now), live)
            self.assertFalse(item_preparing(live))

        # Released lease.
        expect_success(
            authority_operations.release_preparation_authority(
                fixture.store,
                work_item_id=item_id,
                lease_id=started.authority.lease_id,
                generation=started.authority.generation,
                released_at=acquired_at + timedelta(minutes=10),
            )
        )
        live = fixture.store.read_roadmap(acquired_at + timedelta(minutes=11))
        self.assertEqual(roadmap.from_state(inspect_state(fixture.store), acquired_at + timedelta(minutes=11)), live)
        self.assertFalse(item_preparing(live))

        # Revoked lease.
        second = expect_success(
            authority_operations.start_preparation_authority(
                fixture.store,
                work_item_id=item_id,
                task_id=TaskId("prep-task-2"),
                host_id=HostId("local"),
                lease_id=LeaseId("prep-lease-roadmap-2"),
                acquired_at=acquired_at + timedelta(minutes=12),
                expires_at=acquired_at + timedelta(minutes=42),
            )
        )
        expect_success(
            authority_operations.revoke_preparation_authority(
                fixture.store,
                work_item_id=item_id,
                lease_id=second.authority.lease_id,
                generation=second.authority.generation,
                revoked_at=acquired_at + timedelta(minutes=13),
                actor_task_id=TaskId("coordinator"),
                actor_host_id=HostId("local"),
            )
        )
        live = fixture.store.read_roadmap(acquired_at + timedelta(minutes=14))
        self.assertEqual(roadmap.from_state(inspect_state(fixture.store), acquired_at + timedelta(minutes=14)), live)
        self.assertFalse(item_preparing(live))
