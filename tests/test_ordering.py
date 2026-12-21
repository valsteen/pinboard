import json
import subprocess
import tempfile
import unittest
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import override
from unittest.mock import patch

import msgspec

from pinboard.adapters.files.file_io import resolve_durable_roots
from pinboard.adapters.sqlite.database import initialize_database
from pinboard.adapters.sqlite.errors import StorageError, StorageErrorCode
from pinboard.adapters.sqlite.store import SQLiteWorkStore
from pinboard.application import service, stored_state
from pinboard.application.mutation_models import CommittedEffect
from pinboard.domain import ordering, work_models
from pinboard.domain.errors import DecisionFailure, DecisionFailureCode
from pinboard.domain.identifiers import HostId, LeaseId, TaskId, WorkItemId
from pinboard.mcp import server as mcp_server
from tests.native_support import call_advertised_tool, call_native_tool
from tests.support import SQLITE_NOW, JsonObject, JsonValue, complete_sqlite_state, initialize_store


class OrderingTest(unittest.TestCase):
    @override
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.project = Path(self.temporary.name).resolve()
        subprocess.run(["git", "init", "-q"], cwd=self.project, check=True, capture_output=True)
        self.roots = resolve_durable_roots(self.project)
        initialize_database(self.roots, SQLITE_NOW)
        self.store = SQLiteWorkStore(self.roots.database_path)
        initialize_store(self.store, complete_sqlite_state())
        self.before = self.store.validated_snapshot()
        with self.store.write() as transaction:
            self.order = transaction.read_live_order()

    def reorder(
        self, expected: tuple[WorkItemId, ...], requested: tuple[WorkItemId, ...]
    ) -> CommittedEffect | DecisionFailure[DecisionFailureCode]:
        return service.reorder(self.store, expected, requested, TaskId("owner"), HostId("local"), SQLITE_NOW)

    def native_order(self, order: JsonObject) -> JsonObject:
        with patch("pinboard.mcp.read_operations.datetime") as clock:
            clock.now.return_value = SQLITE_NOW
            return call_advertised_tool(
                mcp_server.ORDER_TOOL,
                {
                    "request": {
                        "project_root": str(self.project),
                        "work_root": str(self.roots.work_root),
                        "order": order,
                        "actor_task_id": "owner",
                        "actor_host_id": "local",
                    }
                },
            )

    def test_installed_order_preserves_non_order_facts_and_refreshes_only_changed_views(self) -> None:
        views = self.roots.work_root / "views"
        (views / "items").mkdir(parents=True)
        for item in self.before.lifecycle.work_items:
            (views / "items" / f"{item.item_id}.md").write_text("unchanged projection sentinel")
        old_files = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in views.rglob("*.md")}
        requested = (self.order[1], self.order[0], *self.order[2:])
        receipt = self.native_order(
            {
                "schema": "pinboard-live-order/v1",
                "expected_order": list[JsonValue](self.order),
                "requested_order": list[JsonValue](requested),
            }
        )
        self.assertIn(receipt["status"], ("committed", "committed-with-warning"))
        self.assertEqual(list[JsonValue](requested), receipt["order"])
        fresh = SQLiteWorkStore(self.roots.database_path)
        after = fresh.validated_snapshot()
        original_items = {item.item_id: item for item in self.before.lifecycle.work_items}
        self.assertEqual(
            self.before,
            replace(
                after,
                lifecycle=replace(
                    after.lifecycle,
                    project=self.before.lifecycle.project,
                    work_items=tuple(
                        replace(item, queue_position=original_items[item.item_id].queue_position)
                        for item in after.lifecycle.work_items
                    ),
                ),
                transition_receipts=after.transition_receipts[:-1],
            ),
        )
        self.assertEqual(receipt["history_id"], int(after.transition_receipts[-1].history_id))
        self.assertEqual("owner", after.transition_receipts[-1].actor_task_id)
        self.assertEqual("local", after.transition_receipts[-1].actor_host_id)
        self.assertEqual(
            list[JsonValue](requested), json.loads(after.transition_receipts[-1].input_payload)["requested_order"]
        )
        for path, previous in old_files.items():
            if path.name not in {f"{self.order[0]}.md", f"{self.order[1]}.md"}:
                self.assertEqual(previous, (path.read_bytes(), path.stat().st_mtime_ns))
        overview = fresh.read_overview_page(0, 25)
        self.assertEqual(requested, tuple(item.item_id for item in overview.items))

    def test_relative_placements_commit_and_reload_exact_receipts(self) -> None:
        a, b, c, d = self.order
        cases: tuple[tuple[list[JsonValue], tuple[WorkItemId, ...]], ...] = (
            (
                [{"item_id": d, "target": "before", "anchor": b}, {"item_id": c, "target": "after", "anchor": a}],
                (a, d, c, b),
            ),
            (
                [{"item_id": c, "target": "after", "anchor": a}, {"item_id": d, "target": "after", "anchor": a}],
                (a, c, d, b),
            ),
            ([{"item_id": b, "target": "top"}, {"item_id": a, "target": "bottom"}], (b, c, d, a)),
            (
                [
                    {"item_id": item, "target": "top" if index % 2 else "bottom"}
                    for index, item in enumerate((d, b, a, c))
                ],
                (d, b, a, c),
            ),
            ([{"item_id": d, "target": "top"}, {"item_id": c, "target": "bottom"}], (d, b, a, c)),
        )
        previous = self.order
        for moves, expected in cases:
            with self.subTest(moves=moves):
                before = self.store.validated_snapshot()
                queue_revision = self.store.read_overview_page(0, 25).queue_revision
                request: JsonObject = {"schema": "pinboard-live-order-place/v1", "moves": moves}
                receipt = self.native_order(request)
                self.assertEqual("committed", receipt["status"], receipt)
                placed = receipt["placements"]
                assert isinstance(placed, list)
                moved = [move["item_id"] for move in moves if isinstance(move, dict)]
                self.assertEqual(
                    [
                        {
                            "item_id": item,
                            "position": position + 1,
                            "previous_item": None if position == 0 else expected[position - 1],
                            "next_item": None if position == len(expected) - 1 else expected[position + 1],
                        }
                        for item in moved
                        for position in range(len(expected))
                        if expected[position] == item
                    ],
                    placed,
                )
                fresh = SQLiteWorkStore(self.roots.database_path)
                after = fresh.validated_snapshot()
                self.assertEqual(before.lifecycle.project.revision + 1, after.lifecycle.project.revision)
                self.assertEqual(len(before.transition_receipts) + 1, len(after.transition_receipts))
                saved = after.transition_receipts[-1]
                self.assertEqual(receipt["history_id"], saved.history_id)
                self.assertEqual("pinboard-live-order-placement-receipt/v1", saved.input_schema)
                decoded = msgspec.json.decode(saved.input_payload, type=ordering.PlaceOrderReceipt)
                self.assertEqual(expected, decoded.resulting_order)
                self.assertEqual(request, json.loads(msgspec.json.encode(decoded.placement)))
                page = fresh.read_overview_page(0, 25)
                self.assertEqual(expected, tuple(item.item_id for item in page.items))
                self.assertEqual(queue_revision + int(expected != previous), page.queue_revision)
                previous = expected

    def test_relative_placement_invalid_members_or_shapes_leave_every_receipt_unchanged(self) -> None:
        a, b, _, _ = self.order
        cases: tuple[tuple[str, list[JsonValue]], ...] = (
            ("ORDER_INVALID", []),
            ("ORDER_INVALID", [{"item_id": a, "target": "after"}]),
            ("ORDER_INVALID", [{"item_id": a, "target": "top", "anchor": b}]),
            ("TRANSITION_INPUT_INVALID", [{"item_id": a, "target": "top"}, {"item_id": a, "target": "bottom"}]),
            (
                "TRANSITION_INPUT_INVALID",
                [{"item_id": a, "target": "after", "anchor": b}, {"item_id": b, "target": "top"}],
            ),
            ("ACTION_NOT_AVAILABLE", [{"item_id": "work-b", "target": "top"}]),
            ("ACTION_NOT_AVAILABLE", [{"item_id": "never-existed", "target": "bottom"}]),
            ("ACTION_NOT_AVAILABLE", [{"item_id": a, "target": "before", "anchor": "work-b"}]),
            ("ACTION_NOT_AVAILABLE", [{"item_id": a, "target": "after", "anchor": "never-existed"}]),
        )
        for code, moves in cases:
            with self.subTest(code=code, moves=moves):
                refused = self.native_order({"schema": "pinboard-live-order-place/v1", "moves": moves})
                self.assertEqual(code, refused["code"], refused)
                self.assertEqual("unchanged", refused["effect"])
                self.assertEqual(self.before, self.store.validated_snapshot())

    def test_invalid_requests_and_stale_competitors_leave_ledger_unchanged(self) -> None:
        invalid = (
            self.order[:-1],
            (*self.order, WorkItemId("unknown")),
            (self.order[0],) * len(self.order),
            (*self.order[:-1], WorkItemId("work-b")),
        )
        for requested in invalid:
            with self.subTest(requested=requested):
                self.assertIsInstance(self.reorder(self.order, requested), DecisionFailure)
                self.assertEqual(self.before, self.store.validated_snapshot())
        # Both callers captured the same expected sequence before either writes.
        self.assertNotIsInstance(self.reorder(self.order, self.order[::-1]), DecisionFailure)
        winner = self.store.validated_snapshot()
        self.assertIsInstance(self.reorder(self.order, self.order[1:] + self.order[:1]), DecisionFailure)
        self.assertEqual(winner, self.store.validated_snapshot())

    def test_effect_failure_rolls_back_partial_position_updates(self) -> None:
        with (
            patch(
                "pinboard.adapters.sqlite.state.append_history",
                side_effect=StorageError(StorageErrorCode.IO_ERROR, "injected receipt failure"),
            ),
            self.assertRaises(StorageError),
        ):
            self.reorder(self.order, self.order[::-1])
        self.assertEqual(self.before, self.store.validated_snapshot())

    def test_order_reads_no_retained_state_and_noop_changes_no_item_views(self) -> None:
        with patch("pinboard.adapters.sqlite.state.read_state", side_effect=AssertionError("complete state read")):
            effect = self.reorder(self.order, self.order)
        self.assertNotIsInstance(effect, DecisionFailure)
        assert not isinstance(effect, DecisionFailure)
        self.assertEqual((), effect.work_item_ids)
        self.assertEqual((), effect.attempt_ids)

    def test_blocked_first_unstarted_is_visible_without_granting_eligibility(self) -> None:
        requested = (WorkItemId("work-a"), WorkItemId("zz-proposal-a"), WorkItemId("work-c"), WorkItemId("intake-work"))
        self.assertNotIsInstance(self.reorder(self.order, requested), DecisionFailure)
        overview = call_native_tool(
            mcp_server.OVERVIEW_TOOL,
            {
                "project_root": str(self.project),
                "work_root": str(self.roots.work_root),
                "max_items": 25,
                "continuation": None,
            },
        )
        next_unstarted = overview["next_unstarted"]
        assert isinstance(next_unstarted, dict)
        self.assertEqual("zz-proposal-a", next_unstarted["item_id"])
        rows = overview["items"]
        assert isinstance(rows, list)
        blocked = next(value for value in rows if isinstance(value, dict) and value["item_id"] == "zz-proposal-a")
        assert isinstance(blocked, dict)
        self.assertEqual(1, blocked["unsatisfied_dependency_count"])

    def test_native_order_rejects_unknown_fields_duplicate_items_and_wrong_schema(self) -> None:
        invalid_values: tuple[JsonObject, ...] = (
            {
                "schema": "pinboard-live-order/v1",
                "expected_order": list[JsonValue](self.order),
                "requested_order": list[JsonValue](self.order),
                "extra": True,
            },
            {
                "schema": "pinboard-live-order/v1",
                "expected_order": list[JsonValue](self.order),
                "requested_order": ["work-a", "work-a"],
            },
            {"schema": "wrong", "expected_order": [], "requested_order": []},
        )
        for value in invalid_values:
            with self.subTest(value=value):
                rejected = self.native_order(value)
                self.assertEqual("rejected", rejected["status"])
                self.assertFalse(rejected["state_changed"])
                self.assertEqual(self.before, self.store.validated_snapshot())

    def test_priority_preserves_replacement_and_preparation_conditions(self) -> None:
        item = WorkItemId("work-c")
        requested = (item, *(value for value in self.order if value != item))
        for retained in (False, True):
            with self.subTest(temporarily_retained=retained):
                (self.project / str(retained)).mkdir()
                roots = resolve_durable_roots(self.project / str(retained))
                initialize_database(roots, SQLITE_NOW)
                store = SQLiteWorkStore(roots.database_path)
                relation = stored_state.StoredPlannedReplacement(
                    item,
                    1,
                    WorkItemId("work-a"),
                    "Duplicate work.",
                    work_models.PlannedReplacementStatus.CURRENT,
                    TaskId("owner"),
                    SQLITE_NOW,
                    12,
                )
                disposition = stored_state.StoredReplacementDisposition(
                    item,
                    1,
                    "Needed first.",
                    "Duplicate work.",
                    TaskId("owner"),
                    SQLITE_NOW,
                    12,
                )
                state = replace(
                    self.before,
                    replacements=stored_state.ReplacementRecords((relation,), (disposition,) if retained else ()),
                )
                initialize_store(store, state)
                result = service.reorder(store, self.order, requested, TaskId("owner"), HostId("local"), SQLITE_NOW)
                self.assertNotIsInstance(result, DecisionFailure)
                overview = store.read_overview_page(0, 25)
                assert overview.next_unstarted is not None
                self.assertEqual(item, overview.next_unstarted.item_id)
                self.assertEqual(state.replacements, store.validated_snapshot().replacements)
        prepared = service.start_preparation(
            self.store,
            work_item_id=item,
            task_id=TaskId("preparer"),
            host_id=HostId("local"),
            lease_id=LeaseId("preparation-order"),
            acquired_at=SQLITE_NOW,
            expires_at=SQLITE_NOW + timedelta(hours=1),
        )
        self.assertNotIsInstance(prepared, DecisionFailure)
        before_authority = self.store.validated_snapshot().authority
        self.assertNotIsInstance(self.reorder(self.order, requested), DecisionFailure)
        overview = self.store.read_overview_page(0, 25)
        assert overview.next_unstarted is not None
        self.assertEqual(item, overview.next_unstarted.item_id)
        self.assertEqual(before_authority, self.store.validated_snapshot().authority)

    def test_empty_project_has_no_unstarted_item_and_accepts_empty_order(self) -> None:
        (self.project / "empty").mkdir()
        roots = resolve_durable_roots(self.project / "empty")
        initialize_database(roots, SQLITE_NOW)
        store = SQLiteWorkStore(roots.database_path)
        result = service.reorder(store, (), (), TaskId("owner"), HostId("local"), SQLITE_NOW)
        self.assertNotIsInstance(result, DecisionFailure)
        overview = store.read_overview_page(0, 25)
        self.assertIsNone(overview.next_unstarted)
        self.assertEqual((), overview.items)
