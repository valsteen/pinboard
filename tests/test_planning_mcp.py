"""Installed planning query envelopes and indexed SQLite scope."""

import asyncio
import sqlite3
import sys
import tempfile
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import msgspec
from mcp import Client, ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.server.mcpserver import MCPServer
from mcp.types import Implementation

from pinboard.adapters.files.file_io import resolve_durable_roots
from pinboard.adapters.sqlite import planning as storage
from pinboard.adapters.sqlite.database import initialize_database
from pinboard.adapters.sqlite.store import SQLiteWorkStore
from pinboard.application import planning
from pinboard.domain import work_models
from pinboard.domain.history import work_item_definition_digest
from pinboard.domain.identifiers import CheckpointId, WorkItemId
from pinboard.mcp import host_profiles, query_contracts
from pinboard.mcp.tool_names import INITIATIVE_TOOL, ORDER_TOOL, QUERY_TOOL
from tests.checkpoint_support import CheckpointPackageSupport
from tests.native_support import IsolationReason, call_advertised_tool, native_tools
from tests.sqlite_support import (
    inspect_state,
)
from tests.support import (
    SQLITE_NOW,
    JsonObject,
    JsonValue,
    complete_sqlite_state,
    initialize_store,
    with_definition_dependencies,
)


class PlanningQueryTest(CheckpointPackageSupport):
    def board(self, extra: int, *, crowded: bool = False) -> tuple[JsonObject, SQLiteWorkStore]:
        project = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (project / ".git" / "objects").mkdir(parents=True)
        (project / ".git" / "refs").mkdir()
        (project / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        roots = resolve_durable_roots(project, project / "planning")
        initialize_database(roots, SQLITE_NOW)
        store = SQLiteWorkStore(roots.database_path)
        state = complete_sqlite_state()
        work = WorkItemId("work-c")
        prerequisite = work_models.CheckpointDependency(work, CheckpointId("plan-cut"))
        original = next(row for row in state.lifecycle.work_items if row.item_id == work)
        original_revision = next(row for row in state.lifecycle.definition_revisions if row.item_id == work)
        dependent = next(
            row for row in state.lifecycle.definition_revisions if row.item_id == WorkItemId("zz-proposal-a")
        )
        assert isinstance(original_revision.definition, work_models.WorkItemDefinition)
        assert isinstance(dependent.definition, work_models.WorkItemDefinition)
        depend_definition = replace(dependent.definition, dependencies=(prerequisite,))
        depend_digest = work_item_definition_digest(depend_definition)
        assert isinstance(depend_digest, str)
        route = original_revision.definition.route_facts
        assert route is not None
        current_definition = replace(
            original_revision.definition,
            title="Straße planning",
            objective="Find ObjectiveNeedle",
            effect="Show EffectNeedle",
            unlock="Provide UnlockNeedle",
            scope=("ScopeNeedle and 100% complete",),
            checkpoints=(CheckpointId("plan-cut"),),
            route_facts=replace(route, declares_checkpoints=True),
        )
        current_digest = work_item_definition_digest(current_definition)
        assert isinstance(current_digest, str), current_digest
        current_revision = replace(
            original_revision,
            revision=2,
            before_digest=original_revision.digest,
            digest=current_digest,
            after_digest=current_digest,
            definition=current_definition,
        )
        filler = '漢😀"\\' * 100
        extra_definition = replace(current_definition, title=filler, objective=filler, effect=filler, unlock=filler)
        extra_digest = work_item_definition_digest(extra_definition)
        assert isinstance(extra_digest, str), extra_digest
        extra_ids = tuple(WorkItemId(f"extra-{index:03}") for index in range(extra))
        seeded = replace(
            state,
            lifecycle=replace(
                state.lifecycle,
                work_items=(
                    *(
                        replace(row, notes="NotesNeedle") if row.item_id == work else row
                        for row in state.lifecycle.work_items
                    ),
                    *(
                        replace(original, item_id=item_id, queue_position=5 + index)
                        for index, item_id in enumerate(extra_ids)
                    ),
                ),
                definition_revisions=(
                    *(
                        replace(row, definition=depend_definition, digest=depend_digest, after_digest=depend_digest)
                        if row.item_id == dependent.item_id
                        else row
                        for row in state.lifecycle.definition_revisions
                    ),
                    current_revision,
                    *(
                        replace(
                            original_revision,
                            item_id=item_id,
                            definition=extra_definition,
                            digest=extra_digest,
                            after_digest=extra_digest,
                        )
                        for item_id in extra_ids
                    ),
                ),
                dependencies=tuple(
                    replace(edge, checkpoint_id=prerequisite.checkpoint_id)
                    if edge.item_id == dependent.item_id
                    else edge
                    for edge in state.lifecycle.dependencies
                ),
            ),
        )
        if crowded:
            seeded = with_definition_dependencies(seeded, work, extra_ids)
        initialize_store(store, seeded)
        return {"project_root": str(project), "work_root": str(roots.work_root)}, store

    def test_installed_filters_return_current_planning_facts(self) -> None:
        roots, store = self.board(0)
        before = inspect_state(store)
        cases: tuple[tuple[JsonObject, list[str]], ...] = (
            ({}, ["intake-work", "work-a", "work-c", "zz-proposal-a"]),
            ({"scope": "terminal"}, ["work-b"]),
            ({"scope": "all"}, ["intake-work", "work-a", "work-b", "work-c", "zz-proposal-a"]),
            ({"states": ["ready"], "placement": "unassigned"}, ["intake-work", "work-c", "zz-proposal-a"]),
            ({"states": ["superseded"]}, []),
            ({"text": "STRASSE"}, ["work-c"]),
            ({"text": "objectiveneedle"}, ["work-c"]),
            ({"text": "effectneedle"}, ["work-c"]),
            ({"text": "unlockneedle"}, ["work-c"]),
            ({"text": "scopeneedle"}, ["work-c"]),
            ({"text": "notesneedle"}, ["work-c"]),
            ({"text": "100%"}, ["work-c"]),
            ({"text": "%absent"}, []),
            ({"text": "Work work-c"}, []),
            ({"depends_on": "work-c"}, ["work-a", "zz-proposal-a"]),
            ({"dependency_of": "zz-proposal-a"}, ["work-c"]),
            ({"text": "work-b", "scope": "all"}, ["work-b"]),
        )
        for filters, expected in cases:
            with self.subTest(filters=filters):
                result = call_advertised_tool(QUERY_TOOL, {"request": roots | filters})
                rows = [self.json_object(row) for row in self.json_array(result["items"])]
                self.assertEqual(expected, [row["item_id"] for row in rows])
        live = call_advertised_tool(QUERY_TOOL, {"request": roots})
        intake, active, selected, dependent = [self.json_object(row) for row in self.json_array(live["items"])]
        self.assertEqual("ready", intake["state"])
        self.assertEqual("work-a-1", active["attempt_id"])
        self.assertEqual("Straße planning", selected["title"])
        self.assertEqual(
            [
                {"item_id": "work-a", "prerequisite_checkpoint": None},
                {"item_id": "zz-proposal-a", "prerequisite_checkpoint": "plan-cut"},
            ],
            selected["live_dependents"],
        )
        self.assertEqual([{"item": "work-c", "checkpoint": "plan-cut"}], dependent["dependencies"])
        malformed: tuple[JsonObject, ...] = (
            {"scope": "archived"},
            {"states": ["intake"]},
            {"states": ["ready", "ready"]},
            {"placement": "extra"},
            {"depends_on": {"item": "work-c"}},
            {"typo": 1},
        )
        for prohibited in malformed:
            response = call_advertised_tool(QUERY_TOOL, {"request": roots | prohibited})
            self.assertEqual("QUERY_INVALID", response["code"], response)
            self.assertIs(False, response["state_changed"])
        self.assertEqual(before, inspect_state(store))

    def test_large_first_row_returns_focused_exact_read_recovery(self) -> None:
        roots, _ = self.board(400, crowded=True)
        result = call_advertised_tool(QUERY_TOOL, {"request": roots | {"text": "STRASSE"}})
        self.assertEqual("QUERY_RESULT_TOO_LARGE", result["code"], result)
        self.assertIn("work-c", str(result["message"]))
        self.assertIn("pinboard_item_definition", str(result["message"]))
        self.assertEqual("unchanged", result["effect"])

    def test_sqlite_scope_and_edge_selectors_use_existing_indexes(self) -> None:
        roots, _ = self.board(0)
        work_root = roots["work_root"]
        assert isinstance(work_root, str)
        with closing(sqlite3.connect(Path(work_root) / "state.sqlite3")) as connection:
            ordinary = planning.Filters(planning.Scope.LIVE, (), None, None, None, None)
            cases = (
                (ordinary, "queue_position>?"),
                (replace(ordinary, depends_on=WorkItemId("work-c")), "item_dependencies_by_dependency"),
                (replace(ordinary, dependency_of=WorkItemId("work-a")), "item_id=?"),
            )
            for filters, index in cases:
                with self.subTest(filters=filters):
                    sql, arguments = storage.item_selection(filters, None, 2)
                    plan = tuple(row[3] for row in connection.execute("EXPLAIN QUERY PLAN " + sql, arguments))
                    self.assertTrue(any("SEARCH" in part and index in part for part in plan), plan)
                    self.assertFalse(any(part == "SCAN item" for part in plan), plan)

    def test_stdio_pages_fit_each_profile(self) -> None:
        roots, _ = self.board(45)
        with native_tools(IsolationReason.CLIENT_NEGOTIATION) as native:
            for client, profile in (
                ("antigravity-client", host_profiles.HostProfile.ANTIGRAVITY),
                ("claude-code", host_profiles.HostProfile.CLAUDE_CODE),
                ("codex-mcp-client", host_profiles.HostProfile.CODEX),
                ("unmeasured-test-client", host_profiles.HostProfile.UNMEASURED),
            ):
                with self.subTest(transport="in-process", client=client):
                    asyncio.run(self.in_process_traversal(native.server, roots, client, profile))
        with self.subTest(transport="stdio", client="codex-mcp-client"):
            asyncio.run(self.sdk_traversal(roots, "codex-mcp-client", host_profiles.HostProfile.CODEX))

    async def in_process_traversal(
        self,
        server: MCPServer,
        roots: JsonObject,
        client: str,
        profile: host_profiles.HostProfile,
    ) -> None:
        async with Client(server, client_info=Implementation(name=client, version="test")) as connected:
            await self._assert_profile_paging(connected.session, roots, profile)

    async def sdk_traversal(self, roots: JsonObject, client: str, profile: host_profiles.HostProfile) -> None:
        parameters = StdioServerParameters(command=sys.executable, args=["-m", "pinboard.mcp"], cwd=Path.cwd())
        async with (
            stdio_client(parameters) as streams,
            ClientSession(*streams, client_info=Implementation(name=client, version="test")) as session,
        ):
            await session.initialize()
            await self._assert_profile_paging(session, roots, profile)

    async def _assert_profile_paging(
        self,
        session: ClientSession,
        roots: JsonObject,
        profile: host_profiles.HostProfile,
    ) -> None:
        tools = {tool.name: tool for tool in (await session.list_tools()).tools}
        for name in (QUERY_TOOL, ORDER_TOOL, INITIATIVE_TOOL):
            self.assertLess(len(msgspec.json.encode(tools[name].input_schema)), 65536)
        budget = host_profiles.measured_page_bytes(profile)
        continuation: JsonValue = None
        expected_revision: JsonValue = None
        seen: list[JsonValue] = []
        while True:
            result = await session.call_tool(QUERY_TOOL, {"request": roots | {"continuation": continuation}})
            self.assertFalse(result.is_error, result)
            result_bytes = len(result.model_dump_json(by_alias=True, exclude_none=True).encode())
            self.assertLessEqual(result_bytes, budget)
            self.assertEqual(1, len(result.content))
            assert result.structured_content is not None
            page = self.json_object(result.structured_content)
            msgspec.convert(page, type=query_contracts.Page, strict=True)
            self.assertEqual(budget, page["max_bytes"])
            if expected_revision is None:
                expected_revision = page["revision"]
            self.assertEqual(expected_revision, page["revision"])
            seen.extend(self.json_object(row)["item_id"] for row in self.json_array(page["items"]))
            continuation = page["continuation"]
            if continuation is None:
                break
        self.assertEqual(
            ["intake-work", "work-a", "work-c", "zz-proposal-a", *(f"extra-{i:03}" for i in range(45))], seen
        )

    def test_stdio_placement_change_invalidates_query_without_moving_queue(self) -> None:
        roots, store = self.board(0)
        before = store.read_overview_page(0, 25)
        asyncio.run(self.sdk_placement_change(roots))
        after = store.read_overview_page(0, 25)
        self.assertEqual(before.queue_revision, after.queue_revision)
        self.assertEqual(tuple(row.item_id for row in before.items), tuple(row.item_id for row in after.items))

    async def sdk_placement_change(self, roots: JsonObject) -> None:
        parameters = StdioServerParameters(command=sys.executable, args=["-m", "pinboard.mcp"], cwd=Path.cwd())
        async with stdio_client(parameters) as streams, ClientSession(*streams) as session:
            await session.initialize()
            await self.exercise_planning_journey(session, roots)

    async def exercise_planning_journey(self, session: ClientSession, roots: JsonObject) -> None:
        request = roots | {"max_items": 1}
        first = await session.call_tool(QUERY_TOOL, {"request": request})
        assert first.structured_content is not None
        cursor = self.json_object(first.structured_content["continuation"])
        for changed in (
            {"text": "work", "continuation": cursor},
            {"continuation": cursor | {"after": 2}},
            {"continuation": cursor | {"work_root": "/other-project"}},
        ):
            rejected = await session.call_tool(QUERY_TOOL, {"request": request | changed})
            assert rejected.structured_content is not None
            self.assertEqual("QUERY_CONTINUATION_INVALID", rejected.structured_content["code"])

        # Assign a queued item without changing the order.
        mutation = await session.call_tool(
            INITIATIVE_TOOL,
            {
                "request": roots
                | {
                    "operation": "create",
                    "initiative_id": "plan-journey",
                    "title": "Plan",
                    "goal": "Find work",
                    "success_signal": "Current selection",
                    "rationale": "Observe revisions",
                    "project_references": [],
                    "human": "Owner",
                    "date": "2026-01-01",
                    "reason": "Record direction",
                    "actor_task_id": "owner",
                    "actor_host_id": "test",
                }
            },
        )
        assert mutation.structured_content is not None
        self.assertEqual("committed", mutation.structured_content["status"], mutation)
        assigned = await session.call_tool(
            INITIATIVE_TOOL,
            {
                "request": roots
                | {
                    "operation": "member-add",
                    "initiative_id": "plan-journey",
                    "expected_revision": 1,
                    "item_id": "work-c",
                    "human": "Owner",
                    "date": "2026-01-01",
                    "reason": "Record placement",
                    "actor_task_id": "owner",
                    "actor_host_id": "test",
                }
            },
        )
        assert assigned.structured_content is not None
        self.assertEqual("committed", assigned.structured_content["status"], assigned)
        stale = await session.call_tool(QUERY_TOOL, {"request": request | {"continuation": cursor}})
        assert stale.structured_content is not None
        self.assertEqual("QUERY_CONTINUATION_INVALID", stale.structured_content["code"])
        self.assertIs(False, stale.structured_content["state_changed"])
        summary = await session.call_tool(INITIATIVE_TOOL, {"request": roots | {"operation": "live-summary"}})
        assert summary.structured_content is not None
        [initiative] = self.json_array(summary.structured_content["initiatives"])
        self.assertEqual(["work-c"], self.json_object(initiative)["live_member_ids"])
        placed = await session.call_tool(
            ORDER_TOOL,
            {
                "request": roots
                | {
                    "actor_task_id": "owner",
                    "actor_host_id": "test",
                    "order": {
                        "schema": "pinboard-live-order-place/v1",
                        "moves": [{"target": "top", "item_id": "intake-work"}],
                    },
                }
            },
        )
        assert placed.structured_content is not None
        self.assertEqual("committed", placed.structured_content["status"], placed)
        self.assertEqual(
            [{"item_id": "intake-work", "position": 1, "previous_item": None, "next_item": "work-a"}],
            placed.structured_content["placements"],
        )
