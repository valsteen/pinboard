import asyncio
import io
import json
import os
import shlex
import subprocess
import sys
import tempfile
import threading
import unittest
from collections.abc import Callable, Coroutine, Mapping
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from functools import partial
from hashlib import sha256
from pathlib import Path
from typing import Any  # noqa: TID251 - raw SDK metadata and malformed presentation fixtures
from unittest.mock import patch

import anyio
import msgspec
from mcp import Client
from mcp.client.session import ClientSession, IncomingMessage
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.server.context import CallNext, HandlerResult, ServerRequestContext
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError
from mcp.shared.message import SessionMessage
from mcp_types import CallToolResult, TextContent, Tool
from msgspec.structs import replace as replace_struct

from pinboard.adapters import candidate_evidence, lifecycle_artifacts
from pinboard.adapters.files.artifacts import ArtifactRepository
from pinboard.adapters.files.errors import FileIOError, FileIOErrorCode, RootError, RootErrorCode
from pinboard.adapters.files.file_io import DurableRoots, resolve_durable_roots
from pinboard.adapters.files.models import AffectedViews, UnavailableViewRefresh, ViewRefreshResult, ViewWarning
from pinboard.adapters.files.views import board_pages
from pinboard.adapters.sqlite import hotspot_map as sqlite_map
from pinboard.adapters.sqlite.database import initialize_database
from pinboard.adapters.sqlite.store import SQLiteWorkStore
from pinboard.application import (
    action_models,
    actions,
    authority_operations,
    dispatch_models,
    queries,
    query_models,
    stored_state,
    unblockers,
    work_brief_models,
    work_briefs,
)
from pinboard.application.artifact_publication import (
    ArtifactAcceptanceFailure,
    ArtifactWriteFailure,
    PublishedArtifactRejected,
)
from pinboard.application.artifacts import ArtifactPublication, NewArtifact
from pinboard.application.mutation_models import CommittedEffect
from pinboard.application.ports import WorkStore, WorkStoreError
from pinboard.application.work_briefs import canonical_work_brief_bytes
from pinboard.domain import authority_models, decision_models, ordering, work_models
from pinboard.domain.errors import (
    ChangedSurface,
    DecisionFailure,
    DecisionFailureCode,
    DecisionResult,
    EffectDisposition,
    FailureDetails,
    FailureFact,
    RetryDisposition,
)
from pinboard.domain.identifiers import ArtifactRefId, AttemptId, HostId, LeaseId, TaskId, WorkItemId
from pinboard.mcp import common as mcp_common
from pinboard.mcp import contract_schemas, contracts, host_profiles, instructions, tool_names
from pinboard.mcp import execution as mcp_execution
from pinboard.mcp import mutation_operations as mcp_mutations
from pinboard.mcp import read_operations as mcp_reads
from pinboard.mcp import server as mcp_server
from tests.checkpoint_support import CheckpointFixture, CheckpointPackageSupport
from tests.domain_support import action
from tests.native_support import NativeTools, call_native_tool, native_tools
from tests.support import HOLD_UNBLOCKER, SQLITE_NOW, complete_sqlite_state, initialize_store, status_artifacts
from tests.test_proposals import proposal as proposal_input
from tests.work_brief_support import example_work_brief, needs_correction_review, work_a_brief, work_c_brief

type _NarrowCandidateObservationResult = contracts.CandidateObservationRejected


def _run_async[Result](operation: Coroutine[None, None, Result]) -> Result:
    return asyncio.run(operation)


def _mcp_arguments(tool: str, request: Mapping[str, contracts.JsonValue]) -> dict[str, contracts.JsonValue]:
    """Encode current protocol envelopes for integration journeys."""
    if tool in {
        mcp_server.ACTIONS_TOOL,
        mcp_server.PREPARATION_AUTHORITY_TOOL,
        mcp_server.ATTEMPT_AUTHORITY_TOOL,
        mcp_server.TRANSITION_TOOL,
        mcp_server.ORDER_TOOL,
        mcp_server.PARALLEL_PREVIEW_TOOL,
        mcp_server.ITEM_STATUS_TOOL,
    }:
        return {"request": dict(request)}
    return dict(request)


async def _wait_for(event: threading.Event) -> None:
    if not await asyncio.to_thread(event.wait, 2):
        raise AssertionError("A deterministic synchronization point did not complete.")


async def _await_after_ready[Result](
    execution: mcp_execution.Execution[Result],
    ready: asyncio.Event,
) -> Result:
    ready.set()
    return await execution.result()


def _representative_transition_requests() -> tuple[dict[str, contracts.JsonValue], ...]:
    """Return one valid raw request for each exact transition leaf the decoder selects."""

    reason: dict[str, contracts.JsonValue] = {"reason": "Accepted reason."}
    hold: dict[str, contracts.JsonValue] = {
        "unblocker": {"kind": "outside-condition", "condition": "A supported consumer needs it."}
    }
    plain_pause: dict[str, contracts.JsonValue] = {
        "reason": "Accepted reason.",
        "unblocker": {"kind": "human-decision", "question": "Which consumer comes first?"},
    }
    batch: dict[str, contracts.JsonValue] = {
        "schema": "pinboard-pause-decisions/v1",
        "reason": "Choose the input policy.",
        "decisions": [
            {
                "decision_id": "input-policy",
                "question": "How should invalid input behave?",
                "options": ["Reject", "Replace"],
                "recommendation": "Reject",
                "unblocks": "Input handling",
                "deferral_cost": "Input work waits.",
            }
        ],
    }
    evidence: dict[str, contracts.JsonValue] = {"evidence": "Independent review evidence."}
    definition: dict[str, contracts.JsonValue] = {
        "schema": "pinboard-work-item-definition/v2",
        "title": "Item",
        "objective": "Change one consumer.",
        "hypothesis": "It remains observable.",
        "evidence": [],
        "scope": ["One consumer."],
        "non_scope": [],
        "acceptance_criteria": ["The change persists."],
        "dependencies": [],
        "effect": "Changed consumer.",
        "unlock": "Use the consumer.",
        "checkout_policy": "coordinator-selected",
        "obligations": [
            {
                "obligation_id": "use-consumer",
                "statement": "Use the consumer.",
                "deferral_policy": "forbidden",
            }
        ],
    }
    cases: tuple[tuple[str, str, dict[str, contracts.JsonValue]], ...] = (
        ("accept-checkpoint", "project", {"checkpoint": "checkpoint-1", "candidate": "candidate", **evidence}),
        ("accept-review-and-continue", "project", {"candidate": "candidate", **evidence}),
        ("activate", "preparer", {"brief_artifact_ref_id": 1}),
        ("block", "project", hold),
        ("block-item", "project", {"unblocker": {"kind": "items", "items": ["item-2"]}}),
        ("complete", "project", evidence),
        (
            "complete",
            "project",
            {
                "schema": "pinboard-reviewed-completion/v3",
                "human_decision": "Complete this item with its reviewed outcome.",
                "candidate": "candidate",
                **evidence,
                "reviewer_task_id": "reviewer",
                "result_sha256": "a" * 64,
                "review_sha256": "b" * 64,
                "packages": [],
            },
        ),
        ("merge-proposal", "project", {"target": "item-2"}),
        ("pause", "project", plain_pause),
        ("pause", "worker", plain_pause),
        ("pause", "project", batch),
        ("pause", "worker", batch),
        ("reject-proposal", "project", reason),
        (
            "record-amendment",
            "project",
            {
                "schema": "pinboard-attempt-amendment/v1",
                "amendment_class": "stale-documentation",
                "change": "Correct the stale install command.",
                "reason": "The documented command no longer exists.",
                "human_decision": "Yes, fix that line too.",
            },
        ),
        (
            "record-replacement",
            "project",
            {
                "schema": "pinboard-planned-replacement/v1",
                "expected_relation_revision": 0,
                "replacement_item": "item-2",
                "replacement_cost": "One retained owner.",
                "status": "current",
                "recorded_by": "coordinator",
            },
        ),
        (
            "rebind-attempt",
            "project",
            {
                "branch": "codex/candidate",
                "base_revision": "base",
                "brief_artifact_ref_id": 1,
            },
        ),
        (
            "refresh-base",
            "project",
            {
                "new_base_revision": "1" * 40,
                "candidate": "2" * 40,
                "prior_candidate_review_ref_id": 1,
            },
        ),
        ("resume", "project", {}),
        (
            "resume",
            "project",
            {
                "schema": "pinboard-resolve-pause-decisions/v1",
                "brief_artifact_ref_id": None,
                "resolutions": [{"kind": "answer", "decision_id": "input-policy", "human_decision": "Reject it."}],
            },
        ),
        ("return-for-correction", "project", reason),
        (
            "retain-temporarily",
            "project",
            {
                "schema": "pinboard-replacement-disposition/v1",
                "relation_revision": 1,
                "rationale": "Current consumer remains necessary.",
                "accepted_cost": "One owner.",
                "recorded_by": "coordinator",
            },
        ),
        (
            "revise-item",
            "project",
            {
                "schema": "pinboard-item-revision/v1",
                "expected_revision": 1,
                "expected_digest": "a" * 64,
                "source_task": "coordinator",
                **reason,
                "definition": definition,
            },
        ),
        ("submit-review", "worker", {"candidate": "candidate"}),
        (
            "submit-review",
            "worker",
            {
                "schema": "pinboard-candidate-declaration/v1",
                "candidate": "candidate",
                "excluded_untracked_paths": [".DS_Store", ".idea/workspace.xml"],
            },
        ),
    )
    return tuple(
        {
            "project_root": "/project",
            "work_root": "/work",
            "role": role,
            "receipt": {"action_id": {"kind": kind, "subject": "item-1"}, "subject_revision": "1"},
            "payload": payload,
            **(
                {"actor_task_id": "coordinator", "actor_host_id": "local"}
                if role == "project"
                else {"lease_id": "lease", "generation": 1}
            ),
        }
        for kind, role, payload in cases
    )


class BoundedExecutorTest(unittest.TestCase):
    def test_worker_and_admission_limits_reject_before_effect(self) -> None:
        async def scenario() -> None:
            executor = mcp_execution.BoundedExecutor(worker_count=2, unfinished_limit=3)
            release = threading.Event()
            started = (threading.Event(), threading.Event())
            rejected_effect = threading.Event()

            def blocked(token: mcp_execution.CancellationToken, index: int) -> int:
                started[index].set()
                if not release.wait(2):
                    raise AssertionError("The blocking operation was not released.")
                token.checkpoint()
                return index

            first = executor.submit(lambda token: blocked(token, 0))
            second = executor.submit(lambda token: blocked(token, 1))
            await asyncio.gather(*(_wait_for(event) for event in started))
            third = executor.submit(lambda _token: 3)
            saturated = executor.submit(lambda _token: rejected_effect.set())
            self.assertIsInstance(saturated, mcp_execution.ExecutorSaturated)
            assert not isinstance(first, mcp_execution.ExecutorSaturated)
            assert not isinstance(second, mcp_execution.ExecutorSaturated)
            assert not isinstance(third, mcp_execution.ExecutorSaturated)
            self.assertFalse(rejected_effect.is_set())

            release.set()
            self.assertEqual((0, 1, 3), tuple(await asyncio.gather(first.result(), second.result(), third.result())))
            executor.shutdown()

        _run_async(scenario())

    def test_queued_and_running_cancellation_release_admission(self) -> None:
        async def scenario() -> None:
            executor = mcp_execution.BoundedExecutor(worker_count=1, unfinished_limit=2)
            running_started = threading.Event()
            running_release = threading.Event()
            queued_effect = threading.Event()
            cooperative_cancelled = threading.Event()

            def running(token: mcp_execution.CancellationToken) -> str:
                running_started.set()
                if not running_release.wait(2):
                    raise AssertionError("The running operation was not released.")
                try:
                    token.checkpoint()
                except mcp_execution.OperationCancelled:
                    cooperative_cancelled.set()
                    raise
                return "unexpected"

            active = executor.submit(running)
            await _wait_for(running_started)
            queued = executor.submit(lambda _token: queued_effect.set())
            assert not isinstance(active, mcp_execution.ExecutorSaturated)
            assert not isinstance(queued, mcp_execution.ExecutorSaturated)
            queued_ready = asyncio.Event()
            queued_waiter = asyncio.create_task(_await_after_ready(queued, queued_ready))
            await queued_ready.wait()
            queued_waiter.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await queued_waiter

            active_ready = asyncio.Event()
            active_waiter = asyncio.create_task(_await_after_ready(active, active_ready))
            await active_ready.wait()
            active_waiter.cancel()
            await asyncio.sleep(0)
            self.assertFalse(active_waiter.done())
            running_release.set()
            with self.assertRaises(mcp_execution.OperationCancelled):
                await active_waiter
            await _wait_for(active.finished)
            await _wait_for(queued.finished)

            self.assertFalse(queued_effect.is_set())
            self.assertTrue(cooperative_cancelled.is_set())
            replacement = executor.submit(lambda token: token.cancelled)
            assert not isinstance(replacement, mcp_execution.ExecutorSaturated)
            self.assertFalse(await replacement.result())
            executor.shutdown()

        _run_async(scenario())

    def test_shutdown_joins_workers_and_rejects_new_work(self) -> None:
        executor = mcp_execution.BoundedExecutor(worker_count=2, unfinished_limit=2)
        try:
            admitted = executor.submit(lambda _token: threading.current_thread())
            assert not isinstance(admitted, mcp_execution.ExecutorSaturated)
            worker = _run_async(admitted.result())
            self.assertIsNot(worker, threading.current_thread())
        finally:
            executor.shutdown()
        self.assertFalse(worker.is_alive())
        with self.assertRaises(mcp_execution.ExecutorClosed):
            executor.submit(lambda _token: None)


class McpTransportTest(unittest.TestCase):
    def test_native_json_presentation_preserves_schema_results_and_capture(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            executor = mcp_execution.BoundedExecutor(worker_count=1, unfinished_limit=1)
            capture = mcp_execution.SemanticCapture(Path(directory))
            server = mcp_server.create_server(
                executor, mcp_execution.Diagnostics(io.StringIO(), event_limit=8, line_limit=256), capture
            )

            async def compare() -> None:
                inputs = [
                    {"operation": "full", "project_root": "/project", "work_root": "/work"},
                    {"operation": "invalid", "project_root": "/project", "work_root": "/work"},
                ]
                async with Client(server) as client:
                    tools = await client.list_tools()
                    after = [await client.call_tool(mcp_server.BRIEF_CONTRACT_TOOL, {"request": x}) for x in inputs]
                    server.middleware.clear()
                    before = [await client.call_tool(mcp_server.BRIEF_CONTRACT_TOOL, {"request": x}) for x in inputs]
                    self.assertEqual(tools, await client.list_tools())
                for original, compact in zip(before, after, strict=True):
                    self.assertIsInstance(compact.content[0], TextContent)
                    self.assertIsInstance(original.content[0], TextContent)
                    assert isinstance(compact.content[0], TextContent)
                    assert isinstance(original.content[0], TextContent)
                    self.assertEqual(msgspec.json.encode(compact.structured_content).decode(), compact.content[0].text)
                    self.assertLess(len(compact.content[0].text), len(original.content[0].text))
                    a = original.model_dump(mode="json", by_alias=True)
                    b = compact.model_dump(mode="json", by_alias=True)
                    a.pop("content")
                    b.pop("content")
                    self.assertEqual(a, b)
                    captures = [msgspec.json.decode(p.read_bytes()) for p in Path(directory).glob("*.json")]
                    matching = [c for c in captures if c["result"]["value"] == compact.structured_content]
                    self.assertEqual(2, len(matching))
                    self.assertTrue(all(c["transport_bytes"] == "unavailable" for c in matching))
                self.assertEqual(4, len(list(Path(directory).glob("*.json"))))

            try:
                _run_async(compare())
            finally:
                executor.shutdown()

    def test_json_presentation_preserves_raw_metadata_and_ineligible_results(self) -> None:
        executor = mcp_execution.BoundedExecutor(worker_count=1, unfinished_limit=1)
        server = mcp_server.create_server(
            executor, mcp_execution.Diagnostics(io.StringIO(), event_limit=4, line_limit=256)
        )
        value: dict[str, Any] = {"nested": {"unicode": "音", "values": [False, 0, True, 1, None]}}
        block: dict[str, Any] = {
            "type": "text",
            "text": '{ "nested": { "values": [false, 0, true, 1, null], "unicode": "音" } }',
            "annotations": {"audience": ["user"], "priority": 0.5},
            "_meta": {"marker": "block"},
            "additive": [1],
        }
        eligible: dict[str, Any] = {
            "content": [block],
            "structuredContent": value,
            "isError": False,
            "resultType": "complete",
            "_meta": {"marker": "envelope"},
            "additive": {"preserved": True},
        }
        raw_results: list[HandlerResult] = []
        presented = eligible

        @server.tool(structured_output=False)
        def presentation_fixture() -> dict[str, contracts.JsonValue]:
            return {"fixture": True}

        async def inject(ctx: ServerRequestContext[Any, Any], call_next: CallNext) -> HandlerResult:
            result = await call_next(ctx)
            return presented if ctx.method == "tools/call" else result

        async def observe(ctx: ServerRequestContext[Any, Any], call_next: CallNext) -> HandlerResult:
            result = await call_next(ctx)
            if ctx.method == "tools/call":
                raw_results.append(result)
            return result

        server.middleware.insert(0, observe)
        server.middleware.append(inject)

        async def check() -> None:
            nonlocal presented
            async with Client(server) as client:
                result = await client.call_tool("presentation_fixture", {})
                self.assertEqual(value, result.structured_content)
            expected = eligible | {"content": [block | {"text": msgspec.json.encode(value).decode()}]}
            self.assertEqual(expected, raw_results[0])
            self.assertEqual(block["text"], eligible["content"][0]["text"])
            assert isinstance(raw_results[0], dict)
            self.assertIs(value, raw_results[0]["structuredContent"])
            contexts: list[ServerRequestContext[Any, Any]] = []

            async def remember(ctx: ServerRequestContext[Any, Any], call_next: CallNext) -> HandlerResult:
                contexts.append(ctx)
                return await call_next(ctx)

            server.middleware.insert(0, remember)
            async with Client(server) as client:
                await client.call_tool("presentation_fixture", {})
            ctx = next(c for c in contexts if c.method == "tools/call")
            cases: list[HandlerResult] = [
                eligible | {"content": [block | {"text": "plain prose"}]},
                eligible | {"content": [block | {"text": '{"nested": false}'}]},
                eligible | {"content": [block | {"text": '{"nested": 0}'}], "structuredContent": {"nested": False}},
                eligible | {"content": [block | {"text": '{"nested": 1}'}], "structuredContent": {"nested": True}},
                eligible | {"structuredContent": None},
                {"content": [block], "resultType": "complete"},
                eligible | {"content": [block, block]},
                eligible | {"content": [{"type": "image", "data": "", "mimeType": "image/png"}]},
                eligible | {"content": []},
                TextContent(type="text", text="standalone"),
                None,
            ]

            async def unchanged(original: HandlerResult, _ctx: ServerRequestContext[Any, Any]) -> HandlerResult:
                return original

            for original in cases:
                with self.subTest(original=original):
                    self.assertIs(original, await mcp_server._compact_json_text(ctx, partial(unchanged, original)))
                    if isinstance(original, dict):
                        presented = original
                        async with Client(server) as client:
                            await client.call_tool("presentation_fixture", {})
                        self.assertIs(original, raw_results[-1])

            async def non_tool(_ctx: ServerRequestContext[Any, Any]) -> HandlerResult:
                return eligible

            self.assertIs(eligible, await mcp_server._compact_json_text(replace(ctx, method="tools/list"), non_tool))

        try:
            _run_async(check())
        finally:
            executor.shutdown()

    def test_order_and_parallel_ingress_reject_before_resources(self) -> None:
        roots: dict[str, contracts.JsonValue] = {"project_root": "/project", "work_root": "/work"}
        order: dict[str, contracts.JsonValue] = {
            **roots,
            "order": {"schema": "pinboard-live-order/v1", "expected_order": ["work-a"], "requested_order": ["work-a"]},
            "actor_task_id": "owner",
            "actor_host_id": "local",
        }
        selected: dict[str, contracts.JsonValue] = {**roots, "selection": "selected", "item_ids": ["work-a"]}
        with patch.object(mcp_common, "_resolve_durable", side_effect=AssertionError("invalid ingress resolved roots")):
            invalid_orders: tuple[dict[str, contracts.JsonValue], ...] = (
                {**order, "extra": True},
                {**order, "actor_task_id": ""},
                {
                    **order,
                    "order": {
                        "schema": "pinboard-live-order/v1",
                        "expected_order": [],
                        "requested_order": ["work-a", "work-a"],
                    },
                },
            )
            for request in invalid_orders:
                with self.subTest(order=request):
                    rejected = mcp_reads._order({"request": request}, mcp_execution.CancellationToken()).record
                    self.assertEqual("ORDER_INVALID", mcp_execution.wire_content(rejected)["code"])
            invalid_previews: tuple[dict[str, contracts.JsonValue], ...] = (
                {**selected, "item_ids": []},
                {**selected, "item_ids": ["work-a", "work-a"]},
                {**selected, "item_ids": ["../work-a"]},
                {**selected, "item_ids": ["Work_A"]},
                {**selected, "selection": "all-safe"},
                {**roots, "selection": "selected"},
                {**roots, "selection": "other"},
            )
            for request in invalid_previews:
                with self.subTest(preview=request):
                    result = mcp_reads._parallel_preview({"request": request}, mcp_execution.CancellationToken())
                    self.assertIsInstance(result.record, contracts.ParallelPreviewRejected)
                    self.assertEqual("PARALLEL_PREVIEW_INVALID", mcp_execution.wire_content(result.record)["code"])

    def test_order_persists_exact_priority_and_truthful_aftermath(self) -> None:  # noqa: PLR0915 - one persisted order/recovery journey
        with patch(f"{__name__}.datetime") as seed_clock:
            seed_clock.now.return_value = SQLITE_NOW
            temporary, project, roots = self._project()
        self.addCleanup(temporary.cleanup)
        store = SQLiteWorkStore(roots.database_path)
        before = store.validated_snapshot()
        current = tuple(item.item_id for item in store.read_overview_page(0, 25).items)
        requested = (*current[1:], current[0])
        request: dict[str, contracts.JsonValue] = {
            "project_root": str(project),
            "work_root": str(roots.work_root),
            "order": {
                "schema": "pinboard-live-order/v1",
                "expected_order": list[contracts.JsonValue](current),
                "requested_order": list[contracts.JsonValue](requested),
            },
            "actor_task_id": "priority-owner",
            "actor_host_id": "priority-host",
        }
        with patch.object(mcp_reads, "datetime") as clock:
            clock.now.return_value = SQLITE_NOW
            cancelled = mcp_execution.CancellationToken()
            cancelled.cancel()
            with self.assertRaises(mcp_execution.OperationCancelled):
                mcp_reads._order({"request": request}, cancelled)
            self.assertEqual(before, store.validated_snapshot())
            before_write = mcp_execution.CancellationToken()

            def cancel_before_write(_durable: DurableRoots) -> SQLiteWorkStore:
                before_write.cancel()
                return store

            with (
                patch.object(mcp_common, "compose_store", side_effect=cancel_before_write),
                self.assertRaises(mcp_execution.OperationCancelled),
            ):
                mcp_reads._order({"request": request}, before_write)
            self.assertEqual(before, store.validated_snapshot())
            # Cancel after entering the shared write. Commitment still reaches terminal accounting.
            entered = mcp_execution.CancellationToken()
            original = mcp_reads.service.reorder

            def commit_then_cancel(
                selected_store: WorkStore,
                expected: tuple[WorkItemId, ...],
                replacement: tuple[WorkItemId, ...],
                task_id: TaskId,
                host_id: HostId,
                now: datetime,
            ) -> CommittedEffect | DecisionFailure[DecisionFailureCode]:
                result = original(selected_store, expected, replacement, task_id, host_id, now)
                entered.cancel()
                return result

            with patch.object(mcp_reads.service, "reorder", commit_then_cancel):
                committed = mcp_reads._order({"request": request}, entered).record
            assert isinstance(committed, contracts.OrderCommitted)
            committed_content = mcp_execution.wire_content(committed)
            self.assertEqual(
                ("committed", ["ledger"], "do-not-retry"),
                (committed_content["status"], committed_content["changed_surfaces"], committed_content["retry"]),
            )
            fresh = SQLiteWorkStore(roots.database_path)
            after = fresh.validated_snapshot()
            self.assertEqual(
                requested,
                tuple(item.item_id for item in fresh.read_overview_page(0, 25).items),
            )
            self.assertEqual(before.authority, after.authority)
            self.assertEqual(before.lifecycle.attempts, after.lifecycle.attempts)
            self.assertEqual(before.lifecycle.dependencies, after.lifecycle.dependencies)
            self.assertEqual(before.lifecycle.definition_revisions, after.lifecycle.definition_revisions)
            receipt = after.transition_receipts[-1]
            self.assertEqual(
                ("priority-owner", "priority-host", committed.history_id),
                (receipt.actor_task_id, receipt.actor_host_id, int(receipt.history_id)),
            )
            stale = mcp_reads._order({"request": request}, mcp_execution.CancellationToken()).record
            self.assertEqual("ACTION_NOT_AVAILABLE", mcp_execution.wire_content(stale)["code"])
            self.assertEqual(after, fresh.validated_snapshot())
            request["order"] = {
                "schema": "pinboard-live-order/v1",
                "expected_order": list[contracts.JsonValue](requested),
                "requested_order": list[contracts.JsonValue](requested[:-1]),
            }
            invalid = mcp_reads._order({"request": request}, mcp_execution.CancellationToken()).record
            self.assertEqual("TRANSITION_INPUT_INVALID", mcp_execution.wire_content(invalid)["code"])
            self.assertEqual(after, fresh.validated_snapshot())
            request["order"] = {
                "schema": "pinboard-live-order/v1",
                "expected_order": list[contracts.JsonValue](requested),
                "requested_order": list[contracts.JsonValue](requested),
            }
            # Matching fresh order is identical before and after a no-op: it cannot prove our commit.
            prior_overview = fresh.read_overview_page(0, 25)
            with patch(
                "pinboard.adapters.files.views.atomic_replace",
                side_effect=FileIOError(FileIOErrorCode.FILE_PUBLISH_FAILED, "injected view failure"),
            ):
                warning_view = mcp_reads._order({"request": request}, mcp_execution.CancellationToken()).record
            assert isinstance(warning_view, contracts.OrderCommittedWithWarning)
            self.assertEqual("committed-with-warning", warning_view.status)
            self.assertEqual("current-state-only-not-caller-commit-proof", warning_view.recovery.meaning)
            self.assertEqual(
                prior_overview.items,
                fresh.read_overview_page(0, 25).items,
            )
            self.assertNotEqual(committed.history_id, warning_view.history_id)
            assert warning_view.warning is not None
            self.assertIn(str(roots.work_root), warning_view.warning.recovery)

    def test_order_warning_repairs_views_without_replaying_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary).resolve()
            subprocess.run(("git", "init", "--quiet", str(project)), check=True)
            roots = resolve_durable_roots(project)
            initialize_database(roots, SQLITE_NOW)
            with patch(
                "pinboard.adapters.files.views.atomic_replace",
                side_effect=FileIOError(FileIOErrorCode.FILE_PUBLISH_FAILED, "injected view failure"),
            ):
                view = mcp_reads._order(
                    {
                        "request": {
                            "project_root": str(project),
                            "work_root": str(roots.work_root),
                            "actor_task_id": "repair-owner",
                            "actor_host_id": "local",
                            "order": {"schema": "pinboard-live-order/v1", "expected_order": [], "requested_order": []},
                        }
                    },
                    mcp_execution.CancellationToken(),
                ).record
            assert isinstance(view, contracts.OrderCommittedWithWarning)
            self.assertEqual("committed-with-warning", view.status)
            assert view.warning is not None
            store = SQLiteWorkStore(roots.database_path)
            committed_state = store.validated_snapshot()
            repaired = subprocess.run(
                (sys.executable, "-m", "pinboard", *shlex.split(view.warning.recovery)[1:]),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(0, repaired.returncode, repaired.stderr)
            self.assertEqual(committed_state, store.validated_snapshot())
            self.assertTrue((roots.work_root / "views/history" / f"{view.history_id}.md").is_file())

    def test_parallel_preview_keeps_focused_scope_wire_shape_and_fixed_time_exclusions(self) -> None:
        with patch(f"{__name__}.datetime") as seed_clock:
            seed_clock.now.return_value = SQLITE_NOW
            temporary, project, roots = self._project()
        self.addCleanup(temporary.cleanup)
        store = SQLiteWorkStore(roots.database_path)
        before = store.validated_snapshot()
        root_arguments: dict[str, contracts.JsonValue] = {
            "project_root": str(project),
            "work_root": str(roots.work_root),
        }
        with patch.object(mcp_reads, "datetime") as clock:
            clock.now.return_value = SQLITE_NOW
            with (
                patch.object(
                    SQLiteWorkStore,
                    "read_current_parallel_snapshot",
                    side_effect=AssertionError("selected read portfolio"),
                ),
                patch(
                    "pinboard.adapters.sqlite.state.read_state",
                    side_effect=AssertionError("selected read complete state"),
                ),
            ):
                for item_id, code in (
                    ("work-c", None),
                    ("intake-work", None),
                    ("zz-proposal-a", "dependency-unsatisfied"),
                    ("work-a", "dependency-unsatisfied"),
                ):
                    with self.subTest(item=item_id):
                        result = mcp_execution.wire_content(
                            mcp_reads._parallel_preview(
                                {"request": {**root_arguments, "selection": "selected", "item_ids": [item_id]}},
                                mcp_execution.CancellationToken(),
                            ).record
                        )
                        preview = queries.select_parallel_preview(store, selected=(item_id,), now=SQLITE_NOW)
                        assert isinstance(preview, query_models.ParallelPreview)
                        self.assertEqual(
                            mcp_execution.wire_content(queries.present_parallel_preview(preview)),
                            {
                                key: result[key]
                                for key in ("schema", "revision", "selection", "safe", "launchable", "excluded")
                            },
                        )
                        self.assertEqual(code is None, result["safe"])
                        if code is not None:
                            view = msgspec.convert(result, type=contracts.ParallelPreviewSuccess)
                            self.assertEqual(code, view.excluded[0].reasons[0].code.value)
                for item_id in ("missing-item", "work-b"):
                    rejected = mcp_execution.wire_content(
                        mcp_reads._parallel_preview(
                            {"request": {**root_arguments, "selection": "selected", "item_ids": [item_id]}},
                            mcp_execution.CancellationToken(),
                        ).record
                    )
                    self.assertEqual("PARALLEL_SELECTION_INVALID", rejected["code"])
            clock.now.return_value = SQLITE_NOW + timedelta(minutes=5)
            expired = mcp_execution.wire_content(
                mcp_reads._parallel_preview(
                    {"request": {**root_arguments, "selection": "selected", "item_ids": ["work-a"]}},
                    mcp_execution.CancellationToken(),
                ).record
            )
            self.assertFalse(expired["safe"])
            with (
                patch.object(
                    SQLiteWorkStore,
                    "read_parallel_preview",
                    side_effect=AssertionError("all-safe used selected reader"),
                ),
                patch(
                    "pinboard.adapters.sqlite.state.read_state",
                    side_effect=AssertionError("all-safe read retained state"),
                ),
            ):
                all_safe = mcp_execution.wire_content(
                    mcp_reads._parallel_preview(
                        {"request": {**root_arguments, "selection": "all-safe"}}, mcp_execution.CancellationToken()
                    ).record
                )
            self.assertTrue(all_safe["safe"])
            all_safe_view = msgspec.convert(all_safe, type=contracts.ParallelPreviewSuccess)
            self.assertEqual(("intake-work", "work-c"), tuple(item.item_id for item in all_safe_view.launchable))
            self.assertEqual(before, store.validated_snapshot())

    def test_parallel_preview_preserves_independent_precedence_and_expiry(self) -> None:
        with patch(f"{__name__}.datetime") as seed_clock:
            seed_clock.now.return_value = SQLITE_NOW
            temporary, project, roots = self._project()
        self.addCleanup(temporary.cleanup)
        facts = SQLiteWorkStore(roots.database_path).read_parallel_preview((WorkItemId("work-c"),))
        assert facts is not None
        ready = facts.items[0]
        live_preparation = query_models.ParallelPreparationFacts(
            authority_models.PreparationLeaseStatus.ACTIVE, SQLITE_NOW + timedelta(minutes=5)
        )
        owned_attempt = query_models.ParallelAttemptFacts(
            AttemptId("work-c-1"),
            work_models.AttemptState.ACTIVE,
            authority_models.AttemptLeaseStatus.ACTIVE,
            SQLITE_NOW + timedelta(minutes=5),
        )
        cases = (
            (
                replace(
                    ready,
                    state=work_models.WorkState.BLOCKED,
                    preparation=live_preparation,
                    unsatisfied_dependencies=(WorkItemId("work-a"),),
                ),
                query_models.ParallelReasonCode.STATE_NOT_LAUNCHABLE,
            ),
            (
                replace(ready, preparation=live_preparation, unsatisfied_dependencies=(WorkItemId("work-a"),)),
                query_models.ParallelReasonCode.PREPARATION_OWNED,
            ),
            (
                replace(
                    ready,
                    preparation=replace(live_preparation, expires_at=SQLITE_NOW),
                    unsatisfied_dependencies=(WorkItemId("work-a"),),
                ),
                query_models.ParallelReasonCode.DEPENDENCY_UNSATISFIED,
            ),
            (
                replace(ready, state=work_models.WorkState.ACTIVE, attempt=owned_attempt),
                query_models.ParallelReasonCode.ATTEMPT_OWNED,
            ),
            (
                replace(
                    ready,
                    state=work_models.WorkState.ACTIVE,
                    attempt=replace(owned_attempt, authority_expires_at=SQLITE_NOW),
                ),
                None,
            ),
            (
                replace(
                    ready,
                    preparation=replace(live_preparation, status=authority_models.PreparationLeaseStatus.RELEASED),
                ),
                None,
            ),
        )
        request: dict[str, contracts.JsonValue] = {
            "request": {
                "project_root": str(project),
                "work_root": str(roots.work_root),
                "selection": "selected",
                "item_ids": ["work-c"],
            }
        }
        with patch.object(mcp_reads, "datetime") as clock:
            clock.now.return_value = SQLITE_NOW
            for item, reason in cases:
                with (
                    self.subTest(reason=reason),
                    patch.object(SQLiteWorkStore, "read_parallel_preview", return_value=replace(facts, items=(item,))),
                ):
                    view = msgspec.convert(
                        mcp_execution.wire_content(
                            mcp_reads._parallel_preview(request, mcp_execution.CancellationToken()).record
                        ),
                        type=contracts.ParallelPreviewSuccess,
                    )
                    self.assertEqual(reason is None, view.safe)
                    self.assertEqual(
                        () if reason is None else (reason,),
                        tuple(value.code for excluded in view.excluded for value in excluded.reasons),
                    )

    def test_order_competing_workers_and_empty_board_preserve_receipts(self) -> None:
        with patch(f"{__name__}.datetime") as seed_clock:
            seed_clock.now.return_value = SQLITE_NOW
            temporary, project, roots = self._project()
        self.addCleanup(temporary.cleanup)
        store = SQLiteWorkStore(roots.database_path)
        current = tuple(item.item_id for item in store.read_overview_page(0, 25).items)
        executor = mcp_execution.BoundedExecutor(worker_count=2, unfinished_limit=2)
        self.addCleanup(executor.shutdown)
        locked, contender_started = threading.Event(), threading.Event()
        original = mcp_reads.service.decide_order

        def controlled_decision(
            observed: tuple[WorkItemId, ...], expected: tuple[WorkItemId, ...], requested: tuple[WorkItemId, ...]
        ) -> DecisionResult[ordering.OrderChange, DecisionFailureCode]:
            if requested == current[::-1]:
                locked.set()
                if not contender_started.wait(2):
                    raise AssertionError("Contender did not start while the winner owned the write lock")
            return original(observed, expected, requested)

        def request_for(requested: tuple[str, ...]) -> dict[str, contracts.JsonValue]:
            return {
                "request": {
                    "project_root": str(project),
                    "work_root": str(roots.work_root),
                    "actor_task_id": "owner",
                    "actor_host_id": "local",
                    "order": {
                        "schema": "pinboard-live-order/v1",
                        "expected_order": list[contracts.JsonValue](current),
                        "requested_order": list[contracts.JsonValue](requested),
                    },
                }
            }

        def contender(
            token: mcp_execution.CancellationToken,
        ) -> mcp_execution.TypedOperationResult[contracts.OrderResult]:
            contender_started.set()
            return mcp_reads._order(request_for((*current[1:], current[0])), token)

        async def scenario() -> None:
            winner = executor.submit(lambda token: mcp_reads._order(request_for(current[::-1]), token))
            await _wait_for(locked)
            loser = executor.submit(contender)
            assert not isinstance(winner, mcp_execution.ExecutorSaturated)
            assert not isinstance(loser, mcp_execution.ExecutorSaturated)
            results = await asyncio.gather(winner.result(), loser.result())
            self.assertEqual(("committed", "rejected"), tuple(result.record.status for result in results))
            loser_record = results[1].record
            assert isinstance(loser_record, contracts.OrderRejected)
            self.assertEqual("ACTION_NOT_AVAILABLE", loser_record.code)

        with (
            patch.object(mcp_reads.service, "decide_order", controlled_decision),
            patch.object(mcp_reads, "datetime") as clock,
        ):
            clock.now.return_value = SQLITE_NOW
            _run_async(scenario())
            empty = project / "empty"
            empty.mkdir()
            subprocess.run(("git", "init", "--quiet", str(empty)), check=True)
            empty_roots = resolve_durable_roots(empty)
            initialize_database(empty_roots, SQLITE_NOW)
            committed = mcp_reads._order(
                {
                    "request": {
                        "project_root": str(empty),
                        "work_root": str(empty_roots.work_root),
                        "actor_task_id": "empty-owner",
                        "actor_host_id": "other-host",
                        "order": {"schema": "pinboard-live-order/v1", "expected_order": [], "requested_order": []},
                    }
                },
                mcp_execution.CancellationToken(),
            ).record
            assert isinstance(committed, contracts.OrderCommitted)
            fresh = SQLiteWorkStore(empty_roots.database_path).validated_snapshot()
            self.assertEqual((), committed.order)
            self.assertEqual(
                ("empty-owner", committed.history_id),
                (fresh.transition_receipts[-1].actor_task_id, int(fresh.transition_receipts[-1].history_id)),
            )
            original_state = store.validated_snapshot()
            self.assertEqual(
                current[::-1],
                tuple(item.item_id for item in store.read_overview_page(0, 25).items),
            )
            self.assertEqual(2, len(original_state.transition_receipts))

    def test_negotiated_tools_have_native_compatible_roots_and_wrapped_reads(self) -> None:
        executor = mcp_execution.BoundedExecutor(worker_count=1, unfinished_limit=1)
        self.addCleanup(executor.shutdown)
        server = mcp_server.create_server(
            executor,
            mcp_execution.Diagnostics(io.StringIO(), event_limit=4, line_limit=256),
        )

        def patterns(value: contracts.JsonSchemaValue) -> list[str]:
            if isinstance(value, dict):
                found = [pattern] if isinstance(pattern := value.get("pattern"), str) else []
                return found + [
                    pattern
                    for key, child in value.items()
                    if key not in {"const", "enum", "default", "examples"}
                    for pattern in patterns(child)
                ]
            if isinstance(value, list):
                return [pattern for child in value for pattern in patterns(child)]
            return []

        async def scenario() -> None:
            tools = await server.list_tools()
            declared = {value for name, value in vars(tool_names).items() if name.endswith("_TOOL")}
            self.assertEqual(declared, {tool.name for tool in tools})
            self.assertEqual(len(declared), len(tools))
            for tool in tools:
                with self.subTest(tool=tool.name):
                    self.assertEqual("object", tool.input_schema["type"])
                    self.assertFalse({"anyOf", "oneOf", "allOf"} & tool.input_schema.keys())
                    for schema in (tool.input_schema, tool.output_schema):
                        for pattern in patterns(schema):
                            self.assertFalse(
                                any(marker in pattern for marker in (r"\A", r"\z", "(?=", "(?!", "(?<=", "(?<!"))
                            )
            inspect_tool = next(tool for tool in tools if tool.name == mcp_server.ATTEMPT_INSPECT_TOOL)
            definitions = inspect_tool.input_schema["$defs"]
            pending = definitions["PendingOnAcceptedBase"]["properties"]
            self.assertEqual({"relation", "target_revision", "permissions"}, set(pending))
            self.assertEqual("object", pending["permissions"]["type"])
            self.assertEqual(
                {"relation", "target_revision", "cleanup_pending", "permissions"},
                set(definitions["IntegratedCandidate"]["required"]),
            )
            self.assertEqual({"relation", "target_revision"}, set(definitions["StaleTarget"]["required"]))
            temporary, project, roots = self._project()
            self.addCleanup(temporary.cleanup)
            result = await server.call_tool(
                mcp_server.ATTEMPT_AUTHORITY_TOOL,
                {
                    "request": {
                        "project_root": str(project),
                        "work_root": str(roots.work_root),
                        "operation": "status",
                        "attempt_id": "work-a-1",
                    }
                },
            )
            assert isinstance(result, CallToolResult) and isinstance(result.structured_content, dict)
            self.assertEqual("present", result.structured_content["status"])
            self.assertFalse(result.structured_content["state_changed"])
            common = {"project_root": str(project), "work_root": str(roots.work_root)}
            ordinary = await server.call_tool(
                mcp_server.ATTEMPT_INSPECT_TOOL,
                common | {"attempt_id": "work-a-1", "reconciliation": None},
            )
            assert isinstance(ordinary, CallToolResult) and isinstance(ordinary.structured_content, dict)
            self.assertEqual("ok", ordinary.structured_content["status"])
            reconciliation: dict[str, contracts.JsonValue] = {
                "target_revision": "target",
                "relation": "candidate-pending-on-accepted-base",
                "permissions": {
                    "source-checkout": "allowed",
                    "shared-work-root": "allowed",
                    "git-metadata": "allowed",
                },
            }
            accepted = await server.call_tool(
                mcp_server.ATTEMPT_INSPECT_TOOL,
                common | {"attempt_id": "missing-attempt", "reconciliation": reconciliation},
            )
            assert isinstance(accepted, CallToolResult) and isinstance(accepted.structured_content, dict)
            self.assertEqual("ATTEMPT_NOT_FOUND", accepted.structured_content["code"])
            malformed = await server.call_tool(
                mcp_server.ATTEMPT_INSPECT_TOOL,
                common
                | {
                    "attempt_id": "missing-attempt",
                    "reconciliation": reconciliation
                    | {"permissions": ["source-checkout", "shared-work-root", "git-metadata"]},
                },
            )
            assert isinstance(malformed, CallToolResult) and isinstance(malformed.structured_content, dict)
            self.assertEqual("ATTEMPT_INSPECT_INVALID", malformed.structured_content["code"])
            self.assertFalse(malformed.structured_content["state_changed"])
            self.assertEqual([], malformed.structured_content["changed_surfaces"])

        _run_async(scenario())

    def test_sdk_attempt_inspect_advertises_the_closed_sparse_permission_maps_it_accepts(self) -> None:
        temporary, project, roots = self._project()
        self.addCleanup(temporary.cleanup)
        executor = mcp_execution.BoundedExecutor(worker_count=1, unfinished_limit=1)
        self.addCleanup(executor.shutdown)
        created = mcp_server.create_server(
            executor, mcp_execution.Diagnostics(io.StringIO(), event_limit=4, line_limit=256)
        )
        common = {"project_root": str(project), "work_root": str(roots.work_root), "attempt_id": "missing-attempt"}

        async def scenario() -> None:
            async with Client(created) as client:
                listing = await client.list_tools()
                inspect = next(tool for tool in listing.tools if tool.name == mcp_server.ATTEMPT_INSPECT_TOOL)
                definitions = inspect.input_schema["$defs"]
                observations: tuple[dict[str, contracts.JsonValue], ...] = (
                    {"relation": "candidate-pending-on-accepted-base"},
                    {"relation": "candidate-pending-on-squash-equivalent-base"},
                    {"relation": "candidate-integrated", "cleanup_pending": True},
                )
                for definition, observation in zip(
                    ("PendingOnAcceptedBase", "PendingOnSquashEquivalentBase", "IntegratedCandidate"),
                    observations,
                    strict=True,
                ):
                    field = definitions[definition]["properties"]["permissions"]
                    self.assertEqual("object", field["type"])
                    allowed_keys = set(field["propertyNames"]["enum"])
                    maps: tuple[tuple[dict[str, contracts.JsonValue], bool], ...] = (
                        ({}, True),
                        ({"source-checkout": "allowed"}, True),
                        ({"git-metadata": "unknown", "shared-work-root": "denied"}, True),
                        ({"source_workspace": "allowed"}, False),
                    )
                    for permissions, valid in maps:
                        with self.subTest(observation=observation, permissions=permissions):
                            arguments = common | {
                                "reconciliation": observation
                                | {"target_revision": "observed-target", "permissions": permissions}
                            }
                            self.assertEqual(valid, set(permissions) <= allowed_keys)
                            result = await client.call_tool(mcp_server.ATTEMPT_INSPECT_TOOL, arguments)
                            assert isinstance(result.structured_content, dict)
                            self.assertEqual(
                                "ATTEMPT_NOT_FOUND" if valid else "ATTEMPT_INSPECT_INVALID",
                                result.structured_content["code"],
                            )
                            self.assertEqual("unchanged", result.structured_content["effect"])
                            self.assertFalse(result.structured_content["state_changed"])

        _run_async(scenario())

    def test_attempt_inspect_rejection_names_the_reconciliation_correction(self) -> None:
        executor = mcp_execution.BoundedExecutor(worker_count=1, unfinished_limit=1)
        self.addCleanup(executor.shutdown)
        server = mcp_server.create_server(
            executor,
            mcp_execution.Diagnostics(io.StringIO(), event_limit=4, line_limit=256),
        )
        temporary, project, roots = self._project()
        self.addCleanup(temporary.cleanup)
        common = {"project_root": str(project), "work_root": str(roots.work_root), "attempt_id": "work-a-1"}

        async def scenario() -> None:
            malformed: tuple[tuple[str, dict[str, contracts.JsonValue]], ...] = (
                (
                    "permissions",
                    {
                        "relation": "candidate-pending-on-accepted-base",
                        "permissions": {"git-metadata": "not-required"},
                    },
                ),
                ("cleanup_pending", {"relation": "candidate-integrated", "permissions": {}}),
                ("phase", {"relation": "target-stale", "phase": "refresh"}),
                ("permissions", {"relation": "diverged", "permissions": {"git-metadata": "allowed"}}),
            )
            for field, observation in malformed:
                with self.subTest(observation=observation):
                    result = await server.call_tool(
                        mcp_server.ATTEMPT_INSPECT_TOOL,
                        common | {"reconciliation": {"target_revision": "target"} | observation},
                    )
                    assert isinstance(result, CallToolResult) and isinstance(result.structured_content, dict)
                    content = result.structured_content
                    self.assertEqual("ATTEMPT_INSPECT_INVALID", content["code"])
                    self.assertEqual("unchanged", content["effect"])
                    self.assertEqual("correct-input", content["retry"])
                    self.assertFalse(content["state_changed"])
                    self.assertIn(field, str(content["message"]))
                    self.assertIn("reconciliation:null", str(content["message"]))

        _run_async(scenario())

    def test_advertised_schema_projection_preserves_strict_request_decoding(self) -> None:
        temporary, project, roots = self._project()
        self.addCleanup(temporary.cleanup)
        executor = mcp_execution.BoundedExecutor(worker_count=1, unfinished_limit=1)
        self.addCleanup(executor.shutdown)
        common = {"project_root": str(project), "work_root": str(roots.work_root)}

        async def scenario() -> None:
            server = mcp_server.create_server(
                executor,
                mcp_execution.Diagnostics(io.StringIO(), event_limit=4, line_limit=256),
            )
            accepted = await server.call_tool(
                mcp_server.ITEM_STATUS_TOOL, {"request": common | {"operation": "item", "item_id": "work-a"}}
            )
            invalid_path = await server.call_tool(
                mcp_server.ITEM_STATUS_TOOL, {"request": common | {"operation": "item", "item_id": ".."}}
            )
            invalid_identity = await server.call_tool(
                mcp_server.ACTIONS_TOOL,
                {"request": common | {"role": "worker", "lease_id": "lease ", "generation": 1}},
            )
            assert isinstance(accepted, CallToolResult) and isinstance(accepted.structured_content, dict)
            self.assertEqual("pinboard-item-status/v7", accepted.structured_content["schema"])
            for result, code in (
                (invalid_path, "ITEM_STATUS_INVALID"),
                (invalid_identity, "ACTIONS_INVALID"),
            ):
                assert isinstance(result, CallToolResult) and isinstance(result.structured_content, dict)
                self.assertEqual("rejected", result.structured_content["status"])
                self.assertEqual(code, result.structured_content["code"])

        _run_async(scenario())

    def test_definition_and_negative_review_tools_persist_and_reload_exact_facts(self) -> None:  # noqa: PLR0915 - complete persisted query and review journey
        temporary, project, roots = self._project()
        self.addCleanup(temporary.cleanup)
        executor = mcp_execution.BoundedExecutor(worker_count=1, unfinished_limit=1)
        self.addCleanup(executor.shutdown)
        server = mcp_server.create_server(
            executor,
            mcp_execution.Diagnostics(io.StringIO(), event_limit=4, line_limit=256),
        )
        explicit_roots = {"project_root": str(project), "work_root": str(roots.work_root)}
        brief = work_a_brief(project)
        review = msgspec.json.decode(
            needs_correction_review(brief), type=work_brief_models.WorkBriefReviewNeedsCorrection
        )

        async def call(tool: str, request: dict[str, contracts.JsonValue]) -> dict[str, contracts.JsonValue]:
            result = await server.call_tool(tool, {"request": {**explicit_roots, **request}})
            assert isinstance(result, CallToolResult) and isinstance(result.structured_content, dict)
            self.assertFalse(result.is_error)
            return result.structured_content

        async def scenario() -> None:  # noqa: PLR0915 - accepted full definition/history and review boundary journey
            current = await call(mcp_server.ITEM_DEFINITION_TOOL, {"operation": "current", "item_id": "work-c"})
            for number in (2, 3):
                definition = current["definition"]
                assert isinstance(definition, dict)
                revised = await call(
                    mcp_server.TRANSITION_TOOL,
                    {
                        "role": "project",
                        "actor_task_id": "revision-owner",
                        "actor_host_id": "local",
                        "receipt": {
                            "action_id": {"kind": "revise-item", "subject": "work-c"},
                            "subject_revision": str(current["item_subject_revision"]),
                        },
                        "payload": {
                            "schema": "pinboard-item-revision/v1",
                            "expected_revision": current["definition_revision"],
                            "expected_digest": current["definition_digest"],
                            "source_task": "revision-owner",
                            "reason": f"Clarify outcome {number}.",
                            "definition": {**definition, "objective": f"Observable outcome {number}."},
                        },
                    },
                )
                self.assertEqual("committed", revised["status"])
                current = await call(mcp_server.ITEM_DEFINITION_TOOL, {"operation": "current", "item_id": "work-c"})
            reopened = SQLiteWorkStore(roots.database_path)
            expected = queries.select_item_definition(reopened, WorkItemId("work-c"))
            self.assertEqual(msgspec.json.decode(msgspec.json.encode(expected)), current)
            first = await call(
                mcp_server.ITEM_DEFINITION_TOOL,
                {
                    "operation": "history",
                    "item_id": "work-c",
                    "limit": 2,
                    "before_revision": None,
                },
            )
            second = await call(
                mcp_server.ITEM_DEFINITION_TOOL,
                {
                    "operation": "history",
                    "item_id": "work-c",
                    "limit": 2,
                    "before_revision": first["next_before_revision"],
                },
            )
            first_rows = msgspec.convert(first, type=query_models.ItemDefinitionHistory).revisions
            second_rows = msgspec.convert(second, type=query_models.ItemDefinitionHistory).revisions
            self.assertEqual([3, 2], [row.revision for row in first_rows])
            self.assertEqual([1], [row.revision for row in second_rows])
            self.assertIsNone(second["next_before_revision"])
            self.assertEqual(first_rows[0].before_digest, first_rows[1].after_digest)
            self.assertEqual(first_rows[1].before_digest, second_rows[0].digest)
            self.assertEqual("revision-owner", first_rows[0].source_task)
            for page, cursor in ((first, None), (second, 2)):
                self.assertEqual(
                    msgspec.json.decode(
                        msgspec.json.encode(
                            queries.select_item_definition_history(
                                reopened,
                                WorkItemId("work-c"),
                                limit=2,
                                before_revision=cursor,
                            )
                        )
                    ),
                    page,
                )
            self.assertEqual(
                "ITEM_NOT_FOUND",
                (
                    await call(
                        mcp_server.ITEM_DEFINITION_TOOL,
                        {
                            "operation": "current",
                            "item_id": "missing",
                        },
                    )
                )["code"],
            )
            status_request: dict[str, contracts.JsonValue] = {"operation": "status", "brief_artifact_ref_id": 1}
            absent = await call(mcp_server.BRIEF_REVIEW_TOOL, status_request)
            self.assertEqual("pinboard-mcp-brief-review-result/v2", absent["schema"])
            self.assertEqual("no-needs-correction-evidence", absent["status"])
            self.assertNotIn("brief", absent)
            self.assertNotIn("current_definition", absent)
            self.assertEqual(brief.item_id, absent["item_id"])
            self.assertEqual(brief.accepted_scope.revision, absent["definition_revision"])
            self.assertEqual(brief.accepted_scope.digest, absent["definition_digest"])
            self.assertEqual(
                sha256(canonical_work_brief_bytes(brief)).hexdigest(),
                absent["accepted_brief_sha256"],
            )
            correction = absent["correction"]
            assert isinstance(correction, dict)
            self.assertIn("pinboard_brief_draft_export", str(correction["instruction"]))
            self.assertIn("pinboard_brief_publish_file", str(correction["instruction"]))
            before = reopened.validated_snapshot()
            map_path = roots.work_root / "views" / "map.html"
            publication_request: dict[str, contracts.JsonValue] = {
                "operation": "publish",
                "brief_artifact_ref_id": 1,
                "review": msgspec.to_builtins(review),
            }
            published = await call(mcp_server.BRIEF_REVIEW_TOOL, publication_request)
            self.assertEqual("committed", published["status"])
            self.assertEqual(
                ["immutable-artifact", "accepted-artifact-reference", "ledger"], published["changed_surfaces"]
            )
            found = await call(mcp_server.BRIEF_REVIEW_TOOL, status_request)
            self.assertEqual("pinboard-mcp-brief-review-result/v2", found["schema"])
            self.assertEqual("needs-correction", found["status"])
            self.assertNotIn("brief", found)
            self.assertNotIn("current_definition", found)
            self.assertEqual(msgspec.json.decode(needs_correction_review(brief)), found["review"])
            self.assertEqual(published["reference"], found["reference"])
            after = SQLiteWorkStore(roots.database_path).validated_snapshot()
            accepted_map = (map_path.read_bytes(), map_path.stat().st_ino, map_path.stat().st_mtime_ns)
            self.assertEqual(before.lifecycle.work_items, after.lifecycle.work_items)
            self.assertEqual(before.lifecycle.attempts, after.lifecycle.attempts)
            self.assertEqual(before.authority, after.authority)
            self.assertEqual("unchanged", (await call(mcp_server.BRIEF_REVIEW_TOOL, publication_request))["status"])
            self.assertEqual(accepted_map, (map_path.read_bytes(), map_path.stat().st_ino, map_path.stat().st_mtime_ns))
            self.assertEqual(after, SQLiteWorkStore(roots.database_path).validated_snapshot())
            latest = replace_struct(review, artifact_revision=2)
            publication_request["review"] = msgspec.to_builtins(latest)
            await call(mcp_server.BRIEF_REVIEW_TOOL, publication_request)
            latest_status = await call(mcp_server.BRIEF_REVIEW_TOOL, status_request)
            self.assertEqual(
                msgspec.json.decode(work_briefs.canonical_work_brief_review_needs_correction_bytes(latest)),
                latest_status["review"],
            )
            corrected = replace_struct(brief, artifact_revision=2, title="Corrected accepted brief")
            accepted_corrected = work_briefs.publish_work_brief(
                reopened, ArtifactRepository(roots), corrected, SQLITE_NOW
            )
            assert not isinstance(accepted_corrected, DecisionFailure)
            assert not isinstance(accepted_corrected, ArtifactAcceptanceFailure)
            assert not isinstance(accepted_corrected, ArtifactWriteFailure)
            assert not isinstance(accepted_corrected, PublishedArtifactRejected)
            assert not isinstance(accepted_corrected, work_brief_models.WorkBriefFailure)
            corrected_status = await call(
                mcp_server.BRIEF_REVIEW_TOOL,
                {
                    "operation": "status",
                    "brief_artifact_ref_id": int(accepted_corrected.reference.artifact_ref_id),
                },
            )
            self.assertEqual("no-needs-correction-evidence", corrected_status["status"])
            self.assertEqual(
                "WORK_BRIEF_INVALID",
                (
                    await call(
                        mcp_server.BRIEF_REVIEW_TOOL,
                        {
                            "operation": "status",
                            "brief_artifact_ref_id": 999,
                        },
                    )
                )["code"],
            )

        _run_async(scenario())

    def test_new_request_leaves_reject_before_roots_or_storage(self) -> None:
        roots: dict[str, contracts.JsonValue] = {"project_root": "/project", "work_root": "/work"}
        requests: tuple[
            tuple[
                str,
                Callable[
                    [dict[str, contracts.JsonValue], mcp_execution.CancellationToken],
                    mcp_execution.TypedOperationResult[contracts.ItemDefinitionResult]
                    | mcp_execution.TypedOperationResult[contracts.BriefReviewResult],
                ],
                dict[str, contracts.JsonValue],
                tuple[dict[str, contracts.JsonValue], ...],
            ],
            ...,
        ] = (
            (
                mcp_server.ITEM_DEFINITION_TOOL,
                mcp_reads._read_item_definition,
                {**roots, "operation": "current", "item_id": "item"},
                ({"limit": 1}, {"before_revision": None}),
            ),
            (
                mcp_server.ITEM_DEFINITION_TOOL,
                mcp_reads._read_item_definition,
                {**roots, "operation": "history", "item_id": "item", "limit": 1, "before_revision": None},
                (
                    {"limit": 0},
                    {"limit": 101},
                    {"limit": True},
                    {"limit": "1"},
                    {"before_revision": 0},
                    {"before_revision": True},
                ),
            ),
            (
                mcp_server.BRIEF_REVIEW_TOOL,
                mcp_reads._brief_review,
                {**roots, "operation": "status", "brief_artifact_ref_id": 1},
                ({"review": {}}, {"brief_artifact_ref_id": True}),
            ),
            (
                mcp_server.BRIEF_REVIEW_TOOL,
                mcp_reads._brief_review,
                {**roots, "operation": "publish", "brief_artifact_ref_id": 1, "review": {}},
                ({},),
            ),
        )
        for tool, handler, request, changes in requests:
            invalid: list[dict[str, contracts.JsonValue]] = [
                request,
                {"request": request, "unknown": True},
                {"request": {**request, "unknown": True}},
            ]
            invalid.extend({"request": {**request, **change}} for change in changes)
            for raw in invalid:
                with self.subTest(tool=tool, raw=raw), patch.object(mcp_common, "_resolve_durable") as resolve:
                    result = handler(raw, mcp_execution.CancellationToken())
                    self.assertEqual("rejected", mcp_execution.wire_content(result.record)["status"])
                    self.assertEqual([], mcp_execution.wire_content(result.record)["changed_surfaces"])
                    resolve.assert_not_called()

    def test_negative_review_rejections_and_irreversible_publication_aftermath(self) -> None:  # noqa: PLR0915 - rejection and immutable-publication fault matrix
        temporary, project, roots = self._project()
        self.addCleanup(temporary.cleanup)
        store = SQLiteWorkStore(roots.database_path)
        brief = work_a_brief(project)
        review = msgspec.json.decode(
            needs_correction_review(brief), type=work_brief_models.WorkBriefReviewNeedsCorrection
        )
        base: dict[str, contracts.JsonValue] = {
            "project_root": str(project),
            "work_root": str(roots.work_root),
            "operation": "publish",
            "brief_artifact_ref_id": 1,
        }
        before = store.validated_snapshot()
        for changed, expected in (
            (replace_struct(review, reviewer_task_id=brief.owner_task_id), "WORK_BRIEF_REVIEW_NOT_INDEPENDENT"),
            (replace_struct(review, accepted_brief_sha256="f" * 64), "WORK_BRIEF_REVIEW_STALE"),
            (replace_struct(review, checkpoint_sha256="f" * 64), "WORK_BRIEF_REVIEW_STALE"),
            (replace_struct(review, reviewed_authority_set_sha256="f" * 64), "WORK_BRIEF_REVIEW_STALE"),
            (replace_struct(review, checkpoint_id="other-checkpoint"), "WORK_BRIEF_REVIEW_INVALID"),
        ):
            result = mcp_reads._brief_review(
                {"request": {**base, "review": msgspec.to_builtins(changed)}}, mcp_execution.CancellationToken()
            )
            self.assertEqual(expected, mcp_execution.wire_content(result.record)["code"])
            self.assertEqual(before, store.validated_snapshot())
        local = replace_struct(
            brief,
            artifact_revision=2,
            checkpoint=work_brief_models.LocalCheckpoint(
                brief.checkpoint.checkpoint_id,
                brief.checkpoint.title,
                brief.checkpoint.architecture_impact,
                brief.checkpoint.outcome_description,
                brief.checkpoint.disposition,
                brief.checkpoint.acceptance_criteria,
                brief.checkpoint.verification,
                brief.checkpoint.deferrals,
            ),
            obligation_correspondence=(
                work_brief_models.ObligationCorrespondence(
                    "next-decision",
                    work_brief_models.CriterionObligationTarget(brief.checkpoint.acceptance_criteria[0].number),
                ),
            ),
        )
        published_local = work_briefs.publish_work_brief(store, ArtifactRepository(roots), local, SQLITE_NOW)
        assert not isinstance(published_local, DecisionFailure)
        assert not isinstance(published_local, ArtifactAcceptanceFailure)
        assert not isinstance(published_local, ArtifactWriteFailure)
        assert not isinstance(published_local, PublishedArtifactRejected)
        assert not isinstance(published_local, work_brief_models.WorkBriefFailure)
        for operation in ("status", "publish"):
            request: dict[str, contracts.JsonValue] = {
                **base,
                "operation": operation,
                "brief_artifact_ref_id": int(published_local.reference.artifact_ref_id),
            }
            if operation == "publish":
                request["review"] = msgspec.to_builtins(review)
            result = mcp_reads._brief_review({"request": request}, mcp_execution.CancellationToken())
            self.assertEqual("WORK_BRIEF_REVIEW_INVALID", mcp_execution.wire_content(result.record)["code"])
        raw: dict[str, contracts.JsonValue] = {"request": {**base, "review": msgspec.to_builtins(review)}}
        with patch.object(
            SQLiteWorkStore, "accept_artifact_reference", side_effect=WorkStoreError("acceptance unavailable")
        ):
            failed = mcp_reads._brief_review(raw, mcp_execution.CancellationToken())
        self.assertEqual("failed-after-publication", mcp_execution.wire_content(failed.record)["status"])
        self.assertEqual(["immutable-artifact"], mcp_execution.wire_content(failed.record)["changed_surfaces"])
        self.assertEqual("do-not-retry", mcp_execution.wire_content(failed.record)["retry"])
        second = replace_struct(review, artifact_revision=2)
        second_raw: dict[str, contracts.JsonValue] = {"request": {**base, "review": msgspec.to_builtins(second)}}
        with patch.object(
            SQLiteWorkStore,
            "accept_artifact_reference",
            return_value=DecisionFailure(
                DecisionFailureCode.ACTION_NOT_AVAILABLE,
                "Acceptance rejected.",
                None,
            ),
        ):
            rejected = mcp_reads._brief_review(second_raw, mcp_execution.CancellationToken())
        self.assertEqual("rejected", mcp_execution.wire_content(rejected.record)["status"])
        self.assertTrue(mcp_execution.wire_content(rejected.record)["state_changed"])
        self.assertEqual(["immutable-artifact"], mcp_execution.wire_content(rejected.record)["changed_surfaces"])
        adopted = mcp_reads._brief_review(raw, mcp_execution.CancellationToken())
        self.assertEqual(
            ["accepted-artifact-reference", "ledger"], mcp_execution.wire_content(adopted.record)["changed_surfaces"]
        )
        stable = store.validated_snapshot()
        different = replace_struct(review, reviewer_task_id="another-independent-reviewer")
        with self.assertRaises(UnexpectedToolError):
            executor = mcp_execution.BoundedExecutor(worker_count=1, unfinished_limit=1)
            self.addCleanup(executor.shutdown)
            server = mcp_server.create_server(
                executor,
                mcp_execution.Diagnostics(io.StringIO(), event_limit=2, line_limit=256),
            )
            _run_async(
                server.call_tool(
                    mcp_server.BRIEF_REVIEW_TOOL, {"request": {**base, "review": msgspec.to_builtins(different)}}
                )
            )
        self.assertEqual(stable, store.validated_snapshot())
        status = mcp_reads._brief_review(
            {"request": {**base, "operation": "status"}}, mcp_execution.CancellationToken()
        )
        self.assertEqual("needs-correction", mcp_execution.wire_content(status.record)["status"])
        selector = mcp_execution.wire_content(failed.record)["published_selector"]
        assert isinstance(selector, str)
        (roots.work_root / selector).write_bytes(b"{}\n")
        damaged = mcp_reads._brief_review(
            {"request": {**base, "operation": "status"}}, mcp_execution.CancellationToken()
        )
        self.assertEqual("ARTIFACT_BYTES_INVALID", mcp_execution.wire_content(damaged.record)["code"])
        self.assertEqual("do-not-retry", mcp_execution.wire_content(damaged.record)["retry"])

    def test_negative_review_post_link_sync_reports_publication_phase(self) -> None:
        temporary, project, roots = self._project()
        self.addCleanup(temporary.cleanup)
        review = msgspec.json.decode(
            needs_correction_review(work_a_brief(project)), type=work_brief_models.WorkBriefReviewNeedsCorrection
        )
        before = SQLiteWorkStore(roots.database_path).validated_snapshot()
        original_fsync = os.fsync

        def fail_after_link(descriptor: int) -> None:
            if any("brief-review-" in path.parent.name for path in roots.artifacts_root.rglob("1.json")):
                raise OSError("injected review directory sync failure")
            original_fsync(descriptor)

        with patch("pinboard.adapters.files.file_io.os.fsync", side_effect=fail_after_link):
            failed = call_native_tool(
                mcp_server.BRIEF_REVIEW_TOOL,
                {
                    "request": {
                        "project_root": str(project),
                        "work_root": str(roots.work_root),
                        "operation": "publish",
                        "brief_artifact_ref_id": 1,
                        "review": msgspec.to_builtins(review),
                    }
                },
            )
        self.assertEqual("failed-after-publication", failed["status"])
        self.assertEqual("ARTIFACT_PUBLICATION_FAILED", failed["code"])
        self.assertEqual(["immutable-artifact"], failed["changed_surfaces"])
        selector = failed["published_selector"]
        assert isinstance(selector, str)
        self.assertTrue((roots.work_root / selector).is_file())
        self.assertEqual(before, SQLiteWorkStore(roots.database_path).validated_snapshot())

    def test_independent_review_preserves_semantically_narrower_correspondence_as_blocking_evidence(self) -> None:
        temporary, project, roots = self._project()
        self.addCleanup(temporary.cleanup)
        brief = work_a_brief(project)
        checkpoint = brief.checkpoint
        assert isinstance(checkpoint, work_brief_models.CrossBoundaryCheckpoint)
        narrowed = replace_struct(
            brief,
            artifact_revision=2,
            obligation_correspondence=(
                work_brief_models.ObligationCorrespondence(
                    brief.obligation_correspondence[0].obligation_id,
                    work_brief_models.CriterionObligationTarget(checkpoint.acceptance_criteria[0].number),
                ),
            ),
        )
        published = work_briefs.publish_work_brief(
            SQLiteWorkStore(roots.database_path), ArtifactRepository(roots), narrowed, SQLITE_NOW
        )
        assert not isinstance(published, DecisionFailure)
        assert not isinstance(published, ArtifactAcceptanceFailure)
        assert not isinstance(published, ArtifactWriteFailure)
        assert not isinstance(published, PublishedArtifactRejected)
        assert not isinstance(published, work_brief_models.WorkBriefFailure)
        reference = published.reference
        review = msgspec.json.decode(
            needs_correction_review(narrowed), type=work_brief_models.WorkBriefReviewNeedsCorrection
        )
        semantic_review = replace_struct(
            review,
            findings=(
                work_brief_models.BlockingReviewFinding(
                    "narrowed-obligation",
                    "The selected criterion is semantically narrower than the accepted obligation.",
                    "The criterion proves the typed boundary but omits the obligation's complete publication contract.",
                    "Map the obligation to the complete contract or expand the criterion before requesting readiness.",
                ),
            ),
        )
        request: dict[str, contracts.JsonValue] = {
            "project_root": str(project),
            "work_root": str(roots.work_root),
            "operation": "publish",
            "brief_artifact_ref_id": int(reference.artifact_ref_id),
            "review": msgspec.to_builtins(semantic_review),
        }
        result = mcp_reads._brief_review({"request": request}, mcp_execution.CancellationToken())
        self.assertEqual(
            "committed", mcp_execution.wire_content(result.record)["status"], mcp_execution.wire_content(result.record)
        )
        status = mcp_reads._brief_review(
            {
                "request": {
                    "project_root": str(project),
                    "work_root": str(roots.work_root),
                    "operation": "status",
                    "brief_artifact_ref_id": int(reference.artifact_ref_id),
                }
            },
            mcp_execution.CancellationToken(),
        )
        self.assertEqual(
            "needs-correction",
            mcp_execution.wire_content(status.record)["status"],
            mcp_execution.wire_content(status.record),
        )
        returned_review = mcp_execution.wire_content(status.record)["review"]
        assert isinstance(returned_review, dict)
        findings = returned_review["findings"]
        assert isinstance(findings, (list, tuple))
        finding = findings[0]
        assert isinstance(finding, dict)
        self.assertEqual("narrowed-obligation", finding["finding_id"])
        self.assertIsNone(
            SQLiteWorkStore(roots.database_path).read_artifact_reference(
                work_models.ArtifactKind.EVIDENCE,
                f"{narrowed.attempt_id}-brief-review-{work_briefs.ready_review_key_sha256(narrowed)}",
                1,
            )
        )

    def test_request_envelopes_reject_mixed_fields_before_resources(self) -> None:
        roots: dict[str, contracts.JsonValue] = {"project_root": "/project", "work_root": "/work"}
        cases: tuple[
            tuple[
                Callable[
                    [dict[str, contracts.JsonValue], mcp_execution.CancellationToken],
                    mcp_execution.TypedOperationResult[contracts.ActionsResult]
                    | mcp_execution.TypedOperationResult[contracts.PreparationAuthorityResult]
                    | mcp_execution.TypedOperationResult[contracts.AttemptAuthorityResult]
                    | mcp_execution.TypedOperationResult[contracts.TransitionResult],
                ],
                dict[str, contracts.JsonValue],
                tuple[dict[str, contracts.JsonValue], ...],
            ],
            ...,
        ] = (
            (
                partial(mcp_reads._read_actions, profile=host_profiles.HostProfile.UNMEASURED),
                {**roots, "role": "project"},
                (
                    {"lease_id": None},
                    {"lease_id": "worker", "generation": 1},
                ),
            ),
            (
                partial(mcp_reads._read_actions, profile=host_profiles.HostProfile.UNMEASURED),
                {**roots, "role": "worker", "lease_id": "worker", "generation": 1},
                (
                    {"generation": True},
                    {"generation": "1"},
                    {"generation": 0},
                    {"lease_id": None},
                ),
            ),
            (
                mcp_mutations._preparation_authority,
                {**roots, "operation": "release", "item_id": "item", "lease_id": "lease", "generation": 1},
                (
                    {"ttl_seconds": 60},
                    {"actor_task_id": "project", "actor_host_id": "local"},
                ),
            ),
            (
                mcp_mutations._attempt_authority,
                {
                    **roots,
                    "operation": "renew",
                    "attempt_id": "attempt",
                    "lease_id": "lease",
                    "generation": 1,
                    "ttl_seconds": 60,
                },
                (
                    {"actor_task_id": "project", "actor_host_id": "local"},
                    {"ttl_seconds": None},
                    {"ttl_seconds": 0},
                ),
            ),
            (
                mcp_mutations._transition,
                {
                    **roots,
                    "role": "project",
                    "receipt": {"action_id": {"kind": "pause", "subject": "attempt"}, "subject_revision": "1"},
                    "payload": {"reason": "Pause.", "unblocker": HOLD_UNBLOCKER},
                    "actor_task_id": "project",
                    "actor_host_id": "local",
                },
                (
                    {"role": "observer"},
                    {"lease_id": "worker", "generation": 1},
                    {"actor_host_id": None},
                ),
            ),
        )
        for handler, request, changes in cases:
            unknown_inner: dict[str, contracts.JsonValue] = {**request, "unknown": True}
            invalid: list[dict[str, contracts.JsonValue]] = [
                request,
                {"request": request, "unknown": True},
                {"request": unknown_inner},
            ]
            for change in changes:
                inner: dict[str, contracts.JsonValue] = {**request, **change}
                invalid.append({"request": inner})
            for raw in invalid:
                with (
                    self.subTest(raw=raw),
                    patch.object(mcp_common, "_resolve_durable") as resolve,
                    patch.object(mcp_reads, "resolve_source_checkout_root") as read_source,
                    patch.object(mcp_mutations, "resolve_source_checkout_root") as mutation_source,
                    patch.object(mcp_mutations, "resolve_checkout_roots") as mutation_roots,
                ):
                    result = handler(raw, mcp_execution.CancellationToken())
                    content = mcp_execution.wire_content(result.record)
                    self.assertEqual("rejected", content["status"])
                    self.assertFalse(content["state_changed"])
                    self.assertEqual([], content["changed_surfaces"])
                    resolve.assert_not_called()
                    read_source.assert_not_called()
                    mutation_source.assert_not_called()
                    mutation_roots.assert_not_called()

    def _project(self, *, committed_base: bool = False) -> tuple[tempfile.TemporaryDirectory[str], Path, DurableRoots]:
        """Initialize work-a; a committed base checks out its branch on a real commit that the attempt binds."""

        temporary = tempfile.TemporaryDirectory()
        project = Path(temporary.name).resolve()
        subprocess.run(("git", "init", "--quiet", str(project)), check=True)
        roots = resolve_durable_roots(project)
        initialize_database(roots, SQLITE_NOW)
        brief = work_a_brief(project)
        if committed_base:
            subprocess.run(("git", "-C", str(project), "checkout", "-b", brief.branch), check=True, capture_output=True)
            subprocess.run(
                (
                    "git",
                    "-C",
                    str(project),
                    "-c",
                    "user.name=MCP test",
                    "-c",
                    "user.email=mcp@example.invalid",
                    "commit",
                    "--allow-empty",
                    "-m",
                    "Accepted base",
                ),
                check=True,
                capture_output=True,
            )
            base = subprocess.run(
                ("git", "-C", str(project), "rev-parse", "HEAD"), check=True, capture_output=True, text=True
            ).stdout.strip()
            brief = replace_struct(brief, base_revision=base)
        brief_bytes = canonical_work_brief_bytes(brief)
        publication = ArtifactRepository(roots).publish(
            NewArtifact(work_models.ArtifactKind.BRIEF, "work-a-brief", 1, ".opaque", brief_bytes)
        )
        assert isinstance(publication, ArtifactPublication)
        published = publication.reference
        state = complete_sqlite_state()
        observed_at = datetime.now(UTC)
        authority = replace(
            state.authority,
            attempt_leases=tuple(
                replace(lease, acquired_at=observed_at, expires_at=observed_at + timedelta(minutes=5))
                for lease in state.authority.attempt_leases
            ),
        )
        prior_reference = state.artifact_references[0]
        brief_reference = stored_state.ArtifactReference(
            prior_reference.artifact_ref_id,
            published.key,
            published.revision,
            published.kind,
            published.selector,
            published.content_sha256,
            published.size_bytes,
            prior_reference.accepted_revision,
            prior_reference.created_at,
            prior_reference.owners,
        )
        lifecycle = replace(
            state.lifecycle,
            attempts=tuple(
                replace(value, base_revision=brief.base_revision)
                if str(value.attempt_id) == brief.attempt_id
                else value
                for value in state.lifecycle.attempts
            ),
        )
        initialize_store(
            SQLiteWorkStore(roots.database_path),
            replace(
                state,
                lifecycle=lifecycle,
                artifact_references=(brief_reference, *state.artifact_references[1:]),
                authority=authority,
            ),
        )
        return temporary, project, roots

    def test_native_reads_only_the_exact_selected_initialized_root(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory).resolve()
            subprocess.run(("git", "init", "--quiet", str(project)), check=True)
            selected = project / ".codex" / "pinboard"
            selected.parent.mkdir()
            initialize_database(resolve_durable_roots(project, selected), SQLITE_NOW)
            before = (selected / "state.sqlite3").read_bytes()
            self.assertEqual(selected, mcp_common._require_initialized_durable(project, selected).work_root)
            default = project / ".pinboard"
            with self.assertRaisesRegex(ValueError, f"unavailable at {default}"):
                mcp_common._require_initialized_durable(project, default)
            initialize_database(resolve_durable_roots(project), SQLITE_NOW)
            self.assertEqual(default, mcp_common._require_initialized_durable(project, default).work_root)
            self.assertEqual(before, (selected / "state.sqlite3").read_bytes())

    def test_stdio_authority_and_transition_tools_persist_exact_lifecycle_results(self) -> None:
        temporary, project, roots = self._project()
        self.addCleanup(temporary.cleanup)
        parameters = StdioServerParameters(command=sys.executable, args=("-m", "pinboard.mcp"))

        async def scenario() -> tuple[CallToolResult, ...]:
            async with (
                stdio_client(parameters) as streams,
                ClientSession(*streams) as session,
            ):
                await session.initialize()
                preparation_status = await session.call_tool(
                    mcp_server.PREPARATION_AUTHORITY_TOOL,
                    _mcp_arguments(
                        mcp_server.PREPARATION_AUTHORITY_TOOL,
                        {
                            "project_root": str(project),
                            "work_root": str(roots.work_root),
                            "operation": "status",
                            "item_id": "work-c",
                        },
                    ),
                )
                preparation_start = await session.call_tool(
                    mcp_server.PREPARATION_AUTHORITY_TOOL,
                    _mcp_arguments(
                        mcp_server.PREPARATION_AUTHORITY_TOOL,
                        {
                            "project_root": str(project),
                            "work_root": str(roots.work_root),
                            "operation": "start",
                            "item_id": "work-c",
                            "task_id": "preparer-task",
                            "host_id": "local",
                            "ttl_seconds": 600,
                        },
                    ),
                )
                started = preparation_start.structured_content
                if not isinstance(started, dict):
                    raise AssertionError("Preparation start did not return structured content.")
                preparation_renew = await session.call_tool(
                    mcp_server.PREPARATION_AUTHORITY_TOOL,
                    _mcp_arguments(
                        mcp_server.PREPARATION_AUTHORITY_TOOL,
                        {
                            "project_root": str(project),
                            "work_root": str(roots.work_root),
                            "operation": "renew",
                            "item_id": "work-c",
                            "lease_id": started["lease_id"],
                            "generation": started["generation"],
                            "ttl_seconds": 1200,
                        },
                    ),
                )
                renewed = preparation_renew.structured_content
                if not isinstance(renewed, dict):
                    raise AssertionError("Preparation renewal did not return structured content.")
                preparation_release = await session.call_tool(
                    mcp_server.PREPARATION_AUTHORITY_TOOL,
                    _mcp_arguments(
                        mcp_server.PREPARATION_AUTHORITY_TOOL,
                        {
                            "project_root": str(project),
                            "work_root": str(roots.work_root),
                            "operation": "release",
                            "item_id": "work-c",
                            "lease_id": renewed["lease_id"],
                            "generation": renewed["generation"],
                        },
                    ),
                )
                attempt_status = await session.call_tool(
                    mcp_server.ATTEMPT_AUTHORITY_TOOL,
                    _mcp_arguments(
                        mcp_server.ATTEMPT_AUTHORITY_TOOL,
                        {
                            "project_root": str(project),
                            "work_root": str(roots.work_root),
                            "operation": "status",
                            "attempt_id": "work-a-1",
                        },
                    ),
                )
                invalid_payload = await session.call_tool(
                    mcp_server.TRANSITION_TOOL,
                    _mcp_arguments(
                        mcp_server.TRANSITION_TOOL,
                        {
                            "project_root": str(project),
                            "work_root": str(roots.work_root),
                            "role": "project",
                            "receipt": {
                                "action_id": {"kind": "pause", "subject": "work-a-1"},
                                "subject_revision": "8",
                            },
                            "payload": {"reason": "Invalid leaf.", "unknown": True, "unblocker": HOLD_UNBLOCKER},
                            "actor_task_id": "project-task",
                            "actor_host_id": "local",
                        },
                    ),
                )
                transition = await session.call_tool(
                    mcp_server.TRANSITION_TOOL,
                    _mcp_arguments(
                        mcp_server.TRANSITION_TOOL,
                        {
                            "project_root": str(project),
                            "work_root": str(roots.work_root),
                            "role": "project",
                            "receipt": {
                                "action_id": {"kind": "pause", "subject": "work-a-1"},
                                "subject_revision": "8",
                            },
                            "payload": {
                                "reason": "Pause through the MCP lifecycle boundary.",
                                "unblocker": HOLD_UNBLOCKER,
                            },
                            "actor_task_id": "project-task",
                            "actor_host_id": "local",
                        },
                    ),
                )
                stale = await session.call_tool(
                    mcp_server.TRANSITION_TOOL,
                    _mcp_arguments(
                        mcp_server.TRANSITION_TOOL,
                        {
                            "project_root": str(project),
                            "work_root": str(roots.work_root),
                            "role": "project",
                            "receipt": {
                                "action_id": {"kind": "pause", "subject": "work-a-1"},
                                "subject_revision": "8",
                            },
                            "payload": {"reason": "This stale receipt must not commit.", "unblocker": HOLD_UNBLOCKER},
                            "actor_task_id": "project-task",
                            "actor_host_id": "local",
                        },
                    ),
                )
                return (
                    preparation_status,
                    preparation_start,
                    preparation_renew,
                    preparation_release,
                    attempt_status,
                    invalid_payload,
                    transition,
                    stale,
                )

        results = _run_async(scenario())
        for result in results:
            self.assertFalse(result.is_error)
            self.assertIsInstance(result.structured_content, dict)
        contents = tuple(result.structured_content for result in results)
        self.assertEqual("absent", contents[0]["status"])
        self.assertEqual(("committed", "committed", "committed"), tuple(value["status"] for value in contents[1:4]))
        self.assertEqual((1, 1, 2), tuple(value["generation"] for value in contents[1:4]))
        self.assertEqual("released", contents[3]["authority_status"])
        self.assertEqual("present", contents[4]["status"])
        self.assertEqual("rejected", contents[5]["status"])
        self.assertEqual("TRANSITION_INPUT_INVALID", contents[5]["code"])
        self.assertIn(contents[6]["status"], {"committed", "committed-with-warning"})
        self.assertEqual("rejected", contents[7]["status"])
        self.assertFalse(contents[7]["state_changed"])

        reopened = SQLiteWorkStore(roots.database_path)
        preparation = reopened.read_preparation_authority_status(WorkItemId("work-c"))
        self.assertIsNotNone(preparation)
        assert preparation is not None
        self.assertEqual("released", preparation.status.value)
        attempt = reopened.read_attempt_context(AttemptId("work-a-1"))
        self.assertIsInstance(attempt, query_models.NonterminalAttemptContextFacts)
        assert isinstance(attempt, query_models.NonterminalAttemptContextFacts)
        self.assertEqual("paused", attempt.state.value)

    def test_review_submission_expired_during_publication_preserves_artifact_without_ledger_commit(self) -> None:
        with patch(f"{__name__}.datetime") as fixture_clock:
            fixture_clock.now.return_value = SQLITE_NOW
            temporary, project, roots = self._project(committed_base=True)
        self.addCleanup(temporary.cleanup)
        candidate = lifecycle_artifacts.read_working_tree_candidate(project).identity
        store = SQLiteWorkStore(roots.database_path)
        before = store.validated_snapshot()
        original_publish = ArtifactRepository.publish
        publication: ArtifactPublication | None = None
        decision_time = SQLITE_NOW

        def publish_then_expire(repository: ArtifactRepository, artifact: NewArtifact) -> ArtifactPublication:
            nonlocal publication, decision_time
            published = original_publish(repository, artifact)
            assert isinstance(published, ArtifactPublication)
            publication = published
            decision_time = SQLITE_NOW + timedelta(minutes=5, seconds=1)
            return published

        def current_time(_timezone: timezone) -> datetime:
            return decision_time

        with (
            patch.object(mcp_mutations, "datetime") as clock,
            patch.object(ArtifactRepository, "publish", publish_then_expire),
            patch.object(
                mcp_mutations,
                "resolve_checkout_roots",
                wraps=mcp_mutations.resolve_checkout_roots,
            ) as resolve_source,
        ):
            clock.now.side_effect = current_time
            result = mcp_mutations._transition(
                {
                    "request": {
                        "project_root": str(project),
                        "work_root": str(roots.work_root),
                        "role": "worker",
                        "receipt": {
                            "action_id": {"kind": "submit-review", "subject": "work-a-1"},
                            "subject_revision": "8",
                        },
                        "payload": {"candidate": candidate},
                        "lease_id": "attempt-lease-a",
                        "generation": 3,
                    }
                },
                mcp_execution.CancellationToken(),
            )
        resolve_source.assert_called_once_with(project)
        content = mcp_execution.wire_content(result.record)
        self.assertEqual("failed-after-publication", content["status"], content)
        self.assertEqual("committed", content["effect"])
        self.assertEqual("do-not-retry", content["retry"])
        self.assertEqual(["immutable-artifact"], content["changed_surfaces"])
        self.assertIn("pinboard_attempt_inspect", str(content["continuation"]))
        self.assertEqual(before, SQLiteWorkStore(roots.database_path).validated_snapshot())
        assert publication is not None
        self.assertTrue(publication.created)
        self.assertEqual(
            [{"field": "published_artifact_selector", "value": publication.reference.selector}],
            content["observed"],
        )
        self.assertEqual(
            publication.reference.size_bytes, len((roots.work_root / publication.reference.selector).read_bytes())
        )

    def test_stdio_ordinary_lifecycle_reloads_proposal_activation_submission_and_correction(self) -> None:  # noqa: PLR0915 - one installed lifecycle journey
        temporary, project, roots = self._project()
        self.addCleanup(temporary.cleanup)

        def git(*arguments: str) -> str:
            return subprocess.run(
                (
                    "git",
                    "-C",
                    str(project),
                    "-c",
                    "user.name=MCP test",
                    "-c",
                    "user.email=mcp@example.invalid",
                    *arguments,
                ),
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()

        (project / ".git" / "info" / "exclude").write_text(".pinboard/\n", encoding="utf-8")
        git("config", "diff.external", "/usr/bin/true")
        (project / "product.txt").write_text("Accepted base\n", encoding="utf-8")
        git("add", "product.txt", "architecture.md")
        git("commit", "-m", "Accepted base")
        base = git("rev-parse", "HEAD")
        branch = git("branch", "--show-current")
        common: dict[str, contracts.JsonValue] = {"project_root": str(project), "work_root": str(roots.work_root)}
        actor: dict[str, contracts.JsonValue] = {"actor_task_id": "coordinator", "actor_host_id": "local"}

        def reloaded_state(expected: str) -> stored_state.StoredWorkState:
            snapshot = SQLiteWorkStore(roots.database_path).validated_snapshot()
            item = next(row for row in snapshot.lifecycle.work_items if row.item_id == WorkItemId("proposal-1"))
            self.assertEqual(expected, item.state.value)
            return snapshot

        async def scenario() -> None:  # noqa: PLR0915 - ordered real client effects
            parameters = StdioServerParameters(command=sys.executable, args=("-m", "pinboard.mcp"))
            async with stdio_client(parameters) as streams, ClientSession(*streams) as session:
                await session.initialize()

                async def call(tool: str, arguments: dict[str, contracts.JsonValue]) -> dict[str, contracts.JsonValue]:
                    result = await session.call_tool(tool, _mcp_arguments(tool, common | arguments))
                    if result.is_error or not isinstance(result.structured_content, dict):
                        raise AssertionError(f"{tool} returned {result}")
                    content = result.structured_content
                    if content.get("status") == "rejected":
                        raise AssertionError(f"{tool} rejected {content}")
                    return content

                async def transition(
                    kind: str,
                    subject: str,
                    role: str,
                    authority: dict[str, contracts.JsonValue],
                    payload: dict[str, contracts.JsonValue],
                ) -> dict[str, contracts.JsonValue]:
                    discovered = await call(
                        mcp_server.ACTIONS_TOOL,
                        {
                            "role": role,
                            "action_id": {"kind": kind, "subject": subject},
                            **({} if role == "project" else authority),
                        },
                    )
                    actions = discovered["actions"]
                    if not isinstance(actions, list) or len(actions) != 1 or not isinstance(actions[0], dict):
                        raise AssertionError(f"Missing exact {kind} action: {discovered}")
                    selected = actions[0]
                    invocation = selected["invocation"]
                    assert isinstance(invocation, dict)
                    tool, arguments = invocation["tool"], invocation["arguments"]
                    assert isinstance(tool, str) and isinstance(arguments, dict)
                    request = arguments["request"]
                    assert isinstance(request, dict)
                    request["payload"] = payload
                    if role == "project":
                        request.update(authority)
                    before = SQLiteWorkStore(roots.database_path).validated_snapshot()
                    receipt = request["receipt"]
                    assert isinstance(receipt, dict)
                    invalid_requests: tuple[dict[str, contracts.JsonValue], ...] = (
                        {**request, "receipt": {**receipt, "subject_revision": 1}},
                        {**request, "role": "observer"},
                        {key: value for key, value in request.items() if key != "payload"},
                    )
                    for invalid_request in invalid_requests:
                        refused = await session.call_tool(tool, {"request": invalid_request})
                        self.assertTrue(
                            refused.is_error
                            or (
                                isinstance(refused.structured_content, dict)
                                and refused.structured_content.get("status") == "rejected"
                            ),
                            refused,
                        )
                        self.assertEqual(before, SQLiteWorkStore(roots.database_path).validated_snapshot())
                    result = await session.call_tool(tool, arguments)
                    assert not result.is_error and isinstance(result.structured_content, dict)
                    self.assertEqual("committed", result.structured_content["status"])
                    return result.structured_content

                await call(mcp_server.PROPOSAL_CREATE_TOOL, {"proposal": proposal_input(), **actor})
                reloaded_state("ready")
                prepared = await call(
                    mcp_server.PREPARATION_AUTHORITY_TOOL,
                    {
                        "operation": "start",
                        "item_id": "proposal-1",
                        "task_id": "coordinator",
                        "host_id": "local",
                        "ttl_seconds": 600,
                    },
                )
                preparation: dict[str, contracts.JsonValue] = {
                    "lease_id": prepared["lease_id"],
                    "generation": prepared["generation"],
                }
                await call(
                    mcp_server.PREPARATION_AUTHORITY_TOOL,
                    {
                        "operation": "renew",
                        "item_id": "proposal-1",
                        "ttl_seconds": 1200,
                        **preparation,
                    },
                )
                template = work_c_brief()
                checkpoint = template.checkpoint
                assert isinstance(checkpoint, work_brief_models.LocalCheckpoint)
                revision = prepared["definition_revision"]
                digest = prepared["definition_digest"]
                assert isinstance(revision, int) and isinstance(digest, str)
                brief = replace_struct(
                    template,
                    item_id="proposal-1",
                    attempt_id="proposal-1-1",
                    owner_task_id="coordinator",
                    branch=branch,
                    base_revision=base,
                    accepted_scope=work_brief_models.AcceptedScope(revision, digest),
                    checkpoint=replace_struct(
                        checkpoint,
                        architecture_impact=work_brief_models.NoArchitectureImpact(
                            "One local consumer keeps its ownership."
                        ),
                        verification=(
                            replace_struct(
                                checkpoint.verification[0],
                                authorization_basis=work_brief_models.AcceptedScopeAuthorization(
                                    "proposal-1", revision
                                ),
                            ),
                        ),
                    ),
                    obligation_correspondence=(
                        work_brief_models.ObligationCorrespondence(
                            "sqlite-persistence",
                            work_brief_models.CriterionObligationTarget(checkpoint.acceptance_criteria[0].number),
                        ),
                    ),
                )
                publication = await call(mcp_server.BRIEF_PUBLISH_TOOL, {"brief": msgspec.to_builtins(brief)})
                reference = publication["reference"]
                assert isinstance(reference, dict)
                await call(
                    mcp_server.ARTIFACT_VERIFY_TOOL,
                    {
                        "artifact_ref_id": reference["artifact_ref_id"],
                        "selector": reference["selector"],
                        "sha256": reference["sha256"],
                        "size_bytes": reference["size_bytes"],
                    },
                )
                await transition(
                    "activate",
                    "proposal-1",
                    "preparer",
                    preparation,
                    {"brief_artifact_ref_id": reference["artifact_ref_id"]},
                )
                reloaded_state("active")
                discovery = await call(
                    mcp_server.ACTIONS_TOOL,
                    {"role": "project", "action_id": {"kind": "dispatch", "subject": "proposal-1-1"}},
                )
                dispatch_actions = discovery["actions"]
                assert isinstance(dispatch_actions, list) and isinstance(dispatch_actions[0], dict)
                invocation = dispatch_actions[0]["invocation"]
                assert isinstance(invocation, dict)
                tool, arguments = invocation["tool"], invocation["arguments"]
                assert isinstance(tool, str) and isinstance(arguments, dict)
                dispatch = arguments["dispatch"]
                assert isinstance(dispatch, dict)
                self.assertIsNone(dispatch["kind"])
                dispatch.update(
                    {
                        "kind": "ordinary",
                        "checkpoint_id": checkpoint.checkpoint_id,
                        "prompt": None,
                        "environment": {
                            "schema": "pinboard-dispatch/v2",
                            "runtime": "codex",
                            "background": False,
                            "checkout": str(project),
                            "branch": branch,
                            "starting_revision": base,
                            "host_id": "local",
                            "fresh_context": True,
                            "lease_ttl_seconds": 3600,
                            "permissions": ["repository-read", "repository-write"],
                        },
                    }
                )
                dispatched = await session.call_tool(tool, arguments)
                assert not dispatched.is_error and isinstance(dispatched.structured_content, dict)
                self.assertEqual("ready", dispatched.structured_content["status"], dispatched.structured_content)
                acquired = await call(
                    mcp_server.ATTEMPT_AUTHORITY_TOOL,
                    {
                        "operation": "acquire",
                        "attempt_id": "proposal-1-1",
                        "task_id": "worker",
                        "host_id": "local",
                        "ttl_seconds": 600,
                    },
                )
                worker: dict[str, contracts.JsonValue] = {
                    "lease_id": acquired["lease_id"],
                    "generation": acquired["generation"],
                }
                await call(
                    mcp_server.ATTEMPT_AUTHORITY_TOOL,
                    {
                        "operation": "renew",
                        "attempt_id": "proposal-1-1",
                        "ttl_seconds": 1200,
                        **worker,
                    },
                )
                (project / "product.txt").write_text("Observable candidate\n", encoding="utf-8")
                git("add", "product.txt")
                git("commit", "-m", "Observable candidate")
                candidate = git("rev-parse", "HEAD")
                self.assertEqual("", git("status", "--porcelain"))
                await transition("submit-review", "proposal-1-1", "worker", worker, {"candidate": candidate})
                snapshot = reloaded_state("review")
                attempt = next(
                    row for row in snapshot.lifecycle.attempts if row.attempt_id == AttemptId("proposal-1-1")
                )
                self.assertEqual(candidate, attempt.candidate_revision)
                evidence = candidate_evidence.read_candidate_evidence(
                    roots.work_root,
                    SQLiteWorkStore(roots.database_path),
                    AttemptId("proposal-1-1"),
                    candidate,
                )
                assert not isinstance(evidence, DecisionFailure)
                self.assertIn(b"+Observable candidate", evidence.snapshot.diff)
                self.assertEqual(
                    query_models.CandidateLineage.COMMIT_CURRENT,
                    candidate_evidence.observe_candidate_lineage(project, evidence),
                )
                inspected = await call(
                    mcp_server.ATTEMPT_INSPECT_TOOL,
                    {"attempt_id": "proposal-1-1", "reconciliation": None},
                )
                continuation = inspected["continuation"]
                assert isinstance(continuation, dict)
                self.assertEqual("review", continuation["state"])
                await call(
                    mcp_server.ATTEMPT_AUTHORITY_TOOL,
                    {
                        "operation": "release",
                        "attempt_id": "proposal-1-1",
                        **worker,
                    },
                )
                corrected = await transition(
                    "return-for-correction",
                    "proposal-1-1",
                    "project",
                    actor,
                    {"reason": "Correct the reviewed candidate."},
                )
                snapshot = reloaded_state("active")
                retained = SQLiteWorkStore(roots.database_path).read_attempt_authority_status(AttemptId("proposal-1-1"))
                assert retained is not None and isinstance(acquired["generation"], int)
                self.assertGreater(retained.generation, acquired["generation"])
                self.assertIsNone(
                    next(
                        row for row in snapshot.lifecycle.attempts if row.attempt_id == AttemptId("proposal-1-1")
                    ).candidate_revision
                )
                self.assertIsNotNone(corrected["history_id"])
                reacquired = await call(
                    mcp_server.ATTEMPT_AUTHORITY_TOOL,
                    {
                        "operation": "acquire",
                        "attempt_id": "proposal-1-1",
                        "task_id": "correction-worker",
                        "host_id": "local",
                        "ttl_seconds": 600,
                    },
                )
                assert isinstance(reacquired["generation"], int)
                self.assertGreater(reacquired["generation"], retained.generation)

        _run_async(scenario())

    def test_transition_decoder_rejects_mismatched_role_and_payload_before_effect(self) -> None:
        raw: dict[str, contracts.JsonValue] = {
            "project_root": "/project",
            "work_root": "/work",
            "role": "project",
            "receipt": {
                "action_id": {"kind": "pause", "subject": "attempt-1"},
                "subject_revision": "7",
            },
            "payload": {"reason": "Pause for correction.", "unblocker": HOLD_UNBLOCKER},
            "actor_task_id": "project-task",
            "actor_host_id": "local",
        }
        request = contracts.decode_transition_request({"request": raw})
        self.assertIsInstance(request, contracts.ProjectTransitionRequest)
        self.assertIsInstance(request.payload, contracts.action_models.PlainPauseInputPayload)

        wrong_role: dict[str, contracts.JsonValue] = {**raw, "role": "worker"}
        unknown_payload: dict[str, contracts.JsonValue] = {
            **raw,
            "payload": {"reason": "Pause for correction.", "unknown": True, "unblocker": HOLD_UNBLOCKER},
        }
        advisory: dict[str, contracts.JsonValue] = {
            **raw,
            "receipt": {
                "action_id": {"kind": "continue", "subject": "attempt-1"},
                "subject_revision": "7",
            },
        }
        retired_completion: dict[str, contracts.JsonValue] = {
            "project_root": "/project",
            "work_root": "/work",
            "role": "project",
            "receipt": {"action_id": {"kind": "complete", "subject": "attempt-1"}, "subject_revision": "1"},
            "actor_task_id": "owner",
            "actor_host_id": "host",
            "payload": {
                "schema": "pinboard-covered-completion/v1",
                "candidate": "candidate",
                "evidence": "accepted",
                "reviewer_task_id": "reviewer",
                "result_sha256": "a" * 64,
                "review_sha256": "b" * 64,
                "packages": [
                    {
                        "history_id": 1,
                        "package_sha256": "c" * 64,
                        "disposition": "revalidated",
                        "evidence": "checked",
                    }
                ],
            },
        }
        for invalid in (wrong_role, unknown_payload, advisory, retired_completion):
            with self.subTest(invalid=invalid), self.assertRaises((msgspec.ValidationError, ValueError)):
                contracts.decode_transition_request({"request": invalid})
        with (
            patch.object(mcp_mutations, "resolve_checkout_roots") as resolve_source,
            patch.object(mcp_common, "_resolve_durable") as resolve_durable,
        ):
            for invalid in (unknown_payload, retired_completion):
                with self.subTest(transition=invalid):
                    rejected = mcp_mutations._transition(
                        {"request": invalid},
                        mcp_execution.CancellationToken(),
                    )
                    self.assertEqual("rejected", rejected.record.status)
                    content = mcp_execution.wire_content(rejected.record)
                    self.assertEqual("TRANSITION_INPUT_INVALID", content["code"])
                    self.assertEqual(("unchanged", []), (content["effect"], content["changed_surfaces"]))
            resolve_source.assert_not_called()
            resolve_durable.assert_not_called()

    def test_transition_decoder_covers_each_advertised_leaf_with_positive_and_negative_payloads(self) -> None:
        for raw in _representative_transition_requests():
            with self.subTest(receipt=raw["receipt"], payload=raw["payload"]):
                payload = raw["payload"]
                assert isinstance(payload, dict)
                decoded = contracts.decode_transition_request({"request": raw})
                self.assertIsInstance(decoded.payload, msgspec.Struct)
                with self.assertRaises((msgspec.ValidationError, ValueError)):
                    contracts.decode_transition_request(
                        {"request": {**raw, "payload": {**payload, "unexpected": True}}}
                    )
                with self.assertRaises((msgspec.ValidationError, ValueError)):
                    contracts.decode_transition_request({"request": {**raw, "role": "observer"}})
                if payload.get("schema") == "pinboard-candidate-declaration/v1":
                    invalid_payloads: tuple[dict[str, contracts.JsonValue], ...] = (
                        {**payload, "schema": "unknown"},
                        {**payload, "excluded_untracked_paths": ["../outside"]},
                    )
                    for invalid in invalid_payloads:
                        with self.assertRaises((msgspec.ValidationError, ValueError)):
                            contracts.decode_transition_request({"request": {**raw, "payload": invalid}})

    def test_registered_transition_schema_advertises_exactly_the_decoder_leaves(self) -> None:
        executor = mcp_execution.BoundedExecutor(worker_count=1, unfinished_limit=1)
        self.addCleanup(executor.shutdown)
        server = mcp_server.create_server(
            executor,
            mcp_execution.Diagnostics(io.StringIO(), event_limit=4, line_limit=256),
        )
        tools = _run_async(server.list_tools())
        schema = next(tool for tool in tools if tool.name == mcp_server.TRANSITION_TOOL).input_schema
        definitions = schema["$defs"]

        def resolve(reference: contracts.JsonSchemaValue) -> tuple[str, dict[str, contracts.JsonSchemaValue]]:
            assert isinstance(reference, dict)
            pointer = reference["$ref"]
            assert isinstance(pointer, str) and pointer.startswith("#/$defs/")
            name = pointer.removeprefix("#/$defs/")
            definition = definitions[name]
            assert isinstance(definition, dict)
            return name, definition

        def single(field: contracts.JsonSchemaValue) -> str:
            assert isinstance(field, dict)
            values = field["enum"]
            assert isinstance(values, list) and len(values) == 1 and isinstance(values[0], str)
            return values[0]

        advertised: list[tuple[str, str, str]] = []
        for leaf in schema["properties"]["request"]["oneOf"]:
            _name, request = resolve(leaf)
            properties = request["properties"]
            assert isinstance(properties, dict)
            _receipt_name, receipt = resolve(properties["receipt"])
            receipt_properties = receipt["properties"]
            assert isinstance(receipt_properties, dict)
            _identity_name, action_identity = resolve(receipt_properties["action_id"])
            identity_properties = action_identity["properties"]
            assert isinstance(identity_properties, dict)
            payload_name, _payload = resolve(properties["payload"])
            advertised.append((single(properties["role"]), single(identity_properties["kind"]), payload_name))

        decoded: set[tuple[str, str, str]] = set()
        for raw in _representative_transition_requests():
            request = contracts.decode_transition_request({"request": raw})
            role = type(request).__struct_config__.tag
            assert isinstance(role, str)
            decoded.add((role, request.receipt.action_id.kind, type(request.payload).__name__))

        self.assertEqual(len(advertised), len(set(advertised)))
        self.assertEqual(decoded, set(advertised))
        self.assertIn(("project", "complete", "ReviewedCompleteInputPayload"), set(advertised))
        self.assertTrue(
            {"continue", "dispatch", "inspect", "report-blocker"}.isdisjoint(kind for _, kind, _ in advertised)
        )
        for candidate_schema in (contract_schemas.transition_request_schema(), schema):
            encoded_schema = msgspec.json.encode(candidate_schema)
            self.assertNotIn(b"pinboard-covered-completion/v1", encoded_schema)
            self.assertIn(b"pinboard-reviewed-completion/v3", encoded_schema)

    def test_attempt_acquisition_selects_initial_or_transfer_only_under_the_write_lock(self) -> None:
        temporary, _project, roots = self._project()
        self.addCleanup(temporary.cleanup)
        store = SQLiteWorkStore(roots.database_path)
        now = datetime.now(UTC)
        retained = store.read_attempt_authority_status(AttemptId("work-a-1"))
        self.assertIsNotNone(retained)
        assert retained is not None
        released = authority_operations.release_attempt_authority(
            store,
            attempt_id=AttemptId("work-a-1"),
            lease_id=retained.lease_id,
            generation=retained.generation,
            released_at=now,
        )
        self.assertNotIsInstance(released, DecisionFailure)

        with patch.object(
            SQLiteWorkStore,
            "read_decision_facts",
            side_effect=AssertionError("attempt acquisition selected outside the write lock"),
        ):
            acquired = authority_operations.acquire_attempt_authority(
                store,
                attempt_id=AttemptId("work-a-1"),
                task_id=TaskId("replacement-worker"),
                host_id=HostId("local"),
                lease_id=LeaseId("replacement-lease"),
                acquired_at=now + timedelta(seconds=1),
                expires_at=now + timedelta(minutes=5),
            )

        self.assertNotIsInstance(acquired, DecisionFailure)

    def test_in_process_authority_and_transition_handlers_cover_exact_mutations(  # noqa: C901, PLR0915 - one complete authority matrix
        self,
    ) -> None:
        temporary, project, roots = self._project()
        self.addCleanup(temporary.cleanup)
        executor = mcp_execution.BoundedExecutor(worker_count=2, unfinished_limit=4)
        server = mcp_server.create_server(
            executor,
            mcp_execution.Diagnostics(io.StringIO(), event_limit=16, line_limit=256),
        )
        common: dict[str, contracts.JsonValue] = {
            "project_root": str(project),
            "work_root": str(roots.work_root),
        }

        async def call(tool_name: str, arguments: dict[str, contracts.JsonValue]) -> CallToolResult:
            result = await server.call_tool(tool_name, _mcp_arguments(tool_name, arguments))
            if not isinstance(result, CallToolResult):
                raise AssertionError("The lifecycle tool requested additional input.")
            return result

        def selected_action(result: CallToolResult) -> dict[str, contracts.JsonValue]:
            content = result.structured_content
            if not isinstance(content, dict):
                raise AssertionError("Action discovery did not return structured content.")
            actions = content.get("actions")
            if not isinstance(actions, list) or len(actions) != 1 or not isinstance(actions[0], dict):
                raise AssertionError("Action discovery did not return one exact action.")
            return actions[0]

        async def scenario() -> tuple[CallToolResult, ...]:  # noqa: PLR0915 - one complete authority matrix
            preparation_status = await call(
                mcp_server.PREPARATION_AUTHORITY_TOOL,
                common | {"operation": "status", "item_id": "work-c"},
            )
            preparation_start = await call(
                mcp_server.PREPARATION_AUTHORITY_TOOL,
                common
                | {
                    "operation": "start",
                    "item_id": "work-c",
                    "task_id": "preparer-task",
                    "host_id": "local",
                    "ttl_seconds": 600,
                },
            )
            started = preparation_start.structured_content
            if not isinstance(started, dict):
                raise AssertionError("Preparation start did not return structured content.")
            preparation_present = await call(
                mcp_server.PREPARATION_AUTHORITY_TOOL,
                common | {"operation": "status", "item_id": "work-c"},
            )
            preparation_conflict = await call(
                mcp_server.PREPARATION_AUTHORITY_TOOL,
                common
                | {
                    "operation": "start",
                    "item_id": "work-c",
                    "task_id": "competing-preparer",
                    "host_id": "local",
                    "ttl_seconds": 600,
                },
            )
            preparation_invalid = await call(
                mcp_server.PREPARATION_AUTHORITY_TOOL,
                common | {"operation": "unsupported", "item_id": "work-c"},
            )
            map_path = roots.work_root / "views" / "map.html"
            before_map = (map_path.read_bytes(), map_path.stat().st_ino, map_path.stat().st_mtime_ns)
            with patch.object(sqlite_map, "read", wraps=sqlite_map.read) as map_reads:
                preparation_renew = await call(
                    mcp_server.PREPARATION_AUTHORITY_TOOL,
                    common
                    | {
                        "operation": "renew",
                        "item_id": "work-c",
                        "lease_id": started["lease_id"],
                        "generation": started["generation"],
                        "ttl_seconds": 1200,
                    },
                )
                map_reads.assert_not_called()
            self.assertEqual(before_map, (map_path.read_bytes(), map_path.stat().st_ino, map_path.stat().st_mtime_ns))
            renewed = preparation_renew.structured_content
            if not isinstance(renewed, dict):
                raise AssertionError("Preparation renewal did not return structured content.")
            preparation_action_arguments: dict[str, contracts.JsonValue] = {
                **common,
                "role": "preparer",
                "lease_id": renewed["lease_id"],
                "generation": renewed["generation"],
                "action_id": {"kind": "activate", "subject": "work-c"},
            }
            preparation_actions = await call(mcp_server.ACTIONS_TOOL, preparation_action_arguments)
            activation_action = selected_action(preparation_actions)
            activation_arguments: dict[str, contracts.JsonValue] = {
                **common,
                "role": "preparer",
                "receipt": {
                    "action_id": activation_action["action_id"],
                    "subject_revision": activation_action["subject_revision"],
                },
                "payload": {"brief_artifact_ref_id": 999},
                "lease_id": renewed["lease_id"],
                "generation": renewed["generation"],
            }
            activation_rejected = await call(mcp_server.TRANSITION_TOOL, activation_arguments)
            preparation_release = await call(
                mcp_server.PREPARATION_AUTHORITY_TOOL,
                common
                | {
                    "operation": "release",
                    "item_id": "work-c",
                    "lease_id": renewed["lease_id"],
                    "generation": renewed["generation"],
                },
            )
            preparation_restart = await call(
                mcp_server.PREPARATION_AUTHORITY_TOOL,
                common
                | {
                    "operation": "start",
                    "item_id": "work-c",
                    "task_id": "replacement-preparer",
                    "host_id": "local",
                    "ttl_seconds": 600,
                },
            )
            restarted = preparation_restart.structured_content
            if not isinstance(restarted, dict):
                raise AssertionError("Preparation restart did not return structured content.")
            preparation_revoke = await call(
                mcp_server.PREPARATION_AUTHORITY_TOOL,
                common
                | {
                    "operation": "revoke",
                    "item_id": "work-c",
                    "lease_id": restarted["lease_id"],
                    "generation": restarted["generation"],
                    "actor_task_id": "project-task",
                    "actor_host_id": "local",
                },
            )
            attempt_status = await call(
                mcp_server.ATTEMPT_AUTHORITY_TOOL,
                common | {"operation": "status", "attempt_id": "work-a-1"},
            )
            attempt_absent = await call(
                mcp_server.ATTEMPT_AUTHORITY_TOOL,
                common | {"operation": "status", "attempt_id": "missing-attempt"},
            )
            attempt_invalid = await call(
                mcp_server.ATTEMPT_AUTHORITY_TOOL,
                common | {"operation": "unsupported", "attempt_id": "work-a-1"},
            )
            held = attempt_status.structured_content
            if not isinstance(held, dict):
                raise AssertionError("Attempt status did not return structured content.")
            attempt_conflict = await call(
                mcp_server.ATTEMPT_AUTHORITY_TOOL,
                common
                | {
                    "operation": "acquire",
                    "attempt_id": "work-a-1",
                    "task_id": "competing-worker",
                    "host_id": "local",
                    "ttl_seconds": 600,
                },
            )
            worker_action_arguments: dict[str, contracts.JsonValue] = {
                **common,
                "role": "worker",
                "lease_id": held["lease_id"],
                "generation": held["generation"],
                "action_id": {"kind": "submit-review", "subject": "work-a-1"},
            }
            worker_actions = await call(mcp_server.ACTIONS_TOOL, worker_action_arguments)
            submit_action = selected_action(worker_actions)
            submit_arguments: dict[str, contracts.JsonValue] = {
                **common,
                "role": "worker",
                "receipt": {
                    "action_id": submit_action["action_id"],
                    "subject_revision": submit_action["subject_revision"],
                },
                "payload": {"candidate": "candidate"},
                "lease_id": held["lease_id"],
                "generation": held["generation"],
            }
            publication_details = FailureDetails(
                observed=(FailureFact("published_artifact_selector", "artifacts/evidence/candidate/1.json"),),
                mismatches=(),
                retry=RetryDisposition.DO_NOT_RETRY,
                effect=EffectDisposition.COMMITTED,
                changed_surfaces=(ChangedSurface.IMMUTABLE_ARTIFACT,),
                alternatives=(),
            )
            with patch.object(
                lifecycle_artifacts,
                "execute_artifact_transition",
                return_value=lifecycle_artifacts.PublishedTransitionFailure(
                    "FILE_PUBLISH_FAILED", "publication failed", publication_details, None
                ),
            ):
                publication_failed = await call(mcp_server.TRANSITION_TOOL, submit_arguments)
            with patch.object(
                lifecycle_artifacts,
                "execute_artifact_transition",
                return_value=DecisionFailure(
                    DecisionFailureCode.ACTION_NOT_AVAILABLE,
                    "candidate changed after publication",
                    publication_details,
                ),
            ):
                decision_failed = await call(mcp_server.TRANSITION_TOOL, submit_arguments)
            map_path = roots.work_root / "views" / "map.html"
            before_map = (map_path.read_bytes(), map_path.stat().st_ino, map_path.stat().st_mtime_ns)
            with patch.object(sqlite_map, "read", wraps=sqlite_map.read) as map_reads:
                attempt_renew = await call(
                    mcp_server.ATTEMPT_AUTHORITY_TOOL,
                    common
                    | {
                        "operation": "renew",
                        "attempt_id": "work-a-1",
                        "lease_id": held["lease_id"],
                        "generation": held["generation"],
                        "ttl_seconds": 1200,
                    },
                )
                map_reads.assert_not_called()
            self.assertEqual(before_map, (map_path.read_bytes(), map_path.stat().st_ino, map_path.stat().st_mtime_ns))
            attempt_renewed = attempt_renew.structured_content
            if not isinstance(attempt_renewed, dict):
                raise AssertionError("Attempt renewal did not return structured content.")
            attempt_release = await call(
                mcp_server.ATTEMPT_AUTHORITY_TOOL,
                common
                | {
                    "operation": "release",
                    "attempt_id": "work-a-1",
                    "lease_id": attempt_renewed["lease_id"],
                    "generation": attempt_renewed["generation"],
                },
            )
            attempt_acquire = await call(
                mcp_server.ATTEMPT_AUTHORITY_TOOL,
                common
                | {
                    "operation": "acquire",
                    "attempt_id": "work-a-1",
                    "task_id": "replacement-worker",
                    "host_id": "local",
                    "ttl_seconds": 600,
                },
            )
            acquired = attempt_acquire.structured_content
            if not isinstance(acquired, dict):
                raise AssertionError("Attempt acquisition did not return structured content.")
            attempt_revoke = await call(
                mcp_server.ATTEMPT_AUTHORITY_TOOL,
                common
                | {
                    "operation": "revoke",
                    "attempt_id": "work-a-1",
                    "lease_id": acquired["lease_id"],
                    "generation": acquired["generation"],
                    "actor_task_id": "project-task",
                    "actor_host_id": "local",
                },
            )
            stale_attempt_renew = await call(
                mcp_server.ATTEMPT_AUTHORITY_TOOL,
                common
                | {
                    "operation": "renew",
                    "attempt_id": "work-a-1",
                    "lease_id": acquired["lease_id"],
                    "generation": acquired["generation"],
                    "ttl_seconds": 600,
                },
            )
            stale_transition = await call(
                mcp_server.TRANSITION_TOOL,
                submit_arguments | {"lease_id": acquired["lease_id"], "generation": acquired["generation"]},
            )
            invalid_arguments: dict[str, contracts.JsonValue] = {
                **common,
                "role": "project",
                "receipt": {
                    "action_id": {"kind": "pause", "subject": "work-a-1"},
                    "subject_revision": "8",
                },
                "payload": {"reason": "Invalid leaf.", "unknown": True, "unblocker": HOLD_UNBLOCKER},
                "actor_task_id": "project-task",
                "actor_host_id": "local",
            }
            invalid = await call(mcp_server.TRANSITION_TOOL, invalid_arguments)
            committed_arguments: dict[str, contracts.JsonValue] = {
                **common,
                "role": "project",
                "receipt": {
                    "action_id": {"kind": "pause", "subject": "work-a-1"},
                    "subject_revision": "8",
                },
                "payload": {"reason": "Pause through the direct MCP handler.", "unblocker": HOLD_UNBLOCKER},
                "actor_task_id": "project-task",
                "actor_host_id": "local",
            }
            committed = await call(mcp_server.TRANSITION_TOOL, committed_arguments)
            return (
                preparation_status,
                preparation_start,
                preparation_present,
                preparation_conflict,
                preparation_invalid,
                preparation_renew,
                preparation_actions,
                activation_rejected,
                preparation_release,
                preparation_restart,
                preparation_revoke,
                attempt_status,
                attempt_absent,
                attempt_invalid,
                attempt_conflict,
                worker_actions,
                publication_failed,
                decision_failed,
                attempt_renew,
                attempt_release,
                attempt_acquire,
                attempt_revoke,
                stale_attempt_renew,
                invalid,
                committed,
                stale_transition,
            )

        try:
            results = _run_async(scenario())
        finally:
            executor.shutdown()
        contents = tuple(result.structured_content for result in results)
        for result, content in zip(results, contents, strict=True):
            self.assertIsInstance(result, CallToolResult)
            self.assertIsInstance(content, dict)
        self.assertEqual("absent", contents[0]["status"])
        self.assertEqual("present", contents[2]["status"])
        self.assertEqual("rejected", contents[3]["status"])
        self.assertIsNotNone(contents[3]["conflict"])
        self.assertEqual("TRANSITION_INPUT_INVALID", contents[4]["code"])
        self.assertEqual("TRANSITION_INPUT_INVALID", contents[7]["code"])
        self.assertEqual("released", contents[8]["authority_status"])
        self.assertEqual("revoked", contents[10]["authority_status"])
        self.assertEqual("absent", contents[12]["status"])
        self.assertEqual("TRANSITION_INPUT_INVALID", contents[13]["code"])
        self.assertIsNotNone(contents[14]["conflict"])
        self.assertEqual("failed-after-publication", contents[16]["status"])
        self.assertEqual("failed-after-publication", contents[17]["status"])
        self.assertIn("pinboard_attempt_inspect", contents[16]["continuation"])
        self.assertIn("pinboard_attempt_inspect", contents[17]["continuation"])
        self.assertEqual("released", contents[19]["authority_status"])
        self.assertEqual("active", contents[20]["authority_status"])
        self.assertEqual("revoked", contents[21]["authority_status"])
        self.assertEqual("rejected", contents[22]["status"])
        self.assertEqual("TRANSITION_INPUT_INVALID", contents[23]["code"])
        self.assertIn("pinboard_actions", contents[23]["continuation"])
        self.assertIn(contents[24]["status"], {"committed", "committed-with-warning"})
        self.assertIn("pinboard_attempt_inspect", contents[24]["continuation"])
        self.assertEqual("ATTEMPT_LEASE_REQUIRED", contents[25]["code"])
        self.assertEqual("reacquire-authority", contents[25]["retry"])
        self.assertIn("pinboard_attempt_authority", contents[25]["continuation"])
        self.assertIn("pinboard_actions", contents[25]["continuation"])

    def test_authority_tools_preserve_fixed_time_commit_reload_and_stale_rejection(self) -> None:  # noqa: PLR0915 - native stale-authority inspection and fixed-time mutation journey
        executor = mcp_execution.BoundedExecutor(worker_count=2, unfinished_limit=4)
        self.addCleanup(executor.shutdown)
        server = mcp_server.create_server(
            executor,
            mcp_execution.Diagnostics(io.StringIO(), event_limit=1, line_limit=256),
        )
        for family in ("attempt", "preparation"):
            for operation in ("renew", "release", "revoke"):
                with (
                    self.subTest(family=family, operation=operation),
                    patch(f"{__name__}.datetime") as fixture_clock,
                ):
                    fixture_clock.now.return_value = SQLITE_NOW
                    temporary, project, roots = self._project()
                    self.addCleanup(temporary.cleanup)
                    store = SQLiteWorkStore(roots.database_path)
                    if family == "preparation":
                        started = authority_operations.start_preparation_authority(
                            store,
                            work_item_id=WorkItemId("work-c"),
                            task_id=TaskId("preparer"),
                            host_id=HostId("local"),
                            lease_id=LeaseId("preparation-lease"),
                            acquired_at=SQLITE_NOW,
                            expires_at=SQLITE_NOW + timedelta(minutes=5),
                        )
                        assert not isinstance(started, DecisionFailure)
                        retained = started.authority
                        subject: dict[str, contracts.JsonValue] = {"item_id": "work-c"}
                        tool = mcp_server.PREPARATION_AUTHORITY_TOOL
                    else:
                        retained_attempt = store.read_attempt_authority_status(AttemptId("work-a-1"))
                        assert retained_attempt is not None
                        retained = retained_attempt
                        subject = {"attempt_id": "work-a-1"}
                        tool = mcp_server.ATTEMPT_AUTHORITY_TOOL
                    arguments: dict[str, contracts.JsonValue] = {
                        "project_root": str(project),
                        "work_root": str(roots.work_root),
                        "operation": operation,
                        "lease_id": str(retained.lease_id),
                        "generation": retained.generation,
                        **subject,
                    }
                    if operation == "renew":
                        arguments["ttl_seconds"] = 600
                    elif operation == "revoke":
                        arguments.update(actor_task_id="project-owner", actor_host_id="project-host")
                    before = store.validated_snapshot()
                    operation_time = SQLITE_NOW + timedelta(seconds=1)
                    with patch.object(mcp_mutations, "datetime") as clock:
                        clock.now.return_value = operation_time
                        rejected = _run_async(
                            server.call_tool(tool, _mcp_arguments(tool, arguments | {"lease_id": "stale-lease"}))
                        )
                        assert isinstance(rejected, CallToolResult)
                        assert isinstance(rejected.structured_content, dict)
                        self.assertEqual("rejected", rejected.structured_content["status"])
                        observations = rejected.structured_content["observed"]
                        assert isinstance(observations, list)
                        next_read = {value["field"]: value["value"] for value in observations}
                        inspected = _run_async(
                            server.call_tool(
                                next_read["next_step_tool"], msgspec.json.decode(next_read["next_step_input"])
                            )
                        )
                        assert isinstance(inspected, CallToolResult)
                        assert isinstance(inspected.structured_content, dict)
                        self.assertNotEqual("rejected", inspected.structured_content.get("status"))
                        self.assertEqual(before, SQLiteWorkStore(roots.database_path).validated_snapshot())
                        result = _run_async(server.call_tool(tool, _mcp_arguments(tool, arguments)))
                    assert isinstance(result, CallToolResult)
                    assert isinstance(result.structured_content, dict)
                    content = result.structured_content
                    self.assertIn(content["status"], {"committed", "committed-with-warning"})
                    reopened = SQLiteWorkStore(roots.database_path)
                    latest = (
                        reopened.read_attempt_authority_status(AttemptId("work-a-1"))
                        if family == "attempt"
                        else reopened.read_preparation_authority_status(WorkItemId("work-c"))
                    )
                    assert latest is not None
                    self.assertEqual(content["authority_status"], latest.status.value)
                    self.assertEqual(content["generation"], latest.generation)
                    expected_expiry = (
                        operation_time + timedelta(seconds=600) if operation == "renew" else operation_time
                    )
                    self.assertEqual(expected_expiry, latest.expires_at)
                    self.assertEqual(
                        before.lifecycle.project.revision + 1, reopened.validated_snapshot().lifecycle.project.revision
                    )

    def test_shared_authority_operations_preserve_missing_state_and_expired_status(self) -> None:
        temporary, _project, roots = self._project()
        self.addCleanup(temporary.cleanup)
        store = SQLiteWorkStore(roots.database_path)
        now = datetime.now(UTC)
        later = now + timedelta(days=365)

        expired_attempt = authority_operations.attempt_authority_status(store, AttemptId("work-a-1"), later)
        self.assertIsNotNone(expired_attempt)
        assert expired_attempt is not None
        self.assertEqual("expired", expired_attempt.status.value)
        missing = authority_operations.acquire_attempt_authority(
            store,
            attempt_id=AttemptId("missing-attempt"),
            task_id=TaskId("worker"),
            host_id=HostId("local"),
            lease_id=LeaseId("missing-lease"),
            acquired_at=now,
            expires_at=now + timedelta(minutes=5),
        )
        self.assertIsInstance(missing, DecisionFailure)
        missing_change = authority_operations.release_attempt_authority(
            store,
            attempt_id=AttemptId("missing-attempt"),
            lease_id=LeaseId("missing-lease"),
            generation=1,
            released_at=now,
        )
        self.assertIsInstance(missing_change, DecisionFailure)

        started = authority_operations.start_preparation_authority(
            store,
            work_item_id=WorkItemId("work-c"),
            task_id=TaskId("preparer"),
            host_id=HostId("local"),
            lease_id=LeaseId("preparation-lease"),
            acquired_at=now,
            expires_at=now + timedelta(minutes=5),
        )
        self.assertNotIsInstance(started, DecisionFailure)
        expired_preparation = authority_operations.preparation_authority_status(store, WorkItemId("work-c"), later)
        self.assertIsNotNone(expired_preparation)
        assert expired_preparation is not None
        self.assertEqual("expired", expired_preparation.status.value)
        missing_preparation = authority_operations.release_preparation_authority(
            store,
            work_item_id=WorkItemId("work-b"),
            lease_id=LeaseId("missing-lease"),
            generation=1,
            released_at=now,
        )
        self.assertIsInstance(missing_preparation, DecisionFailure)

    def _expected_bytes(self, roots: DurableRoots, item_id: str) -> bytes:
        store = SQLiteWorkStore(roots.database_path)
        projected = queries.project_item_status(
            store,
            status_artifacts(roots.work_root, store),
            WorkItemId(item_id),
            datetime.now(UTC),
            board_pages(roots.work_root),
        )
        if not isinstance(projected, query_models.ItemStatus):
            raise AssertionError(str(projected))
        return msgspec.json.encode(projected)

    def test_action_discovery_omits_only_inapplicable_payload_schemas(self) -> None:  # noqa: PLR0915 - one producer/native/schema matrix
        temporary, project, roots = self._project()
        self.addCleanup(temporary.cleanup)
        common = {"project_root": str(project), "work_root": str(roots.work_root)}
        with native_tools() as native:
            preparation = native.call_native_tool(
                mcp_server.PREPARATION_AUTHORITY_TOOL,
                {
                    "request": {
                        **common,
                        "operation": "start",
                        "item_id": "work-c",
                        "task_id": "preparer",
                        "host_id": "local",
                        "ttl_seconds": 3600,
                    }
                },
            )
            self.assertEqual("committed", preparation["status"], preparation)
            queries: tuple[dict[str, contracts.JsonValue], ...] = (
                {"role": "project"},
                {"role": "observer"},
                {"role": "worker", "lease_id": "attempt-lease-a", "generation": 3},
                {"role": "preparer", "lease_id": preparation["lease_id"], "generation": preparation["generation"]},
            )
            results = [
                native.call_advertised_tool(mcp_server.ACTIONS_TOOL, {"request": {**common, **query}})
                for query in queries
            ]
        result = results[0]
        rows = result["actions"]
        assert isinstance(rows, list)
        dispatch = next(
            row
            for row in rows
            if isinstance(row, dict) and row["action_id"] == {"kind": "dispatch", "subject": "work-a-1"}
        )
        assert isinstance(dispatch, dict)
        dispatch_contract = dispatch["input_contract"]
        assert isinstance(dispatch_contract, dict)
        self.assertNotIn("payload_schema", dispatch_contract)
        block = next(
            row
            for row in rows
            if isinstance(row, dict) and row["action_id"] == {"kind": "block", "subject": "work-a-1"}
        )
        assert isinstance(block, dict)
        block_contract = block["input_contract"]
        assert isinstance(block_contract, dict)
        self.assertEqual(
            msgspec.json.decode(
                msgspec.json.encode(action_models.action_payload_schema(decision_models.ActionKind.BLOCK))
            ),
            block_contract["payload_schema"],
        )
        for query, valid in zip(queries, results, strict=True):
            with self.subTest(role=query["role"]):
                values = valid["actions"]
                assert isinstance(values, list)
                self.assertTrue(values)
                for row in values:
                    assert isinstance(row, dict)
                    identity, contract = row["action_id"], row["input_contract"]
                    assert isinstance(identity, dict) and isinstance(contract, dict)
                    kind = decision_models.ActionKind(str(identity["kind"]))
                    expected = action_models.action_payload_schema(kind)
                    self.assertEqual(expected is not None, "payload_schema" in contract)
        projected = actions.project_action(
            action(decision_models.DispatchAction, AttemptId("attempt-1")), include_input_contract=True
        )
        self.assertNotIn("payload_schema", msgspec.to_builtins(projected)["input_contract"])
        self.assertNotIn("payload_schema", msgspec.json.decode(msgspec.json.encode(projected))["input_contract"])
        self.assertIsNone(
            actions.project_action(
                action(decision_models.DispatchAction, AttemptId("attempt-1")), include_input_contract=False
            ).input_contract
        )

        invalid_contracts: tuple[tuple[str, dict[str, contracts.JsonValue], dict[str, contracts.JsonValue]], ...] = (
            ("dispatch-null", dispatch, {"payload_schema": None}),
            ("dispatch-empty", dispatch, {"payload_schema": {}}),
            ("dispatch-real-schema", dispatch, {"payload_schema": block_contract["payload_schema"]}),
            ("block-null", block, {"payload_schema": None}),
            ("block-wrong-schema", block, {"payload_schema": {"type": "object"}}),
            ("unknown-omitted-contract-field", dispatch, {"unknown": True}),
            ("wrong-kind", dispatch, {"action_kind": "block"}),
            ("wrong-semantics", dispatch, {"semantics": block["semantics"]}),
        )
        invalid_results: list[tuple[str, dict[str, contracts.JsonValue]]] = []
        for label, row, changes in invalid_contracts:
            contract = row["input_contract"]
            assert isinstance(contract, dict)
            invalid_results.append((label, {**result, "actions": [{**row, "input_contract": {**contract, **changes}}]}))
        missing_block_schema = {key: value for key, value in block_contract.items() if key != "payload_schema"}
        invalid_results.append(
            ("block-missing", {**result, "actions": [{**block, "input_contract": missing_block_schema}]})
        )
        invalid_results.append(("unknown-action-field", {**result, "actions": [{**dispatch, "unknown": True}]}))
        invalid_results.append(("unknown-result-field", {**result, "unknown": True}))
        invalid_invocations: tuple[tuple[str, str, contracts.JsonValue], ...] = (
            ("wrong-invocation-role", "role", "worker"),
            ("invented-payload", "payload", {"reason": "Invented"}),
        )
        for label, field, value in invalid_invocations:
            altered = deepcopy(block)
            invocation = altered["invocation"]
            assert isinstance(invocation, dict)
            arguments = invocation["arguments"]
            assert isinstance(arguments, dict)
            request = arguments["request"]
            assert isinstance(request, dict)
            request[field] = value
            invalid_results.append((label, {**result, "actions": [altered]}))
        invalid_results.append(("missing-mutating-invocation", {**result, "actions": [{**block, "invocation": None}]}))
        observer_actions = results[1]["actions"]
        assert isinstance(observer_actions, list)
        for row in observer_actions:
            assert isinstance(row, dict)
            self.assertIsNone(row["invocation"])

        async def advertised_schema_scenario() -> None:
            async with Client(native.server) as client:
                for valid in results:
                    await client.session.validate_tool_result(
                        mcp_server.ACTIONS_TOOL, CallToolResult(content=[], structured_content=valid)
                    )
                for label, invalid in invalid_results:
                    with self.subTest(advertised_rejection=label), self.assertRaises(RuntimeError):
                        await client.session.validate_tool_result(
                            mcp_server.ACTIONS_TOOL, CallToolResult(content=[], structured_content=invalid)
                        )

        with native_tools() as native:
            _run_async(advertised_schema_scenario())

    def test_actions_subject_selects_only_legal_identities_from_focused_facts(self) -> None:
        temporary, project, roots = self._project()
        self.addCleanup(temporary.cleanup)
        common: dict[str, contracts.JsonValue] = {
            "project_root": str(project),
            "work_root": str(roots.work_root),
            "role": "project",
        }
        original = SQLiteWorkStore.read_decision_facts
        scopes: list[query_models.DecisionScope] = []

        def observe(
            store: SQLiteWorkStore, scope: query_models.DecisionScope, now: datetime
        ) -> query_models.DecisionFacts:
            scopes.append(scope)
            return original(store, scope, now)

        with native_tools() as native:
            broad = native.call_advertised_tool(mcp_server.ACTIONS_TOOL, {"request": common})
            rows = broad["actions"]
            assert isinstance(rows, list)
            broad_identities = []
            for row in rows:
                assert isinstance(row, dict)
                broad_identities.append(msgspec.convert(row["action_id"], type=contracts.ActionIdentity, strict=True))
            subjects: tuple[tuple[dict[str, contracts.JsonValue], str, decision_models.ActionSubjectKind], ...] = (
                ({"kind": "item", "item_id": "work-c"}, "work-c", decision_models.ActionSubjectKind.ITEM),
                ({"kind": "attempt", "attempt_id": "work-a-1"}, "work-a-1", decision_models.ActionSubjectKind.ATTEMPT),
            )
            for subject, key, kind in subjects:
                with (
                    self.subTest(subject=subject),
                    patch.object(
                        SQLiteWorkStore, "read_current_action_snapshot", side_effect=AssertionError("broad read")
                    ),
                    patch.object(SQLiteWorkStore, "read_decision_facts", observe),
                ):
                    result = native.call_advertised_tool(
                        mcp_server.ACTIONS_TOOL, {"request": common | {"subject": subject}}
                    )
                    self.assertEqual(subject, result["subject"])
                    focused = msgspec.convert(result, type=contracts.SubjectActionsSuccess, strict=True)
                    self.assertTrue(focused.actions)
                    expected = {
                        identity.kind
                        for identity in broad_identities
                        if identity.subject == key
                        and decision_models.action_semantics(identity.kind).subject_kind == kind
                    }
                    actual = {value.kind for value in focused.actions}
                    self.assertEqual(expected, actual)
                    self.assertTrue(all(value.subject == key for value in focused.actions))

            self.assertEqual((WorkItemId("work-c"),), scopes[0].work_item_ids)
            self.assertEqual((AttemptId("work-a-1"),), scopes[1].attempt_ids)
            self.assertFalse(any(scope.live_dependent_roots or scope.related_work_item_ids for scope in scopes))
            exact_identity: dict[str, contracts.JsonValue] = {"kind": "continue", "subject": "work-a-1"}
            exact = native.call_advertised_tool(
                mcp_server.ACTIONS_TOOL, {"request": common | {"action_id": exact_identity}}
            )
            self.assertEqual("ok", exact["status"])
            completion = native.call_advertised_tool(
                mcp_server.ACTIONS_TOOL,
                {"request": common | {"action_id": {"kind": "complete", "subject": "work-a-1"}}},
            )
            self.assertEqual("ACTION_NOT_AVAILABLE", completion["code"])
            self.assertEqual("unchanged", completion["effect"])
            subject_request: dict[str, contracts.JsonValue] = common | {
                "subject": {"kind": "item", "item_id": "missing"}
            }
            absent = native.call_advertised_tool(mcp_server.ACTIONS_TOOL, {"request": subject_request})
            self.assertEqual([], absent["actions"])
            mixed = native.call_native_tool(
                mcp_server.ACTIONS_TOOL, {"request": subject_request | {"action_id": exact_identity}}
            )
            self.assertEqual("ACTIONS_INVALID", mixed["code"])
            wrong_lease = native.call_advertised_tool(
                mcp_server.ACTIONS_TOOL,
                {
                    "request": common
                    | {
                        "role": "worker",
                        "lease_id": "not-current",
                        "generation": 1,
                        "subject": {"kind": "attempt", "attempt_id": "work-a-1"},
                    }
                },
            )
            self.assertEqual("ATTEMPT_LEASE_REQUIRED", wrong_lease["code"])
            recovery_rows = wrong_lease["observed"]
            assert isinstance(recovery_rows, list)
            observed = {}
            for row in recovery_rows:
                assert isinstance(row, dict)
                observed[str(row["field"])] = row["value"]
            self.assertEqual("pinboard_attempt_authority", observed["next_step_tool"])
            next_input = observed["next_step_input"]
            assert isinstance(next_input, str)
            status = native.call_advertised_tool("pinboard_attempt_authority", json.loads(next_input))
            self.assertEqual("work-a-1", status["attempt_id"])

    def test_close_starter_preserves_top_level_call_and_required_human_values(self) -> None:
        temporary, project, roots = self._project()
        self.addCleanup(temporary.cleanup)
        common = {"project_root": str(project), "work_root": str(roots.work_root)}
        with native_tools() as native:
            result = native.call_advertised_tool(
                mcp_server.ACTIONS_TOOL,
                {"request": {**common, "role": "project", "action_id": {"kind": "close", "subject": "work-c"}}},
            )
            rows = result["actions"]
            assert isinstance(rows, list) and isinstance(rows[0], dict)
            self.assertIn("replacement_coverage", rows[0])
            invocation = rows[0]["invocation"]
            assert isinstance(invocation, dict)
            tool, arguments = invocation["tool"], invocation["arguments"]
            assert isinstance(tool, str) and isinstance(arguments, dict)
            self.assertIsNone(arguments["actor_task_id"])
            self.assertIsNone(arguments["actor_host_id"])
            self.assertIsNone(arguments["payload"])
            arguments.update({"actor_task_id": "coordinator", "actor_host_id": "local"})
            arguments["payload"] = {"outcome": "done", "reason": "Finished externally."}
            before = SQLiteWorkStore(roots.database_path).validated_snapshot()
            rejected = native.call_advertised_tool(tool, arguments)
            self.assertEqual("rejected", rejected["status"])
            self.assertEqual("unchanged", rejected["effect"])
            self.assertEqual(before, SQLiteWorkStore(roots.database_path).validated_snapshot())
            arguments["payload"]["human_decision"] = "Close work-c as done."
            closed = native.call_advertised_tool(tool, arguments)
            self.assertEqual("committed", closed["status"], closed)
            after = SQLiteWorkStore(roots.database_path).validated_snapshot()
            stale = native.call_advertised_tool(tool, arguments)
            self.assertEqual("rejected", stale["status"])
            self.assertEqual("unchanged", stale["effect"])
            self.assertEqual(after, SQLiteWorkStore(roots.database_path).validated_snapshot())

    def test_action_and_continuation_results_reject_cross_correlated_content(self) -> None:  # noqa: PLR0915 - one correlated contract matrix
        temporary, _project, roots = self._project()
        self.addCleanup(temporary.cleanup)
        action_result = msgspec.json.decode(
            msgspec.json.encode(
                {
                    "schema": "pinboard-mcp-actions-result/v1",
                    "status": "ok",
                    "actions": [
                        mcp_reads._mcp_action(
                            action(decision_models.AcceptCheckpointAction, AttemptId("attempt-1")),
                            SQLiteWorkStore(roots.database_path),
                            str(_project),
                            str(roots.work_root),
                            focused=False,
                            snapshot=SQLiteWorkStore(roots.database_path).read_current_action_snapshot(SQLITE_NOW),
                            profile=host_profiles.HostProfile.UNMEASURED,
                            caller_role=decision_models.Role.PROJECT,
                            instruction_reader=instructions.load_catalog(),
                            artifacts=ArtifactRepository(roots),
                        )
                    ],
                    "state_changed": False,
                    "effect": "unchanged",
                    "retry": "safe-to-repeat",
                    "changed_surfaces": [],
                }
            )
        )
        assert isinstance(action_result, dict)
        msgspec.convert(action_result, type=contracts.ActionsSuccess, strict=True)

        wrong_payload = deepcopy(action_result)
        wrong_payload_action = wrong_payload["actions"][0]
        assert isinstance(wrong_payload_action, dict)
        wrong_payload_contract = wrong_payload_action["input_contract"]
        assert isinstance(wrong_payload_contract, dict)
        wrong_payload_contract["payload_schema"] = {"type": "object"}
        with self.assertRaises((msgspec.ValidationError, ValueError)):
            msgspec.convert(wrong_payload, type=contracts.ActionsSuccess, strict=True)

        wrong_identity = deepcopy(action_result)
        wrong_identity_action = wrong_identity["actions"][0]
        assert isinstance(wrong_identity_action, dict)
        wrong_identity_action["action_id"] = {"kind": "block", "subject": "attempt-1"}
        with self.assertRaises((msgspec.ValidationError, ValueError)):
            msgspec.convert(wrong_identity, type=contracts.ActionsSuccess, strict=True)

        attempt_capability = decision_models.MutationActionCapability(AttemptId("attempt-1"), "Attempt action", "1")
        item_capability = decision_models.MutationActionCapability(WorkItemId("item-1"), "Item action", "1")
        continuation = query_models.ActiveAttemptContinuation(
            "pinboard-attempt-continuation/v2",
            "attempt-1",
            "item-1",
            1,
            "owner-task",
            False,
            False,
            query_models.ActiveActionContinuation(decision_models.ContinueAction(attempt_capability), "Continue."),
            (
                decision_models.ContinueAction(attempt_capability),
                decision_models.PauseAction(attempt_capability),
                decision_models.ReviseWorkItemAction(item_capability),
            ),
            query_models.FORBIDDEN_ROUTES,
            decision_batch=None,
        )
        absent = contracts.EvidenceAbsent("/work/attempts/attempt-1/result.md")
        presented_continuation = mcp_reads._mcp_attempt_continuation(continuation)
        assert not isinstance(presented_continuation, contracts.TerminalAttemptContinuation)
        inspection = contracts.NonterminalAttemptInspectionSuccess(
            "pinboard-mcp-attempt-inspection-result/v2",
            "ok",
            presented_continuation,
            contracts.CandidateRecoveryAbsent(),
            contracts.CandidateReviewAbsent(),
            contracts.AcceptedBriefIdentity(
                1, "/work/brief.json", "artifacts/briefs/a/1.json", "a" * 64, 1, 1, 1, "b" * 64
            ),
            (),
            absent,
            contracts.EvidenceAbsent("/work/attempts/attempt-1/review.md"),
            contracts.EvidenceAbsent("/work/attempts/attempt-1/blocker.md"),
            False,
            "unchanged",
            "safe-to-repeat",
            (),
            None,
            dispatch_models.NativeInstruction("/instructions/recovery.md", "c" * 64, 1, "one-complete-native-read"),
            "Attempt 'attempt-1' (item 'item-1') is active with no pending user decision.",
        )
        inspection_result = msgspec.json.decode(msgspec.json.encode(inspection))
        assert isinstance(inspection_result, dict)
        msgspec.convert(inspection_result, type=contracts.NonterminalAttemptInspectionSuccess, strict=True)

        resumed_review = replace_struct(
            inspection,
            continuation=mcp_reads._mcp_attempt_continuation(
                query_models.ReviewAttemptContinuation(
                    "pinboard-attempt-continuation/v2",
                    "attempt-1",
                    "item-1",
                    1,
                    "owner-task",
                    False,
                    False,
                    query_models.PermissionRecoveryContinuation(
                        "target-head",
                        query_models.RuntimeEffect.GIT_METADATA,
                        query_models.RuntimeEffectStatus.DENIED,
                    ),
                    (
                        decision_models.CompleteAction(attempt_capability),
                        decision_models.ReturnForCorrectionAction(attempt_capability),
                    ),
                    query_models.FORBIDDEN_ROUTES,
                    decision_batch=None,
                )
            ),
            candidate_review=contracts.CandidateReviewPresent(2, "artifacts/evidence/review/1.json", "c" * 64, 1, 1),
        )
        resumed_review_result = msgspec.json.decode(msgspec.json.encode(resumed_review))
        assert isinstance(resumed_review_result, dict)
        msgspec.convert(resumed_review_result, type=contracts.NonterminalAttemptInspectionSuccess, strict=True)

        changed_inspections = []
        for state, content in (("active", inspection_result), ("review", resumed_review_result)):
            invalid = deepcopy(content)
            invalid["state_changed"] = True
            changed_inspections.append(invalid)
            with (
                self.subTest(state=state),
                self.assertRaisesRegex(msgspec.ValidationError, r"Invalid enum value True - at `\$.state_changed`"),
            ):
                msgspec.convert(invalid, type=contracts.NonterminalAttemptInspectionSuccess, strict=True)

        for field, value in (
            (
                "next_operation",
                {
                    "kind": "action",
                    "action": {"target": "item", "action_kind": "continue"},
                    "condition": "Continue.",
                },
            ),
            ("legal_actions", [{"target": "item", "action_kind": "continue"}]),
            ("forbidden_routes", list[str]()),
        ):
            with self.subTest(field=field):
                invalid = deepcopy(inspection_result)
                invalid_continuation = invalid["continuation"]
                assert isinstance(invalid_continuation, dict)
                invalid_continuation[field] = value
                with self.assertRaises((msgspec.ValidationError, ValueError)):
                    msgspec.convert(invalid, type=contracts.NonterminalAttemptInspectionSuccess, strict=True)

        missing_forbidden = deepcopy(inspection_result)
        missing_forbidden_continuation = missing_forbidden["continuation"]
        assert isinstance(missing_forbidden_continuation, dict)
        missing_forbidden_continuation["forbidden_routes"] = list[str]()

        state_incompatible_legal = deepcopy(inspection_result)
        incompatible_continuation = state_incompatible_legal["continuation"]
        assert isinstance(incompatible_continuation, dict)
        incompatible_continuation["legal_actions"][0] = {
            "target": "item",
            "action_kind": "resume",
        }
        with self.assertRaises((msgspec.ValidationError, ValueError)):
            msgspec.convert(state_incompatible_legal, type=contracts.NonterminalAttemptInspectionSuccess, strict=True)

        # A review next operation requires its review launch selections.
        review_without_launch = deepcopy(resumed_review_result)
        review_continuation = review_without_launch["continuation"]
        assert isinstance(review_continuation, dict)
        review_continuation["next_operation"] = {
            "kind": "review-subagent",
            "candidate_revision": "b" * 40,
            "required_capability": "runtime-subagent",
        }
        with self.assertRaisesRegex(msgspec.ValidationError, "review continuation requires its explicit launch"):
            msgspec.convert(review_without_launch, type=contracts.NonterminalAttemptInspectionSuccess, strict=True)

        with native_tools() as native:

            async def advertised_schema_scenario() -> None:
                async with Client(native.server) as client:
                    await client.session.validate_tool_result(
                        mcp_server.ATTEMPT_INSPECT_TOOL,
                        CallToolResult(content=[], structured_content=resumed_review_result),
                    )
                    for tool_name, invalid in (
                        (mcp_server.ACTIONS_TOOL, wrong_payload),
                        (mcp_server.ACTIONS_TOOL, wrong_identity),
                        (mcp_server.ATTEMPT_INSPECT_TOOL, missing_forbidden),
                        (mcp_server.ATTEMPT_INSPECT_TOOL, state_incompatible_legal),
                        *((mcp_server.ATTEMPT_INSPECT_TOOL, invalid) for invalid in changed_inspections),
                        (mcp_server.ATTEMPT_INSPECT_TOOL, review_without_launch),
                    ):
                        with self.assertRaises(RuntimeError):
                            await client.session.validate_tool_result(
                                tool_name,
                                CallToolResult(content=[], structured_content=invalid),
                            )

            _run_async(advertised_schema_scenario())

    def test_committed_transition_results_correlate_mutating_actions_and_exact_surfaces(self) -> None:
        temporary, project, roots = self._project()
        self.addCleanup(temporary.cleanup)
        item_status = mcp_execution.wire_content(
            mcp_reads._read_item_status(
                {
                    "request": {
                        "project_root": str(project),
                        "work_root": str(roots.work_root),
                        "operation": "item",
                        "item_id": "work-a",
                    }
                },
                mcp_execution.CancellationToken(),
            ).record
        )
        item_status = msgspec.json.decode(msgspec.json.encode(item_status))

        def committed(kind: str, surfaces: list[str]) -> dict[str, contracts.JsonValue]:
            return {
                "schema": "pinboard-mcp-transition-result/v1",
                "status": "committed",
                "action_id": {"kind": kind, "subject": "work-a-1"},
                "committed_revision": 13,
                "history_id": 2,
                "state_changed": True,
                "effect": "committed",
                "retry": "do-not-retry",
                "changed_surfaces": list[contracts.JsonValue](surfaces),
                "continuation": "Inspect this attempt with pinboard_attempt_inspect and follow its next_operation; do not replay.",
                "warning": None,
                "item_status": item_status,
            }

        ledger = ["ledger"]
        references = ["accepted-artifact-reference", "ledger"]
        publication = ["immutable-artifact", *references]
        valid = (
            committed("pause", ledger),
            committed("submit-review", references),
            committed("accept-checkpoint", publication),
            committed("complete", ledger),
            committed("complete", references),
            committed("complete", publication),
        )
        unavailable: dict[str, contracts.JsonValue] = {
            **valid[0],
            "status": "committed-with-warning",
            "warning": {"message": "Current status is unavailable.", "recovery": "Inspect the read failure."},
            "item_status": {
                "status": "unavailable",
                "item_id": "work-a",
                "resource": str(roots.database_path),
                "code": "ITEM_STATUS_UNAVAILABLE",
                "message": "The transition committed; the later read failed.",
                "recovery": "Do not replay the committed transition; diagnose the read failure.",
            },
        }
        valid = (*valid, unavailable)
        invalid: tuple[dict[str, contracts.JsonValue], ...] = (
            *(committed(kind, ledger) for kind in ("continue", "dispatch", "inspect", "report-blocker")),
            committed("pause", ["immutable-artifact"]),
            committed("pause", publication),
            committed("pause", ["ledger", "ledger"]),
            committed("submit-review", ledger),
            committed("accept-checkpoint", ledger),
            committed("complete", ["immutable-artifact"]),
            committed("complete", ["accepted-artifact-reference"]),
            committed("complete", ["ledger", "accepted-artifact-reference"]),
            dict[str, contracts.JsonValue](unavailable, changed_surfaces=["immutable-artifact"]),
            dict[str, contracts.JsonValue](unavailable, status="committed", warning=None),
        )

        with native_tools() as native:

            async def advertised_schema_scenario() -> None:
                async with Client(native.server) as client:
                    for content in valid:
                        await client.session.validate_tool_result(
                            mcp_server.TRANSITION_TOOL, CallToolResult(content=[], structured_content=content)
                        )
                    for content in invalid:
                        with self.subTest(content=content), self.assertRaises(RuntimeError):
                            await client.session.validate_tool_result(
                                mcp_server.TRANSITION_TOOL, CallToolResult(content=[], structured_content=content)
                            )

            _run_async(advertised_schema_scenario())

    def test_negotiated_numeric_inputs_reach_strict_request_records_without_coercion(self) -> None:
        temporary, project, roots = self._project()
        self.addCleanup(temporary.cleanup)
        brief_reference = SQLiteWorkStore(roots.database_path).validated_snapshot().artifact_references[0]

        async def scenario() -> tuple[tuple[CallToolResult, str], ...]:
            parameters = StdioServerParameters(command=sys.executable, args=["-m", "pinboard.mcp"], cwd=Path.cwd())
            async with (
                stdio_client(parameters) as streams,
                ClientSession(*streams) as session,
            ):
                await session.initialize()
                common: dict[str, contracts.JsonValue] = {
                    "project_root": str(project),
                    "work_root": str(roots.work_root),
                }
                artifact = {
                    "artifact_ref_id": int(brief_reference.artifact_ref_id),
                    "selector": brief_reference.selector,
                    "sha256": brief_reference.content_sha256,
                    "size_bytes": brief_reference.size_bytes,
                }
                return (
                    (
                        await session.call_tool(
                            mcp_server.ACTIONS_TOOL,
                            _mcp_arguments(
                                mcp_server.ACTIONS_TOOL,
                                common | {"role": "project", "lease_id": None},
                            ),
                        ),
                        "ACTIONS_INVALID",
                    ),
                    (
                        await session.call_tool(
                            mcp_server.ACTIONS_TOOL,
                            _mcp_arguments(
                                mcp_server.ACTIONS_TOOL,
                                common | {"role": "observer", "generation": None},
                            ),
                        ),
                        "ACTIONS_INVALID",
                    ),
                    (
                        await session.call_tool(
                            mcp_server.ACTIONS_TOOL,
                            _mcp_arguments(
                                mcp_server.ACTIONS_TOOL,
                                common | {"role": "worker", "lease_id": "attempt-lease-a", "generation": "3"},
                            ),
                        ),
                        "ACTIONS_INVALID",
                    ),
                    (
                        await session.call_tool(
                            mcp_server.ACTIONS_TOOL,
                            _mcp_arguments(
                                mcp_server.ACTIONS_TOOL,
                                common | {"role": "worker", "lease_id": "attempt-lease-a", "generation": True},
                            ),
                        ),
                        "ACTIONS_INVALID",
                    ),
                    (
                        await session.call_tool(
                            mcp_server.ARTIFACT_VERIFY_TOOL,
                            common | artifact | {"artifact_ref_id": str(brief_reference.artifact_ref_id)},
                        ),
                        "ARTIFACT_VERIFY_INVALID",
                    ),
                    (
                        await session.call_tool(
                            mcp_server.ARTIFACT_VERIFY_TOOL,
                            common | artifact | {"artifact_ref_id": True},
                        ),
                        "ARTIFACT_VERIFY_INVALID",
                    ),
                    (
                        await session.call_tool(
                            mcp_server.ARTIFACT_VERIFY_TOOL,
                            common | artifact | {"size_bytes": str(brief_reference.size_bytes)},
                        ),
                        "ARTIFACT_VERIFY_INVALID",
                    ),
                    (
                        await session.call_tool(
                            mcp_server.ARTIFACT_VERIFY_TOOL,
                            common | artifact | {"size_bytes": True},
                        ),
                        "ARTIFACT_VERIFY_INVALID",
                    ),
                )

        for result, expected_code in _run_async(scenario()):
            self.assertFalse(result.is_error)
            content = result.structured_content
            self.assertIsInstance(content, dict)
            self.assertEqual(expected_code, content["code"])
            self.assertFalse(content["state_changed"])
            self.assertEqual([], content["changed_surfaces"])

    def test_negotiated_schemas_reject_cross_parent_action_identities(self) -> None:
        temporary, project, roots = self._project()
        self.addCleanup(temporary.cleanup)
        token = mcp_execution.CancellationToken()
        common = (str(project), str(roots.work_root))
        action_result = msgspec.json.decode(
            msgspec.json.encode(
                mcp_execution.wire_content(
                    mcp_reads._read_actions(
                        {
                            "request": {
                                "project_root": common[0],
                                "work_root": common[1],
                                "role": "project",
                                "action_id": {"kind": "continue", "subject": "work-a-1"},
                            }
                        },
                        token,
                        profile=host_profiles.HostProfile.UNMEASURED,
                    ).record
                )
            )
        )
        attempt_result = msgspec.json.decode(
            msgspec.json.encode(
                mcp_execution.wire_content(
                    mcp_reads._read_attempt_inspection(
                        {
                            "project_root": common[0],
                            "work_root": common[1],
                            "attempt_id": "work-a-1",
                            "reconciliation": None,
                        },
                        token,
                    ).record
                )
            )
        )
        assert isinstance(action_result, dict)
        assert isinstance(attempt_result, dict)

        wrong_action_subject = deepcopy(action_result)
        action = wrong_action_subject["actions"][0]
        assert isinstance(action, dict)
        action["subject"] = "work-a-2"

        wrong_next_operation = deepcopy(attempt_result)
        continuation = wrong_next_operation["continuation"]
        assert isinstance(continuation, dict)
        operation = continuation["next_operation"]
        assert isinstance(operation, dict)
        selected_action = operation["action"]
        assert isinstance(selected_action, dict)
        selected_action["attempt_id"] = "work-a-2"

        wrong_legal_action = deepcopy(attempt_result)
        continuation = wrong_legal_action["continuation"]
        assert isinstance(continuation, dict)
        legal_action = continuation["legal_actions"][0]
        assert isinstance(legal_action, dict)
        legal_action["attempt_id"] = "work-a-2"

        with native_tools() as native:

            async def scenario() -> None:
                async with Client(native.server) as client:
                    await client.session.validate_tool_result(
                        mcp_server.ACTIONS_TOOL,
                        CallToolResult(content=[], structured_content=action_result),
                    )
                    await client.session.validate_tool_result(
                        mcp_server.ATTEMPT_INSPECT_TOOL,
                        CallToolResult(content=[], structured_content=attempt_result),
                    )
                    for tool_name, invalid in (
                        (mcp_server.ACTIONS_TOOL, wrong_action_subject),
                        (mcp_server.ATTEMPT_INSPECT_TOOL, wrong_next_operation),
                        (mcp_server.ATTEMPT_INSPECT_TOOL, wrong_legal_action),
                    ):
                        with self.assertRaises(RuntimeError):
                            await client.session.validate_tool_result(
                                tool_name,
                                CallToolResult(content=[], structured_content=invalid),
                            )

            _run_async(scenario())

    def test_attempt_projection_preserves_every_closed_continuation_without_parent_duplicates(self) -> None:
        forbidden = query_models.FORBIDDEN_ROUTES
        attempt_capability = decision_models.MutationActionCapability(AttemptId("attempt-1"), "Attempt action", "1")
        item_capability = decision_models.MutationActionCapability(WorkItemId("item-1"), "Item action", "1")
        resume = decision_models.ResumeAction(item_capability)
        common = ("pinboard-attempt-continuation/v2", "attempt-1", "item-1", 1, "owner-task", False, False)
        continuations: tuple[query_models.AttemptContinuation, ...] = (
            query_models.ActiveAttemptContinuation(
                *common,
                query_models.ActiveActionContinuation(decision_models.ContinueAction(attempt_capability), "Continue."),
                (
                    decision_models.ContinueAction(attempt_capability),
                    decision_models.ReviseWorkItemAction(item_capability),
                ),
                forbidden,
                decision_batch=None,
            ),
            query_models.ReviewAttemptContinuation(
                *common,
                query_models.ReviewContinuation("attempt-1", "candidate-1", "runtime-subagent"),
                (
                    decision_models.AcceptCheckpointAction(attempt_capability),
                    decision_models.ReturnForCorrectionAction(attempt_capability),
                ),
                forbidden,
                decision_batch=None,
            ),
            query_models.PausedAttemptContinuation(
                *common,
                query_models.HeldActionContinuation(resume, "Resume."),
                (resume,),
                forbidden,
                None,
                "Waiting for the maintainer's choice.",
                unblockers.HumanDecisionPayload("Which option does the maintainer choose?"),
            ),
            query_models.BlockedAttemptContinuation(
                *common,
                query_models.DependencyContinuation(("dependency-1",)),
                (resume,),
                forbidden,
                decision_batch=None,
                unblocker=unblockers.ItemsToFinishPayload(("dependency-1",)),
            ),
            query_models.TerminalAttemptContinuation(
                "pinboard-attempt-continuation/v2",
                "attempt-1",
                "item-1",
                1,
                None,
                True,
                False,
                None,
                (),
                forbidden,
            ),
        )

        for continuation in continuations:
            with self.subTest(state=continuation.state):
                presented = mcp_reads._mcp_attempt_continuation(continuation)
                encoded = msgspec.to_builtins(presented)
                assert isinstance(encoded, dict)
                self.assertEqual("attempt-1", encoded["attempt_id"])
                self.assertEqual("item-1", encoded["item_id"])
                self.assertNotIn("attempt_id", encoded.get("next_operation") or {})
                for action_identity in encoded["legal_actions"]:
                    self.assertEqual({"target", "action_kind"}, set(action_identity))

        terminal = msgspec.to_builtins(mcp_reads._mcp_attempt_continuation(continuations[-1]))
        assert isinstance(terminal, dict)
        with self.assertRaises(msgspec.ValidationError):
            msgspec.convert({**terminal, "terminal": False}, type=contracts.TerminalAttemptContinuation, strict=True)

    def test_sdk_stdio_workflow_discovery_and_verification_are_read_only(self) -> None:
        temporary, project, roots = self._project()
        self.addCleanup(temporary.cleanup)
        before = SQLiteWorkStore(roots.database_path).validated_snapshot()
        brief_reference = before.artifact_references[0]
        brief_bytes = (roots.work_root / brief_reference.selector).read_bytes()
        view_files = tuple(
            sorted(
                path.relative_to(roots.work_root) for path in (roots.work_root / "views").rglob("*") if path.is_file()
            )
        )

        async def scenario() -> tuple[CallToolResult, ...]:
            parameters = StdioServerParameters(command=sys.executable, args=["-m", "pinboard.mcp"], cwd=Path.cwd())
            async with (
                stdio_client(parameters) as streams,
                ClientSession(*streams) as session,
            ):
                await session.initialize()
                common: dict[str, contracts.JsonValue] = {
                    "project_root": str(project),
                    "work_root": str(roots.work_root),
                }
                continue_id: dict[str, contracts.JsonValue] = {"kind": "continue", "subject": "work-a-1"}
                return (
                    await session.call_tool(mcp_server.OVERVIEW_TOOL, common | {"max_items": 25, "continuation": None}),
                    await session.call_tool(
                        mcp_server.ACTIONS_TOOL, _mcp_arguments(mcp_server.ACTIONS_TOOL, common | {"role": "observer"})
                    ),
                    await session.call_tool(
                        mcp_server.ACTIONS_TOOL, _mcp_arguments(mcp_server.ACTIONS_TOOL, common | {"role": "project"})
                    ),
                    await session.call_tool(
                        mcp_server.ACTIONS_TOOL,
                        _mcp_arguments(
                            mcp_server.ACTIONS_TOOL,
                            common
                            | {
                                "role": "project",
                                "action_id": continue_id,
                            },
                        ),
                    ),
                    await session.call_tool(
                        mcp_server.ACTIONS_TOOL,
                        _mcp_arguments(
                            mcp_server.ACTIONS_TOOL,
                            common
                            | {
                                "role": "worker",
                                "lease_id": "attempt-lease-a",
                                "generation": 3,
                            },
                        ),
                    ),
                    await session.call_tool(
                        mcp_server.ACTIONS_TOOL,
                        _mcp_arguments(
                            mcp_server.ACTIONS_TOOL,
                            common | {"role": "preparer", "lease_id": "missing-lease", "generation": 1},
                        ),
                    ),
                    await session.call_tool(
                        mcp_server.ACTIONS_TOOL,
                        _mcp_arguments(
                            mcp_server.ACTIONS_TOOL, common | {"role": "worker", "lease_id": "attempt-lease-a"}
                        ),
                    ),
                    await session.call_tool(
                        mcp_server.ATTEMPT_INSPECT_TOOL,
                        common | {"attempt_id": "work-a-1", "reconciliation": None},
                    ),
                    await session.call_tool(
                        mcp_server.ARTIFACT_VERIFY_TOOL,
                        common
                        | {
                            "artifact_ref_id": int(brief_reference.artifact_ref_id),
                            "selector": brief_reference.selector,
                            "sha256": brief_reference.content_sha256,
                            "size_bytes": brief_reference.size_bytes,
                        },
                    ),
                    await session.call_tool(
                        mcp_server.ARTIFACT_VERIFY_TOOL,
                        common
                        | {
                            "artifact_ref_id": int(brief_reference.artifact_ref_id),
                            "selector": brief_reference.selector,
                            "sha256": "0" * 64,
                            "size_bytes": brief_reference.size_bytes,
                        },
                    ),
                )

        (
            overview,
            observer,
            project_actions,
            selected_action,
            worker,
            preparer,
            invalid_worker,
            attempt,
            verified,
            mismatch,
        ) = _run_async(scenario())
        for successful in (overview, observer, project_actions, selected_action, worker, attempt, verified):
            self.assertFalse(successful.is_error)
            self.assertIsInstance(successful.structured_content, dict)
        overview_content = overview.structured_content
        assert isinstance(overview_content, dict)
        self.assertEqual("pinboard-overview/v11", overview_content["schema"])
        self.assertEqual("sqlite-v21", overview_content["authority"])
        self.assertEqual(
            ["work-a-1"], [row["attempt_id"] for row in overview_content["items"] if row["state"] == "active"]
        )
        observer_content = observer.structured_content
        assert isinstance(observer_content, dict)
        self.assertEqual(["inspect"], [value["action_id"]["kind"] for value in observer_content["actions"]])
        project_content = project_actions.structured_content
        assert isinstance(project_content, dict)
        self.assertTrue(project_content["actions"])
        self.assertTrue(all(value["input_contract"] is not None for value in project_content["actions"]))
        selected_content = selected_action.structured_content
        assert isinstance(selected_content, dict)
        self.assertEqual(
            [{"kind": "continue", "subject": "work-a-1"}],
            [value["action_id"] for value in selected_content["actions"]],
        )
        worker_content = worker.structured_content
        assert isinstance(worker_content, dict)
        self.assertIn("continue", [value["action_id"]["kind"] for value in worker_content["actions"]])
        for failure, code in (
            (preparer, "ACTION_NOT_AVAILABLE"),
            (invalid_worker, "ACTIONS_INVALID"),
            (mismatch, "ARTIFACT_REFERENCE_MISMATCH"),
        ):
            self.assertFalse(failure.is_error)
            failure_content = failure.structured_content
            assert isinstance(failure_content, dict)
            self.assertEqual(code, failure_content["code"])
            self.assertFalse(failure_content["state_changed"])
            self.assertEqual([], failure_content["changed_surfaces"])
        attempt_content = attempt.structured_content
        assert isinstance(attempt_content, dict)
        self.assertEqual("work-a-1", attempt_content["continuation"]["attempt_id"])
        self.assertEqual(brief_reference.content_sha256, attempt_content["accepted_brief"]["sha256"])
        verified_content = verified.structured_content
        assert isinstance(verified_content, dict)
        self.assertEqual("pinboard-verified-artifact-reference/v1", verified_content["schema"])
        self.assertTrue(verified_content["verified"])
        self.assertEqual(before, SQLiteWorkStore(roots.database_path).validated_snapshot())
        self.assertEqual(brief_bytes, (roots.work_root / brief_reference.selector).read_bytes())
        self.assertEqual(
            view_files,
            tuple(
                sorted(
                    path.relative_to(roots.work_root)
                    for path in (roots.work_root / "views").rglob("*")
                    if path.is_file()
                )
            ),
        )

    def test_workflow_read_handlers_cover_success_and_structured_rejections(self) -> None:
        temporary, project, roots = self._project()
        self.addCleanup(temporary.cleanup)
        token = mcp_execution.CancellationToken()
        reference = SQLiteWorkStore(roots.database_path).validated_snapshot().artifact_references[0]
        common = (str(project), str(roots.work_root))

        results = (
            (
                mcp_server.OVERVIEW_TOOL,
                mcp_reads._read_overview(
                    {"project_root": common[0], "work_root": common[1], "max_items": 25, "continuation": None},
                    token,
                    host_profiles.HostProfile.UNMEASURED,
                ),
            ),
            (
                mcp_server.OVERVIEW_TOOL,
                mcp_reads._read_overview(
                    {"project_root": "", "work_root": str(roots.work_root), "max_items": 25, "continuation": None},
                    token,
                    host_profiles.HostProfile.UNMEASURED,
                ),
            ),
            (
                mcp_server.ACTIONS_TOOL,
                mcp_reads._read_actions(
                    {"request": {"project_root": common[0], "work_root": common[1], "role": "observer"}},
                    token,
                    profile=host_profiles.HostProfile.UNMEASURED,
                ),
            ),
            (
                mcp_server.ACTIONS_TOOL,
                mcp_reads._read_actions(
                    {"request": {"project_root": common[0], "work_root": common[1], "role": "project"}},
                    token,
                    profile=host_profiles.HostProfile.UNMEASURED,
                ),
            ),
            (
                mcp_server.ACTIONS_TOOL,
                mcp_reads._read_actions(
                    {
                        "request": {
                            "project_root": common[0],
                            "work_root": common[1],
                            "role": "worker",
                            "lease_id": "attempt-lease-a",
                            "generation": 3,
                            "action_id": None,
                        }
                    },
                    token,
                    profile=host_profiles.HostProfile.UNMEASURED,
                ),
            ),
            (
                mcp_server.ACTIONS_TOOL,
                mcp_reads._read_actions(
                    {
                        "request": {
                            "project_root": common[0],
                            "work_root": common[1],
                            "role": "preparer",
                            "lease_id": "missing-lease",
                            "generation": 1,
                            "action_id": None,
                        }
                    },
                    token,
                    profile=host_profiles.HostProfile.UNMEASURED,
                ),
            ),
            (
                mcp_server.ACTIONS_TOOL,
                mcp_reads._read_actions(
                    {
                        "request": {
                            "project_root": common[0],
                            "work_root": common[1],
                            "role": "worker",
                            "lease_id": "attempt-lease-a",
                            "generation": None,
                            "action_id": None,
                        }
                    },
                    token,
                    profile=host_profiles.HostProfile.UNMEASURED,
                ),
            ),
            (
                mcp_server.ACTIONS_TOOL,
                mcp_reads._read_actions(
                    {
                        "request": {
                            "project_root": common[0],
                            "work_root": common[1],
                            "role": "project",
                            "action_id": {"kind": "continue", "subject": "missing"},
                        }
                    },
                    token,
                    profile=host_profiles.HostProfile.UNMEASURED,
                ),
            ),
            (
                mcp_server.ATTEMPT_INSPECT_TOOL,
                mcp_reads._read_attempt_inspection(
                    {
                        "project_root": common[0],
                        "work_root": common[1],
                        "attempt_id": "work-a-1",
                        "reconciliation": None,
                    },
                    token,
                ),
            ),
            (
                mcp_server.ATTEMPT_INSPECT_TOOL,
                mcp_reads._read_attempt_inspection(
                    {
                        "project_root": common[0],
                        "work_root": common[1],
                        "attempt_id": "missing-attempt",
                        "reconciliation": None,
                    },
                    token,
                ),
            ),
            (
                mcp_server.ATTEMPT_INSPECT_TOOL,
                mcp_reads._read_attempt_inspection(
                    {"project_root": common[0], "work_root": common[1], "attempt_id": "", "reconciliation": None}, token
                ),
            ),
            (
                mcp_server.ARTIFACT_VERIFY_TOOL,
                mcp_reads._verify_artifact(
                    {
                        "project_root": common[0],
                        "work_root": common[1],
                        "artifact_ref_id": int(reference.artifact_ref_id),
                        "selector": reference.selector,
                        "sha256": reference.content_sha256,
                        "size_bytes": reference.size_bytes,
                    },
                    token,
                ),
            ),
            (
                mcp_server.ARTIFACT_VERIFY_TOOL,
                mcp_reads._verify_artifact(
                    {
                        "project_root": common[0],
                        "work_root": common[1],
                        "artifact_ref_id": 999,
                        "selector": reference.selector,
                        "sha256": reference.content_sha256,
                        "size_bytes": reference.size_bytes,
                    },
                    token,
                ),
            ),
            (
                mcp_server.ARTIFACT_VERIFY_TOOL,
                mcp_reads._verify_artifact(
                    {
                        "project_root": common[0],
                        "work_root": common[1],
                        "artifact_ref_id": int(reference.artifact_ref_id),
                        "selector": reference.selector,
                        "sha256": "0" * 64,
                        "size_bytes": reference.size_bytes,
                    },
                    token,
                ),
            ),
            (
                mcp_server.ARTIFACT_VERIFY_TOOL,
                mcp_reads._verify_artifact(
                    {
                        "project_root": common[0],
                        "work_root": common[1],
                        "artifact_ref_id": int(reference.artifact_ref_id),
                        "selector": "",
                        "sha256": reference.content_sha256,
                        "size_bytes": reference.size_bytes,
                    },
                    token,
                ),
            ),
        )

        async def validate() -> None:
            with native_tools() as native:
                async with Client(native.server) as client:
                    for tool_name, result in results:
                        with self.subTest(tool_name=tool_name, classification=result.classification):
                            await client.session.validate_tool_result(
                                tool_name,
                                CallToolResult(
                                    content=[], structured_content=mcp_execution.wire_content(result.record)
                                ),
                            )

        _run_async(validate())

        artifact_path = roots.work_root / reference.selector
        artifact_path.write_bytes(b"corrupt")
        corrupted = mcp_reads._verify_artifact(
            {
                "project_root": common[0],
                "work_root": common[1],
                "artifact_ref_id": int(reference.artifact_ref_id),
                "selector": reference.selector,
                "sha256": reference.content_sha256,
                "size_bytes": reference.size_bytes,
            },
            token,
        )
        self.assertIsInstance(corrupted.record, contracts.ArtifactBytesInvalid)
        self.assertEqual("ARTIFACT_BYTES_INVALID", mcp_execution.wire_content(corrupted.record)["code"])

    def test_uninitialized_work_root_returns_typed_read_and_write_rejections(self) -> None:
        temporary, project, roots = self._project()
        self.addCleanup(temporary.cleanup)
        uninitialized = project / "uninitialized-work"
        uninitialized.mkdir()
        token = mcp_execution.CancellationToken()

        results = (
            (
                mcp_server.OVERVIEW_TOOL,
                "OVERVIEW_INVALID",
                mcp_reads._read_overview(
                    {
                        "project_root": str(project),
                        "work_root": str(uninitialized),
                        "max_items": 25,
                        "continuation": None,
                    },
                    token,
                    host_profiles.HostProfile.UNMEASURED,
                ),
            ),
            (
                mcp_server.PROPOSAL_CREATE_TOOL,
                "PROPOSAL_INVALID",
                mcp_mutations._proposal_created(
                    {
                        "project_root": str(project),
                        "work_root": str(uninitialized),
                        "proposal": proposal_input(),
                        "actor_task_id": "mcp-test-task",
                        "actor_host_id": "local",
                    },
                    token,
                ),
            ),
        )
        for tool_name, code, result in results:
            with self.subTest(tool_name=tool_name):
                content = mcp_execution.wire_content(result.record)
                self.assertEqual("rejected", content["status"])
                self.assertEqual(code, content["code"])
                message = content["message"]
                self.assertIsInstance(message, str)
                assert isinstance(message, str)
                self.assertIn(str(roots.work_root), message)
                self.assertFalse(content["state_changed"])
                self.assertEqual("unchanged", content["effect"])
                self.assertEqual("correct-input", content["retry"])
                self.assertEqual([], content["changed_surfaces"])
        self.assertFalse((uninitialized / "state.sqlite3").exists())

    def test_mcp_cancellation_releases_running_and_queued_admission(self) -> None:  # noqa: C901, PLR0915 - one MCP cancellation journey
        executor = mcp_execution.BoundedExecutor(worker_count=1, unfinished_limit=2)
        diagnostics_stream = io.StringIO()
        diagnostics = mcp_execution.Diagnostics(diagnostics_stream, event_limit=16, line_limit=256)
        server = mcp_server.create_server(executor, diagnostics)
        original_emit = diagnostics.emit
        running_started = threading.Event()
        running_release = threading.Event()
        queued_effect = threading.Event()
        cooperative_cancelled = threading.Event()
        cancellation_events = (threading.Event(), threading.Event())
        token_cancellation_events = (threading.Event(), threading.Event())
        cancellations_lock = threading.Lock()
        cancellation_count = 0
        token_cancellation_count = 0
        calls_lock = threading.Lock()
        call_count = 0
        admitted = (threading.Event(), threading.Event())
        executions: list[mcp_execution.Execution[dict[str, contracts.JsonValue]]] = []
        original_submit = executor.submit
        original_cancel = mcp_execution.CancellationToken.cancel

        def controlled_read(
            _raw: Mapping[str, contracts.JsonValue],
            token: mcp_execution.CancellationToken,
        ) -> mcp_execution.TypedOperationResult[contracts.ItemStatusResult]:
            nonlocal call_count
            with calls_lock:
                call_count += 1
                if call_count > 1:
                    queued_effect.set()
            running_started.set()
            if not running_release.wait(30):
                raise AssertionError("The MCP operation was not released.")
            try:
                token.checkpoint()
            except mcp_execution.OperationCancelled:
                cooperative_cancelled.set()
                raise
            raise AssertionError("The running call must reach its cancelled checkpoint.")

        def observed_submit(
            callback: Callable[[mcp_execution.CancellationToken], dict[str, contracts.JsonValue]],
        ) -> mcp_execution.Execution[dict[str, contracts.JsonValue]] | mcp_execution.ExecutorSaturated:
            execution = original_submit(callback)
            if not isinstance(execution, mcp_execution.ExecutorSaturated):
                executions.append(execution)
                admitted[len(executions) - 1].set()
            return execution

        def observed_emit(
            *,
            event: mcp_execution.TraceEvent,
            request_id: int | None,
            operation: str | None,
            project_id: str | None,
            duration_ms: int | None,
            classification: str | None,
            commit_reference: str | None,
            capture_selector: str | None,
        ) -> None:
            nonlocal cancellation_count
            original_emit(
                event=event,
                request_id=request_id,
                operation=operation,
                project_id=project_id,
                duration_ms=duration_ms,
                classification=classification,
                commit_reference=commit_reference,
                capture_selector=capture_selector,
            )
            if classification == "cancelled":
                with cancellations_lock:
                    cancellation_events[cancellation_count].set()
                    cancellation_count += 1

        def observed_cancel(token: mcp_execution.CancellationToken) -> None:
            nonlocal token_cancellation_count
            original_cancel(token)
            with cancellations_lock:
                token_cancellation_events[token_cancellation_count].set()
                token_cancellation_count += 1

        async def scenario() -> CallToolResult:
            busy: CallToolResult | None = None
            client_send, server_receive = anyio.create_memory_object_stream[SessionMessage | Exception](0)
            server_send, client_receive = anyio.create_memory_object_stream[SessionMessage](0)
            lowlevel = server._lowlevel_server

            async def run_server() -> None:
                await lowlevel.run(
                    server_receive,
                    server_send,
                    lowlevel.create_initialization_options(),
                )

            async with server_receive, server_send, client_receive, anyio.create_task_group() as server_tasks:
                server_tasks.start_soon(run_server)
                async with client_send, ClientSession(client_receive, client_send) as session:
                    await session.initialize()
                    arguments = {
                        "request": {
                            "project_root": "/project",
                            "work_root": "/work",
                            "operation": "item",
                            "item_id": "item",
                        }
                    }
                    with (
                        patch.object(
                            mcp_server, "ITEM_STATUS", replace(mcp_server.ITEM_STATUS, operate=controlled_read)
                        ),
                        patch.object(executor, "submit", observed_submit),
                        patch.object(diagnostics, "emit", observed_emit),
                        patch.object(mcp_execution.CancellationToken, "cancel", observed_cancel),
                    ):
                        active = asyncio.create_task(session.call_tool(mcp_server.ITEM_STATUS_TOOL, arguments))
                        await _wait_for(admitted[0])
                        await _wait_for(running_started)
                        queued = asyncio.create_task(session.call_tool(mcp_server.ITEM_STATUS_TOOL, arguments))
                        await _wait_for(admitted[1])

                        busy = await session.call_tool(mcp_server.ITEM_STATUS_TOOL, arguments)
                        if not isinstance(busy, CallToolResult):
                            raise AssertionError("The saturated tool returned an unexpected MCP result.")

                        queued.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await queued
                        await _wait_for(cancellation_events[0])
                        await _wait_for(executions[1].finished)
                        self.assertFalse(queued_effect.is_set())

                        active.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await active
                        self.assertFalse(cancellation_events[1].is_set())
                        await _wait_for(token_cancellation_events[1])
                        running_release.set()
                        await _wait_for(cancellation_events[1])
                        await _wait_for(executions[0].finished)
                await client_send.aclose()

            self.assertTrue(cooperative_cancelled.is_set())
            replacement = executor.submit(lambda token: token.cancelled)
            assert not isinstance(replacement, mcp_execution.ExecutorSaturated)
            self.assertFalse(await replacement.result())
            assert busy is not None
            return busy

        try:
            busy = _run_async(scenario())
        finally:
            running_release.set()
            executor.shutdown()

        self.assertEqual(2, diagnostics_stream.getvalue().count("classification=cancelled"))
        busy_content = busy.structured_content
        self.assertIsInstance(busy_content, dict)
        self.assertEqual("busy", busy_content["status"])
        self.assertEqual("EXECUTOR_BUSY", busy_content["code"])
        self.assertFalse(busy_content["state_changed"])
        self.assertEqual("retry-same-input", busy_content["retry"])
        self.assertIn("classification=busy", diagnostics_stream.getvalue())

    def test_trace_preflight_shares_admission_and_allows_unrelated_responses(self) -> None:  # noqa: PLR0915 - one controlled admission/cancellation journey
        temporary, project, roots = self._project()
        self.addCleanup(temporary.cleanup)
        executor = mcp_execution.BoundedExecutor(worker_count=2, unfinished_limit=3)
        diagnostics = mcp_execution.Diagnostics(io.StringIO(), event_limit=20, line_limit=256)
        automatic = mcp_execution.AutomaticCapture(mcp_common.select_capture_item)
        preflight_started = threading.Event()
        preflight_release = threading.Event()
        second_started = threading.Event()
        second_release = threading.Event()
        queued_admitted = threading.Event()
        cancelled = threading.Event()
        target_ran = threading.Event()
        loop_thread = threading.get_ident()
        resolutions: list[int] = []
        arguments: dict[str, contracts.JsonValue] = {
            "request": {
                "project_root": str(project),
                "work_root": str(roots.work_root),
                "operation": "item",
                "item_id": "work-a",
            }
        }

        def resolve(
            _capture: mcp_execution.AutomaticCapture, _project: str, _arguments: dict[str, contracts.JsonValue]
        ) -> mcp_execution.AutomaticCaptureResolution:
            resolutions.append(threading.get_ident())
            preflight_started.set()
            self.assertNotEqual(loop_thread, threading.get_ident())
            if not preflight_release.wait(10):
                raise AssertionError("Trace preflight was not released.")
            return mcp_execution.AutomaticCaptureResolution(
                None, mcp_execution.SettingEffects("none", "none", "none"), False
            )

        def target(
            token: mcp_execution.CancellationToken,
        ) -> mcp_execution.TypedOperationResult[contracts.ItemStatusResult]:
            target_ran.set()
            return mcp_reads._read_item_status(arguments, token)

        async def request(
            number: int, capture: mcp_execution.AutomaticCapture | None
        ) -> dict[str, contracts.JsonValue]:
            return await mcp_execution._run_request(
                executor,
                diagnostics,
                number,
                mcp_server.ITEM_STATUS_TOOL,
                str(project),
                target,
                arguments=arguments,
                capture=capture,
                target_read_only=False,
            )

        def hold_second(_token: mcp_execution.CancellationToken) -> None:
            second_started.set()
            if not second_release.wait(10):
                raise AssertionError("Second worker was not released.")

        original_submit = executor.submit
        original_cancel = mcp_execution.CancellationToken.cancel

        def admit(
            callback: Callable[[mcp_execution.CancellationToken], dict[str, contracts.JsonValue]],
        ) -> mcp_execution.Execution[dict[str, contracts.JsonValue]]:
            submitted = original_submit(callback)
            assert not isinstance(submitted, mcp_execution.ExecutorSaturated)
            queued_admitted.set()
            return submitted

        def cancel(token: mcp_execution.CancellationToken) -> None:
            original_cancel(token)
            cancelled.set()

        async def scenario() -> None:
            active = asyncio.create_task(request(1, automatic))
            await _wait_for(preflight_started)
            self.assertFalse(active.done())
            self.assertFalse(target_ran.is_set())
            unrelated = await request(2, None)
            self.assertEqual("work-a", unrelated["item_id"])
            target_ran.clear()
            second = executor.submit(hold_second)
            assert not isinstance(second, mcp_execution.ExecutorSaturated)
            await _wait_for(second_started)
            with patch.object(executor, "submit", side_effect=admit):
                queued = asyncio.create_task(request(3, automatic))
                await _wait_for(queued_admitted)
            saturated = await request(4, automatic)
            self.assertEqual("EXECUTOR_BUSY", saturated["code"])
            self.assertEqual("unchanged", saturated["effect"])
            self.assertEqual(1, len(resolutions))
            queued.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await queued
            with patch.object(mcp_execution.CancellationToken, "cancel", side_effect=cancel, autospec=True):
                active.cancel()
                await _wait_for(cancelled)
                self.assertFalse(active.done())
                preflight_release.set()
                with self.assertRaises(ToolError):
                    await active
            self.assertFalse(target_ran.is_set())
            self.assertEqual(1, len(resolutions))
            second_release.set()
            await second.result()
            replacement = await request(5, automatic)
            self.assertEqual("work-a", replacement["item_id"])
            self.assertTrue(target_ran.is_set())

        try:
            with patch.object(mcp_execution.AutomaticCapture, "resolve", autospec=True, side_effect=resolve):
                _run_async(scenario())
        finally:
            preflight_release.set()
            second_release.set()
            executor.shutdown()

    def test_trace_publication_holds_admission_and_cancelled_mutation_returns_its_commit(self) -> None:  # noqa: PLR0915 - one real commit/publication/cancellation journey
        temporary, project, roots = self._project()
        self.addCleanup(temporary.cleanup)
        trace_directory = Path(temporary.name) / "private-traces"
        trace_directory.mkdir()
        capture = mcp_execution.SemanticCapture(trace_directory)
        executor = mcp_execution.BoundedExecutor(worker_count=1, unfinished_limit=1)
        transport = mcp_server.create_server(
            executor,
            mcp_execution.Diagnostics(io.StringIO(), event_limit=10, line_limit=256),
            capture,
        )
        publishing = threading.Event()
        release = threading.Event()
        cancelled = threading.Event()
        loop_thread = threading.get_ident()
        original_publish = mcp_execution.create_immutable
        original_cancel = mcp_execution.CancellationToken.cancel

        def publish(path: Path, content: bytes) -> bool:
            publishing.set()
            self.assertNotEqual(loop_thread, threading.get_ident())
            if not release.wait(10):
                raise AssertionError("Trace publication was not released.")
            return original_publish(path, content)

        def cancel(token: mcp_execution.CancellationToken) -> None:
            original_cancel(token)
            cancelled.set()

        async def scenario() -> CallToolResult:
            pending = asyncio.create_task(
                transport.call_tool(
                    mcp_server.PROPOSAL_CREATE_TOOL,
                    {
                        "project_root": str(project),
                        "work_root": str(roots.work_root),
                        "proposal": proposal_input(),
                        "actor_task_id": "mcp-test-task",
                        "actor_host_id": "local",
                    },
                )
            )
            await _wait_for(publishing)
            self.assertFalse(pending.done())
            self.assertIsNotNone(SQLiteWorkStore(roots.database_path).read_item_status(WorkItemId("proposal-1")))
            with patch.object(mcp_execution.CancellationToken, "cancel", side_effect=cancel, autospec=True):
                pending.cancel()
                await _wait_for(cancelled)
                self.assertFalse(pending.done())
                busy = await transport.call_tool(
                    mcp_server.ITEM_STATUS_TOOL,
                    {
                        "request": {
                            "project_root": str(project),
                            "work_root": str(roots.work_root),
                            "operation": "item",
                            "item_id": "proposal-1",
                        }
                    },
                )
                assert isinstance(busy, CallToolResult) and busy.structured_content is not None
                self.assertEqual("EXECUTOR_BUSY", busy.structured_content["code"])
                self.assertEqual("unchanged", busy.structured_content["effect"])
                release.set()
                result = await pending
            assert isinstance(result, CallToolResult)
            return result

        try:
            with patch.object(mcp_execution, "create_immutable", side_effect=publish):
                result = _run_async(scenario())
        finally:
            release.set()
            executor.shutdown()
        assert result.structured_content is not None
        self.assertEqual("committed", result.structured_content["status"])
        self.assertEqual("do-not-retry", result.structured_content["retry"])
        (trace,) = trace_directory.glob("pinboard-mcp-*.json")
        record = msgspec.json.decode(trace.read_bytes())
        self.assertEqual("available", record["result"]["availability"])
        self.assertEqual(result.structured_content, record["result"]["value"])
        self.assertIsNotNone(SQLiteWorkStore(roots.database_path).read_item_status(WorkItemId("proposal-1")))

    def test_running_mutation_cancellation_waits_for_committed_result(self) -> None:
        temporary, project, roots = self._project()
        self.addCleanup(temporary.cleanup)
        executor = mcp_execution.BoundedExecutor(worker_count=2, unfinished_limit=4)
        diagnostics_stream = io.StringIO()
        server = mcp_server.create_server(
            executor,
            mcp_execution.Diagnostics(diagnostics_stream, event_limit=16, line_limit=256),
        )
        committed = threading.Event()
        release = threading.Event()
        original_refresh = mcp_common._refresh_affected_views

        def delayed_refresh(
            durable: DurableRoots,
            store: SQLiteWorkStore,
            affected: AffectedViews,
            now: datetime,
        ) -> ViewRefreshResult | UnavailableViewRefresh:
            result = original_refresh(durable, store, affected, now)
            committed.set()
            if not release.wait(2):
                raise AssertionError("The committed mutation was not released.")
            return result

        async def scenario() -> CallToolResult:
            with patch.object(mcp_common, "_refresh_affected_views", delayed_refresh):
                request = asyncio.create_task(
                    server.call_tool(
                        mcp_server.PROPOSAL_CREATE_TOOL,
                        {
                            "project_root": str(project),
                            "work_root": str(roots.work_root),
                            "proposal": proposal_input(),
                            "actor_task_id": "mcp-test-task",
                            "actor_host_id": "local",
                        },
                    )
                )
                await _wait_for(committed)
                request.cancel()
                await asyncio.sleep(0)
                self.assertFalse(request.done())
                release.set()
                result = await request
            if not isinstance(result, CallToolResult):
                raise AssertionError("The mutation tool returned an unexpected MCP result.")
            return result

        try:
            result = _run_async(scenario())
        finally:
            release.set()
            executor.shutdown()

        content = result.structured_content
        self.assertIsInstance(content, dict)
        self.assertEqual("committed", content["status"])
        self.assertTrue(content["state_changed"])
        self.assertIsNotNone(SQLiteWorkStore(roots.database_path).read_item_status(WorkItemId("proposal-1")))
        diagnostics = diagnostics_stream.getvalue()
        self.assertIn("classification=committed", diagnostics)
        self.assertIn("commit=", diagnostics)

    def test_concurrent_calls_keep_request_and_store_identity_isolated(self) -> None:
        first_temporary, first_project, first_roots = self._project()
        second_temporary, second_project, second_roots = self._project()
        self.addCleanup(first_temporary.cleanup)
        self.addCleanup(second_temporary.cleanup)
        executor = mcp_execution.BoundedExecutor(worker_count=2, unfinished_limit=2)
        diagnostics = mcp_execution.Diagnostics(io.StringIO(), event_limit=16, line_limit=256)
        server = mcp_server.create_server(executor, diagnostics)
        barrier = threading.Barrier(2)
        stores: list[tuple[int, Path, SQLiteWorkStore]] = []
        stores_lock = threading.Lock()

        def compose(durable: DurableRoots) -> SQLiteWorkStore:
            store = SQLiteWorkStore(durable.database_path)
            with stores_lock:
                stores.append((threading.get_ident(), durable.database_path, store))
            barrier.wait(2)
            return store

        async def scenario() -> tuple[CallToolResult, CallToolResult]:
            arguments = (
                {
                    "project_root": str(first_project),
                    "work_root": str(first_roots.work_root),
                    "operation": "item",
                    "item_id": "work-a",
                },
                {
                    "project_root": str(second_project),
                    "work_root": str(second_roots.work_root),
                    "operation": "item",
                    "item_id": "work-c",
                },
            )
            with patch.object(mcp_common, "compose_store", compose):
                first, second = await asyncio.gather(
                    *(server.call_tool(mcp_server.ITEM_STATUS_TOOL, {"request": value}) for value in arguments)
                )
            if not isinstance(first, CallToolResult) or not isinstance(second, CallToolResult):
                raise AssertionError("The representative tool returned an unexpected MCP result.")
            return first, second

        try:
            first, second = _run_async(scenario())
        finally:
            executor.shutdown()

        self.assertEqual(self._expected_bytes(first_roots, "work-a"), msgspec.json.encode(first.structured_content))
        self.assertEqual(self._expected_bytes(second_roots, "work-c"), msgspec.json.encode(second.structured_content))
        self.assertEqual(2, len({id(store) for _thread, _path, store in stores}))
        self.assertEqual(
            {first_roots.database_path, second_roots.database_path}, {path for _thread, path, _store in stores}
        )
        self.assertEqual(2, len({thread for thread, _path, _store in stores}))
        self.assertNotIn(threading.get_ident(), {thread for thread, _path, _store in stores})

    def test_structured_rejections_leave_ledger_unchanged_and_duplicate_is_recoverable(self) -> None:
        temporary, project, roots = self._project()
        self.addCleanup(temporary.cleanup)
        executor = mcp_execution.BoundedExecutor(worker_count=2, unfinished_limit=4)
        server = mcp_server.create_server(
            executor,
            mcp_execution.Diagnostics(io.StringIO(), event_limit=16, line_limit=256),
        )
        store = SQLiteWorkStore(roots.database_path)
        before = store.validated_snapshot()
        invalid = {**proposal_input(), "unexpected": True}
        arguments = {
            "project_root": str(project),
            "work_root": str(roots.work_root),
            "actor_task_id": "mcp-test-task",
            "actor_host_id": "local",
        }

        async def scenario() -> tuple[
            tuple[CallToolResult, CallToolResult, CallToolResult],
            stored_state.StoredWorkState,
            CallToolResult,
            CallToolResult,
        ]:
            empty_actor = await server.call_tool(
                mcp_server.PROPOSAL_CREATE_TOOL,
                {**arguments, "proposal": proposal_input(), "actor_task_id": ""},
            )
            malformed_actor = await server.call_tool(
                mcp_server.PROPOSAL_CREATE_TOOL,
                {**arguments, "proposal": proposal_input(), "actor_host_id": "local/host"},
            )
            rejected = await server.call_tool(
                mcp_server.PROPOSAL_CREATE_TOOL,
                {**arguments, "proposal": invalid},
            )
            after_rejection = store.validated_snapshot()
            created = await server.call_tool(
                mcp_server.PROPOSAL_CREATE_TOOL,
                {**arguments, "proposal": proposal_input()},
            )
            duplicate = await server.call_tool(
                mcp_server.PROPOSAL_CREATE_TOOL,
                {**arguments, "proposal": proposal_input()},
            )
            assert isinstance(empty_actor, CallToolResult)
            assert isinstance(malformed_actor, CallToolResult)
            assert isinstance(rejected, CallToolResult)
            assert isinstance(created, CallToolResult)
            assert isinstance(duplicate, CallToolResult)
            return (empty_actor, malformed_actor, rejected), after_rejection, created, duplicate

        try:
            rejections, after_rejection, created, duplicate = _run_async(scenario())
        finally:
            executor.shutdown()

        for rejected in rejections:
            rejected_content = rejected.structured_content
            self.assertIsInstance(rejected_content, dict)
            self.assertEqual("rejected", rejected_content["status"])
            self.assertEqual("PROPOSAL_INVALID", rejected_content["code"])
            self.assertFalse(rejected_content["state_changed"])
            self.assertEqual("unchanged", rejected_content["effect"])
            self.assertEqual("correct-input", rejected_content["retry"])
            self.assertEqual([], rejected_content["changed_surfaces"])
        created_content = created.structured_content
        duplicate_content = duplicate.structured_content
        self.assertIsInstance(created_content, dict)
        self.assertIsInstance(duplicate_content, dict)
        self.assertEqual(before, after_rejection)
        self.assertEqual("committed", created_content["status"])
        self.assertEqual("PROPOSAL_ALREADY_EXISTS", duplicate_content["code"])
        self.assertEqual("do-not-retry", duplicate_content["retry"])
        self.assertIn("Read item status", duplicate_content["recovery"])
        self.assertFalse(duplicate_content["state_changed"])

    def test_invalid_architecture_impact_selection_returns_actionable_brief_rejection(self) -> None:
        temporary, project, roots = self._project()
        self.addCleanup(temporary.cleanup)
        executor = mcp_execution.BoundedExecutor(worker_count=2, unfinished_limit=4)
        server = mcp_server.create_server(
            executor,
            mcp_execution.Diagnostics(io.StringIO(), event_limit=16, line_limit=256),
        )
        store = SQLiteWorkStore(roots.database_path)
        before = store.validated_snapshot()
        brief = msgspec.to_builtins(work_a_brief(project))
        self.assertIsInstance(brief, dict)
        checkpoint = brief["checkpoint"]
        self.assertIsInstance(checkpoint, dict)
        architecture_impact = checkpoint["architecture_impact"]
        self.assertIsInstance(architecture_impact, dict)
        architecture_impact["kind"] = "unsupported"

        async def scenario() -> tuple[CallToolResult, CallToolResult, CallToolResult]:
            async def publish(selection: str) -> CallToolResult:
                selected_brief = deepcopy(brief)
                selected_brief["checkpoint"]["architecture_impact"]["kind"] = selection
                result = await server.call_tool(
                    mcp_server.BRIEF_PUBLISH_TOOL,
                    {
                        "project_root": str(project),
                        "work_root": str(roots.work_root),
                        "brief": selected_brief,
                    },
                )
                if not isinstance(result, CallToolResult):
                    raise AssertionError("The brief tool returned an unexpected MCP result.")
                return result

            actionable = await publish("unsupported")
            empty = await publish("")
            generic_brief = deepcopy(brief)
            generic_brief["artifact_revision"] = "invalid"
            generic = await server.call_tool(
                mcp_server.BRIEF_PUBLISH_TOOL,
                {
                    "project_root": str(project),
                    "work_root": str(roots.work_root),
                    "brief": generic_brief,
                },
            )
            if not isinstance(generic, CallToolResult):
                raise AssertionError("The brief tool returned an unexpected MCP result.")
            return actionable, empty, generic

        try:
            actionable, empty, generic = _run_async(scenario())
        finally:
            executor.shutdown()

        path = "$.brief.checkpoint.architecture_impact.kind"
        selections = sorted(
            value
            for definition in msgspec.json.schema(work_brief_models.ArchitectureImpact)["$defs"].values()
            for value in definition["properties"]["kind"]["enum"]
        )
        for selection, actionable_result in (("unsupported", actionable), ("", empty)):
            with self.subTest(selection=selection):
                self.assertEqual(
                    {
                        "schema": "pinboard-mcp-brief-publication-result/v1",
                        "status": "rejected",
                        "code": "WORK_BRIEF_INVALID",
                        "message": f"Cannot decode brief publication request: Invalid value {selection!r} - at `{path}`",
                        "state_changed": False,
                        "effect": "unchanged",
                        "retry": "correct-input",
                        "changed_surfaces": [],
                        "observed": [{"field": path, "value": selection}],
                        "mismatches": [
                            {
                                "field": path,
                                "expected": " | ".join(selections),
                                "observed": selection,
                            }
                        ],
                        "allowed_selections": selections,
                        "recovery": {
                            "tool": "pinboard_brief_contract",
                            "arguments": {
                                "request": {
                                    "operation": "starter",
                                    "project_root": str(project),
                                    "work_root": str(roots.work_root),
                                    "boundary": "cross-boundary",
                                }
                            },
                        },
                    },
                    actionable_result.structured_content,
                )
        generic_content = generic.structured_content
        self.assertIsInstance(generic_content, dict)
        self.assertEqual([], generic_content["observed"])
        self.assertEqual([], generic_content["mismatches"])
        self.assertNotIn("recovery", generic_content)
        self.assertEqual(before, SQLiteWorkStore(roots.database_path).validated_snapshot())
        self.assert_starter_recovery_is_cross_boundary(actionable.structured_content)

    def assert_starter_recovery_is_cross_boundary(self, content: dict[str, Any] | None) -> None:
        local_recovery = deepcopy(content)
        assert isinstance(local_recovery, dict)
        local_recovery["recovery"]["arguments"]["request"]["boundary"] = "local"

        async def advertised_recovery() -> None:
            async with Client(native.server) as client:
                await client.session.validate_tool_result(
                    mcp_server.BRIEF_PUBLISH_TOOL,
                    CallToolResult(content=[], structured_content=content),
                )
                with self.assertRaises(RuntimeError):
                    await client.session.validate_tool_result(
                        mcp_server.BRIEF_PUBLISH_TOOL, CallToolResult(content=[], structured_content=local_recovery)
                    )

        with native_tools() as native:
            _run_async(advertised_recovery())

    def test_invalid_roots_are_rejected_before_durable_state_resolution(self) -> None:
        executor = mcp_execution.BoundedExecutor(worker_count=2, unfinished_limit=4)
        server = mcp_server.create_server(
            executor,
            mcp_execution.Diagnostics(io.StringIO(), event_limit=16, line_limit=256),
        )
        requests = (
            (
                mcp_server.ITEM_STATUS_TOOL,
                {"project_root": "/project", "work_root": "/work", "operation": "item", "item_id": "work-a"},
                "ITEM_STATUS_INVALID",
            ),
            (
                mcp_server.PROPOSAL_CREATE_TOOL,
                {
                    "project_root": "/project",
                    "work_root": "/work",
                    "proposal": proposal_input(),
                    "actor_task_id": "mcp-test-task",
                    "actor_host_id": "local",
                },
                "PROPOSAL_INVALID",
            ),
            (
                mcp_server.BRIEF_PUBLISH_TOOL,
                {
                    "project_root": "/project",
                    "work_root": "/work",
                    "brief": msgspec.to_builtins(example_work_brief()),
                },
                "WORK_BRIEF_INVALID",
            ),
        )

        async def scenario() -> None:
            for tool_name, arguments, expected_code in requests:
                for field in ("project_root", "work_root"):
                    for invalid_root in ("", "\x00", "/project/\x00child"):
                        result = await server.call_tool(
                            tool_name, _mcp_arguments(tool_name, {**arguments, field: invalid_root})
                        )
                        if not isinstance(result, CallToolResult):
                            raise AssertionError("The invalid request returned an unexpected MCP result.")
                        content = result.structured_content
                        self.assertIsInstance(content, dict)
                        self.assertEqual("rejected", content["status"])
                        self.assertEqual(expected_code, content["code"])
                        self.assertFalse(content["state_changed"])

        try:
            with patch.object(mcp_common, "_resolve_durable") as resolve_durable:
                _run_async(scenario())
            resolve_durable.assert_not_called()
        finally:
            executor.shutdown()

    def test_post_commit_reply_loss_preserves_proposal_and_brief_for_fresh_store_recovery(self) -> None:
        for operation in (mcp_server.PROPOSAL_CREATE_TOOL, mcp_server.BRIEF_PUBLISH_TOOL):
            with self.subTest(operation=operation):
                temporary, project, roots = self._project()
                self.addCleanup(temporary.cleanup)
                executor = mcp_execution.BoundedExecutor(worker_count=2, unfinished_limit=4)
                server = mcp_server.create_server(
                    executor,
                    mcp_execution.Diagnostics(io.StringIO(), event_limit=16, line_limit=256),
                )
                if operation == mcp_server.PROPOSAL_CREATE_TOOL:
                    arguments = {
                        "project_root": str(project),
                        "work_root": str(roots.work_root),
                        "proposal": proposal_input(),
                        "actor_task_id": "mcp-test-task",
                        "actor_host_id": "local",
                    }
                else:
                    arguments = {
                        "project_root": str(project),
                        "work_root": str(roots.work_root),
                        "brief": msgspec.to_builtins(work_a_brief(project)),
                    }
                with (
                    patch.object(mcp_common, "_refresh_affected_views", side_effect=RuntimeError("reply lost")),
                    self.assertRaises(UnexpectedToolError),
                ):
                    _run_async(server.call_tool(operation, _mcp_arguments(operation, arguments)))
                executor.shutdown()

                reopened = SQLiteWorkStore(roots.database_path)
                if operation == mcp_server.PROPOSAL_CREATE_TOOL:
                    self.assertIsNotNone(reopened.read_item_status(WorkItemId("proposal-1")))
                else:
                    reference = reopened.read_artifact_reference(
                        kind=work_models.ArtifactKind.BRIEF,
                        key="work-a-1",
                        revision=1,
                    )
                    self.assertIsNotNone(reference)

    def test_brief_acceptance_failure_reports_discoverable_published_artifact(self) -> None:
        temporary, project, roots = self._project()
        self.addCleanup(temporary.cleanup)
        executor = mcp_execution.BoundedExecutor(worker_count=2, unfinished_limit=4)
        diagnostics_stream = io.StringIO()
        server = mcp_server.create_server(
            executor,
            mcp_execution.Diagnostics(diagnostics_stream, event_limit=16, line_limit=256),
        )
        brief = work_a_brief(project)
        references_before = SQLiteWorkStore(roots.database_path).validated_snapshot().artifact_references

        with patch.object(
            SQLiteWorkStore,
            "accept_artifact_reference",
            side_effect=WorkStoreError("database unavailable"),
        ):
            result = _run_async(
                server.call_tool(
                    mcp_server.BRIEF_PUBLISH_TOOL,
                    {
                        "project_root": str(project),
                        "work_root": str(roots.work_root),
                        "brief": msgspec.to_builtins(brief),
                    },
                )
            )
        executor.shutdown()

        if not isinstance(result, CallToolResult):
            raise AssertionError("The mutation tool returned an unexpected MCP result.")
        content = result.structured_content
        self.assertIsInstance(content, dict)
        self.assertEqual("failed-after-publication", content["status"])
        self.assertEqual("ARTIFACT_ACCEPTANCE_FAILED", content["code"])
        self.assertIn("database unavailable", content["message"])
        self.assertTrue(content["state_changed"])
        self.assertEqual("committed", content["effect"])
        self.assertEqual("do-not-retry", content["retry"])
        self.assertEqual(["immutable-artifact"], content["changed_surfaces"])
        selector = content["published_selector"]
        self.assertIsInstance(selector, str)
        self.assertEqual(canonical_work_brief_bytes(brief), (roots.work_root / selector).read_bytes())
        self.assertEqual(
            references_before,
            SQLiteWorkStore(roots.database_path).validated_snapshot().artifact_references,
        )
        diagnostics = diagnostics_stream.getvalue()
        self.assertIn("classification=infrastructure-failure", diagnostics)
        self.assertIn(f"commit={selector}", diagnostics)

    def test_view_refresh_failure_reports_committed_warning_and_rebuild_recovery(self) -> None:
        temporary, project, roots = self._project()
        self.addCleanup(temporary.cleanup)
        executor = mcp_execution.BoundedExecutor(worker_count=2, unfinished_limit=4)
        server = mcp_server.create_server(
            executor,
            mcp_execution.Diagnostics(io.StringIO(), event_limit=16, line_limit=256),
        )
        warning = ViewRefreshResult(
            12,
            ViewWarning("Generated views need repair.", "Run 'pinboard views rebuild'."),
        )
        with patch.object(mcp_common, "_refresh_affected_views", return_value=warning):
            result = _run_async(
                server.call_tool(
                    mcp_server.PROPOSAL_CREATE_TOOL,
                    {
                        "project_root": str(project),
                        "work_root": str(roots.work_root),
                        "proposal": proposal_input(),
                        "actor_task_id": "mcp-test-task",
                        "actor_host_id": "local",
                    },
                )
            )
        executor.shutdown()
        if not isinstance(result, CallToolResult):
            raise AssertionError("The mutation tool returned an unexpected MCP result.")
        content = result.structured_content
        self.assertIsInstance(content, dict)
        self.assertEqual("committed-with-warning", content["status"])
        self.assertEqual("do-not-retry", content["retry"])
        warning_content = content["warning"]
        self.assertIsInstance(warning_content, dict)
        self.assertEqual("Run 'pinboard views rebuild'.", warning_content["recovery"])
        self.assertIsNotNone(SQLiteWorkStore(roots.database_path).read_item_status(WorkItemId("proposal-1")))

    def test_server_rejects_an_internal_result_that_violates_its_advertised_contract(self) -> None:
        executor = mcp_execution.BoundedExecutor(worker_count=1, unfinished_limit=1)

        def candidate_result() -> mcp_execution.TypedOperationResult[contracts.CandidateObservationResult]:
            return mcp_execution.TypedOperationResult(
                contracts.CandidateObserved(
                    "pinboard-mcp-candidate-observation-result/v2",
                    "observed",
                    "attempt-1",
                    f"working-tree-state-sha256:{'0' * 64}",
                    "/project",
                    "codex/attempt-1",
                    "base",
                    "base",
                    "0" * 64,
                    0,
                    (),
                    contracts.CandidateSubmittable(),
                    False,
                    "unchanged",
                    "safe-to-repeat",
                    (),
                ),
                "read",
                None,
            )

        observe_candidate = mcp_server.CANDIDATE_OBSERVE.operate

        def unadvertised_observed(
            arguments: Mapping[str, contracts.JsonValue],
            token: mcp_execution.CancellationToken,
        ) -> (
            mcp_execution.TypedOperationResult[contracts.CandidateObservationResult]
            | mcp_execution.ResultProjectionFailure
        ):
            if arguments["attempt_id"] == "missing":
                return observe_candidate(arguments, token)
            return candidate_result()

        temporary = Path(self.enterContext(tempfile.TemporaryDirectory()))
        arguments: dict[str, contracts.JsonValue] = {
            "project_root": str(temporary),
            "work_root": str(temporary / ".pinboard"),
            "attempt_id": "attempt-1",
        }
        try:
            with patch.object(
                mcp_server,
                "CANDIDATE_OBSERVE",
                replace(
                    mcp_server.CANDIDATE_OBSERVE,
                    results=_NarrowCandidateObservationResult,
                    operate=unadvertised_observed,
                ),
            ):
                narrow_server = mcp_server.create_server(
                    executor,
                    mcp_execution.Diagnostics(io.StringIO(), event_limit=8, line_limit=256),
                )
                native = NativeTools(narrow_server)
                try:
                    valid_request = arguments | {"attempt_id": "missing"}
                    rejected = native.call_advertised_tool(mcp_server.CANDIDATE_OBSERVE_TOOL, valid_request)
                    self.assertEqual("CANDIDATE_GIT_UNAVAILABLE", rejected["code"])
                    with self.assertRaisesRegex(RuntimeError, "Invalid structured content returned by tool"):
                        native.call_advertised_tool(mcp_server.CANDIDATE_OBSERVE_TOOL, arguments)
                finally:
                    native.close()
        finally:
            executor.shutdown()

    def test_a_result_projection_failure_reports_its_classified_effect_and_raises(self) -> None:
        executor = mcp_execution.BoundedExecutor(worker_count=1, unfinished_limit=1)
        self.addCleanup(executor.shutdown)
        events = io.StringIO()
        error = msgspec.ValidationError("Expected `str` matching regex - at `$.owner_task_id`")

        def project(
            _token: mcp_execution.CancellationToken,
        ) -> mcp_execution.TypedOperationResult[contracts.ReviewJobResult] | mcp_execution.ResultProjectionFailure:
            return mcp_execution.ResultProjectionFailure(error, "committed", "7")

        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(msgspec.ValidationError) as raised:
                _run_async(
                    mcp_execution._run_request(
                        executor,
                        mcp_execution.Diagnostics(events, event_limit=8, line_limit=256),
                        1,
                        mcp_server.REVIEW_JOB.name,
                        "/project",
                        project,
                        arguments={"project_root": "/project"},
                        capture=mcp_execution.SemanticCapture(Path(directory)),
                        target_read_only=False,
                    )
                )
            self.assertIs(error, raised.exception)
            [published] = Path(directory).glob("pinboard-mcp-*.json")
            self.assertEqual(
                {
                    "availability": "unavailable",
                    "reason": "callback-error",
                    "classification": "committed",
                    "commit_reference": "7",
                },
                json.loads(published.read_bytes())["result"],
            )
        self.assertIn("classification=committed commit=7", events.getvalue())

    def test_typed_results_reject_contradictions_when_decoded_and_classify_encoding_defects(self) -> None:
        recovery = contracts.OrderRecovery(
            "pinboard_overview",
            contracts.OverviewRequest("/project", "/work", 25, None),
            "current-state-only-not-caller-commit-proof",
        )
        committed = contracts.OrderCommitted(
            "pinboard-mcp-order-result/v1",
            (WorkItemId("work-a"),),
            "committed",
            3,
            2,
            True,
            "committed",
            "do-not-retry",
            ("ledger",),
            None,
            recovery,
        )
        committed_content = msgspec.to_builtins(committed)
        with self.assertRaisesRegex(msgspec.ValidationError, "Invalid enum value 'committed-with-warning'"):
            msgspec.convert(
                committed_content | {"status": "committed-with-warning"}, type=contracts.OrderCommitted, strict=True
            )
        with self.assertRaisesRegex(msgspec.ValidationError, r"Expected `null`, got `object` - at `\$.warning`"):
            msgspec.convert(
                committed_content | {"warning": {"message": "Views are stale.", "recovery": "pinboard views"}},
                type=contracts.OrderCommitted,
                strict=True,
            )
        busy = contracts.ExecutorBusyResult(
            "pinboard-mcp-execution-result/v1",
            "busy",
            "EXECUTOR_BUSY",
            "Busy.",
            False,
            "unchanged",
            "retry-same-input",
            (),
            (),
            (),
        )
        with self.assertRaisesRegex(msgspec.ValidationError, r"Invalid enum value True - at `\$.state_changed`"):
            msgspec.convert(
                msgspec.to_builtins(busy) | {"state_changed": True}, type=contracts.ExecutorBusyResult, strict=True
            )
        with self.assertRaisesRegex(msgspec.ValidationError, r"Invalid enum value False - at `\$.state_changed`"):
            msgspec.convert(
                {
                    "schema": "pinboard-mcp-brief-sources-result/v1",
                    "status": "committed-effect",
                    "code": "DIRECTORY_SYNC_FAILED",
                    "message": "Published before sync failed.",
                    "destination": "/tmp/plan.json",
                    "state_changed": False,
                    "effect": "committed",
                    "retry": "do-not-retry",
                    "changed_surfaces": ["selected-output"],
                },
                type=contracts.BriefSourcesPublishedFailure,
                strict=True,
            )
        executor = mcp_execution.BoundedExecutor(worker_count=1, unfinished_limit=1)
        self.addCleanup(executor.shutdown)
        diagnostics = mcp_execution.Diagnostics(io.StringIO(), event_limit=8, line_limit=256)
        arguments: dict[str, contracts.JsonValue] = {"request": {"project_root": "/project"}}

        def run(record: contracts.OrderResult, directory: str) -> dict[str, contracts.JsonValue]:
            return _run_async(
                mcp_execution._run_request(
                    executor,
                    diagnostics,
                    1,
                    mcp_server.ORDER.name,
                    "/project",
                    lambda _token: mcp_execution.TypedOperationResult(record, "committed", "3"),
                    arguments=arguments,
                    capture=mcp_execution.SemanticCapture(Path(directory)),
                    target_read_only=False,
                )
            )

        with tempfile.TemporaryDirectory() as directory:
            content = run(committed, directory)
            self.assertEqual(["work-a"], content["order"])
            self.assertEqual(committed, msgspec.convert(content, type=contracts.OrderCommitted, strict=True))
            [published] = Path(directory).glob("pinboard-mcp-*.json")
            self.assertEqual(content, json.loads(published.read_bytes())["result"]["value"])
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(TypeError):
                run(msgspec.structs.replace(committed, order=(object(),)), directory)
            [published] = Path(directory).glob("pinboard-mcp-*.json")
            self.assertEqual(
                {
                    "availability": "unavailable",
                    "reason": "callback-error",
                    "classification": "error",
                    "commit_reference": None,
                },
                json.loads(published.read_bytes())["result"],
            )

    def test_sdk_stdio_negotiates_discovers_reads_and_rejects_unknown_tool(self) -> None:  # noqa: PLR0915
        temporary, project, roots = self._project()
        self.addCleanup(temporary.cleanup)
        transport_errors: list[Exception] = []

        async def record_transport_error(message: IncomingMessage) -> None:
            if isinstance(message, Exception):
                transport_errors.append(message)

        async def scenario(
            diagnostics: io.TextIOWrapper,
        ) -> tuple[
            CallToolResult,
            tuple[Tool, ...],
            CallToolResult,
            CallToolResult,
            CallToolResult,
            CallToolResult,
        ]:
            parameters = StdioServerParameters(
                command=sys.executable,
                args=["-m", "pinboard.mcp"],
                cwd=Path.cwd(),
            )
            async with (
                stdio_client(parameters, errlog=diagnostics) as streams,
                ClientSession(*streams, message_handler=record_transport_error) as session,
            ):
                initialized = await session.initialize()
                self.assertTrue(initialized.instructions and initialized.instructions.strip())
                tools = await session.list_tools()
                roots_request = {"project_root": str(project), "work_root": str(roots.work_root)}
                result = await session.call_tool(
                    mcp_server.ITEM_STATUS_TOOL,
                    {"request": {**roots_request, "operation": "item", "item_id": "work-a"}},
                )
                rejected = await session.call_tool("unsupported_tool", {})
                invalid = await session.call_tool(
                    mcp_server.ITEM_STATUS_TOOL,
                    {"request": {**roots_request, "operation": "item", "item_id": ""}},
                )
                missing = await session.call_tool(
                    mcp_server.ITEM_STATUS_TOOL,
                    {"request": {**roots_request, "operation": "item", "item_id": "missing-item"}},
                )
                unknown_field = await session.call_tool(
                    mcp_server.ITEM_STATUS_TOOL, {**roots_request, "item_id": "work-a"}
                )
                return result, tuple(tools.tools), rejected, invalid, missing, unknown_field

        with tempfile.TemporaryFile(mode="w+") as diagnostics:
            result, tools, rejected, invalid, missing, unknown_field = _run_async(scenario(diagnostics))
            diagnostics.seek(0)
            stderr = diagnostics.read()
        self.assertEqual(
            {
                mcp_server.ITEM_STATUS_TOOL,
                mcp_server.DESIGN_NOTE_TOOL,
                mcp_server.PROPOSAL_CREATE_TOOL,
                mcp_server.BRIEF_PUBLISH_TOOL,
                mcp_server.BRIEF_PUBLISH_FILE_TOOL,
                mcp_server.BRIEF_DRAFT_EXPORT_TOOL,
                mcp_server.BRIEF_LOOKUP_TOOL,
                mcp_server.OVERVIEW_TOOL,
                mcp_server.QUERY_TOOL,
                mcp_server.ROOT_DISCOVERY_TOOL,
                mcp_server.ACTIONS_TOOL,
                mcp_server.ATTEMPT_INSPECT_TOOL,
                mcp_server.ARTIFACT_VERIFY_TOOL,
                mcp_server.PREPARATION_AUTHORITY_TOOL,
                mcp_server.ATTEMPT_AUTHORITY_TOOL,
                mcp_server.TRANSITION_TOOL,
                mcp_server.CLOSE_TOOL,
                mcp_server.CANCEL_TOOL,
                mcp_server.CONSOLIDATE_TOOL,
                mcp_server.INITIATIVE_TOOL,
                mcp_server.DISPATCH_TOOL,
                mcp_server.REVIEW_JOB_TOOL,
                mcp_server.CANDIDATE_RESTORE_TOOL,
                mcp_server.CANDIDATE_OBSERVE_TOOL,
                mcp_server.CORRECTION_CONTEXT_TOOL,
                mcp_server.RETURN_CONTEXT_TOOL,
                mcp_server.ITEM_DEFINITION_TOOL,
                mcp_server.OBLIGATION_COVERAGE_TOOL,
                mcp_server.BRIEF_REVIEW_TOOL,
                mcp_server.BRIEF_CONTRACT_TOOL,
                mcp_server.BRIEF_SOURCES_TOOL,
                mcp_server.FIXTURE_REVIEW_TOOL,
                mcp_server.EVIDENCE_READ_TOOL,
                mcp_server.BRIEF_SOURCE_PLAN_OUTPUT_TOOL,
                mcp_server.ORDER_TOOL,
                mcp_server.PARALLEL_PREVIEW_TOOL,
                mcp_server.PR_REVIEW_TOOL,
            },
            {tool.name for tool in tools},
        )
        tools_by_name = {tool.name: tool for tool in tools}
        for name in (
            mcp_server.BRIEF_CONTRACT_TOOL,
            mcp_server.BRIEF_PUBLISH_FILE_TOOL,
            mcp_server.BRIEF_DRAFT_EXPORT_TOOL,
            mcp_server.BRIEF_REVIEW_TOOL,
            mcp_server.BRIEF_SOURCES_TOOL,
            mcp_server.BRIEF_SOURCE_PLAN_OUTPUT_TOOL,
        ):
            self.assertLessEqual(
                len(msgspec.json.encode(tools_by_name[name].input_schema)),
                65536,
                f"MCP tool '{name}' input schema exceeds Codex's 65536-byte limit.",
            )
        read_annotations = tools_by_name[mcp_server.BRIEF_SOURCES_TOOL].annotations
        write_annotations = tools_by_name[mcp_server.BRIEF_SOURCE_PLAN_OUTPUT_TOOL].annotations
        assert read_annotations is not None and write_annotations is not None
        self.assertTrue(read_annotations.read_only_hint)
        self.assertFalse(write_annotations.read_only_hint)
        self.assertNotIn(
            b'"plan-to-file"', msgspec.json.encode(tools_by_name[mcp_server.BRIEF_SOURCES_TOOL].input_schema)
        )
        self.assertIn(
            b'"plan-to-file"', msgspec.json.encode(tools_by_name[mcp_server.BRIEF_SOURCE_PLAN_OUTPUT_TOOL].input_schema)
        )
        self.assertEqual(
            {
                mcp_server.OVERVIEW_TOOL: {"anthropic/alwaysLoad": True},
                mcp_server.CLOSE_TOOL: {"anthropic/requiresUserInteraction": True},
            },
            {tool.name: tool.meta for tool in tools if tool.meta is not None},
        )
        expected_required = {
            mcp_server.CLOSE_TOOL: {
                "project_root",
                "work_root",
                "receipt",
                "payload",
                "actor_task_id",
                "actor_host_id",
            },
            mcp_server.DISPATCH_TOOL: {"project_root", "work_root", "dispatch"},
            mcp_server.REVIEW_JOB_TOOL: {"project_root", "work_root", "review"},
            mcp_server.PROPOSAL_CREATE_TOOL: {
                "project_root",
                "work_root",
                "proposal",
                "actor_task_id",
                "actor_host_id",
            },
            mcp_server.BRIEF_PUBLISH_TOOL: {"project_root", "work_root", "brief"},
            mcp_server.BRIEF_PUBLISH_FILE_TOOL: {"project_root", "work_root", "brief_path", "brief_sha256"},
        }
        for tool_name, required in expected_required.items():
            tool = tools_by_name[tool_name]
            self.assertFalse(tool.input_schema["additionalProperties"])
            self.assertEqual(required, set(tool.input_schema["required"]))
            self.assertEqual(1, tool.input_schema["properties"]["project_root"]["minLength"])
            self.assertEqual(1, tool.input_schema["properties"]["work_root"]["minLength"])
            self.assertIn("pattern", tool.input_schema["properties"]["project_root"])
            self.assertIn("pattern", tool.input_schema["properties"]["work_root"])
            if tool_name == mcp_server.DISPATCH_TOOL:
                self.assertNotIn("$defs", tool.input_schema)
                self.assertIn("anyOf", tool.input_schema["properties"]["dispatch"])
            else:
                self.assertIn("$defs", tool.input_schema)
            self.assertIsNotNone(tool.output_schema)
            assert tool.output_schema is not None
            self.assertIn("anyOf", tool.output_schema)
            self.assertIn("$defs", tool.output_schema)
        item_schema = tools_by_name[mcp_server.ITEM_STATUS_TOOL].input_schema
        self.assertEqual(["request"], item_schema["required"])
        self.assertIn("pattern", item_schema["$defs"]["ItemStatusItemRequest"]["properties"]["item_id"])
        self.assertIn("pattern", item_schema["$defs"]["ItemStatusBranchRequest"]["properties"]["branch"])
        proposal_schema = tools_by_name[mcp_server.PROPOSAL_CREATE_TOOL].input_schema
        self.assertIn("anyOf", proposal_schema["properties"]["proposal"])
        self.assertFalse(proposal_schema["$defs"]["Proposal"]["additionalProperties"])
        self.assertFalse(proposal_schema["$defs"]["OriginProposal"]["additionalProperties"])
        brief_schema = tools_by_name[mcp_server.BRIEF_PUBLISH_TOOL].input_schema
        self.assertEqual(
            [{"$ref": "#/$defs/WorkBrief"}, {"$ref": "#/$defs/SmallWorkBrief"}],
            brief_schema["properties"]["brief"]["oneOf"],
        )
        self.assertFalse(brief_schema["$defs"]["WorkBrief"]["additionalProperties"])
        self.assertFalse(brief_schema["$defs"]["SmallWorkBrief"]["additionalProperties"])
        brief_output_schema = tools_by_name[mcp_server.BRIEF_PUBLISH_TOOL].output_schema
        assert brief_output_schema is not None
        reference_schema = brief_output_schema["$defs"]["ArtifactReferenceResult"]
        self.assertEqual(1, reference_schema["properties"]["artifact_ref_id"]["minimum"])
        self.assertEqual(1, reference_schema["properties"]["revision"]["minimum"])
        self.assertEqual(1, reference_schema["properties"]["size_bytes"]["minimum"])
        self.assertIn("pattern", reference_schema["properties"]["sha256"])
        unchanged_schema = brief_output_schema["$defs"]["BriefUnchanged"]
        self.assertEqual([False], unchanged_schema["properties"]["state_changed"]["enum"])
        self.assertEqual(["unchanged"], unchanged_schema["properties"]["effect"]["enum"])
        self.assertEqual(0, unchanged_schema["properties"]["changed_surfaces"]["maxItems"])
        committed_schema = brief_output_schema["$defs"]["BriefCommitted"]
        self.assertEqual([True], committed_schema["properties"]["state_changed"]["enum"])
        self.assertEqual(3, committed_schema["properties"]["changed_surfaces"]["minItems"])
        self.assertEqual({"type": "null"}, committed_schema["properties"]["warning"])
        observation_schema = tools_by_name[mcp_server.CANDIDATE_OBSERVE_TOOL].output_schema
        assert observation_schema is not None
        for name in ("CandidateObserved", "CandidateObservationRejected"):
            with self.subTest(observation_result=name):
                self.assertEqual(
                    {"enum": [False]},
                    observation_schema["$defs"][name]["properties"]["state_changed"],
                )
        self.assertEqual(self._expected_bytes(roots, "work-a"), msgspec.json.encode(result.structured_content))
        self.assertTrue(rejected.is_error)
        self.assertEqual(1, len(rejected.content))
        assert isinstance(rejected.content[0], TextContent)
        self.assertIn("Unknown tool", rejected.content[0].text)
        for failure, code in ((invalid, "ITEM_STATUS_INVALID"), (missing, "ITEM_NOT_FOUND")):
            self.assertFalse(failure.is_error)
            content = failure.structured_content
            self.assertIsInstance(content, dict)
            self.assertEqual("rejected", content["status"])
            self.assertEqual(code, content["code"])
            self.assertFalse(content["state_changed"])
            self.assertEqual([], content["changed_surfaces"])
        self.assertTrue(unknown_field.is_error)
        self.assertLessEqual(len(stderr.encode()), 2_048)
        self.assertNotIn(str(project), stderr)
        self.assertNotIn("work-a", stderr)
        self.assertIn("classification=ok", stderr)
        self.assertEqual([], transport_errors)

    def test_brief_lookup_recovers_unbound_correction_and_preserves_all_work_bytes(self) -> None:  # noqa: PLR0915 - one receipt recovery journey and fault matrix
        temporary, project, roots = self._project()
        self.addCleanup(temporary.cleanup)
        corrected = replace_struct(work_a_brief(project), artifact_revision=2)
        published = work_briefs.publish_work_brief(
            SQLiteWorkStore(roots.database_path), ArtifactRepository(roots), corrected, SQLITE_NOW
        )
        self.assertNotIsInstance(published, (DecisionFailure, ArtifactAcceptanceFailure, ArtifactWriteFailure))
        reopened = SQLiteWorkStore(roots.database_path)
        reference = reopened.read_artifact_reference(work_models.ArtifactKind.BRIEF, corrected.attempt_id, 2)
        assert reference is not None
        state = reopened.validated_snapshot()
        self.assertNotEqual(reference.artifact_ref_id, state.lifecycle.attempts[0].brief_artifact_ref_id)
        executor = mcp_execution.BoundedExecutor(worker_count=1, unfinished_limit=1)
        self.addCleanup(executor.shutdown)
        server = mcp_server.create_server(
            executor,
            mcp_execution.Diagnostics(io.StringIO(), event_limit=4, line_limit=256),
            mcp_execution.AutomaticCapture(mcp_common.select_capture_item),
        )
        request: dict[str, contracts.JsonValue] = {
            "project_root": str(project),
            "work_root": str(roots.work_root),
            "attempt_id": corrected.attempt_id,
            "artifact_revision": 2,
        }

        def work_bytes() -> dict[str, bytes]:
            return {
                str(path.relative_to(roots.work_root)): path.read_bytes()
                for path in roots.work_root.rglob("*")
                if path.is_file()
            }

        async def call(arguments: dict[str, contracts.JsonValue]) -> dict[str, contracts.JsonValue]:
            response = await server.call_tool(mcp_server.BRIEF_LOOKUP_TOOL, arguments)
            assert isinstance(response, CallToolResult)
            self.assertFalse(response.is_error)
            content = response.structured_content
            assert isinstance(content, dict)
            self.assertEqual("unchanged", content["effect"])
            self.assertFalse(content["state_changed"])
            self.assertEqual([], content["changed_surfaces"])
            return content

        async def scenario() -> None:
            tools = await server.list_tools()
            lookup = next(tool for tool in tools if tool.name == mcp_server.BRIEF_LOOKUP_TOOL)
            assert lookup.annotations is not None
            self.assertTrue(lookup.annotations.read_only_hint)
            for tracing in ("unset", "on"):
                if tracing == "on":
                    (roots.work_root / "contributor-traces.config").write_text(
                        '[pinboard "unsafe_persist_exact_pinboard_traces"]\nmode = on\n'
                    )
                before = work_bytes()
                with (
                    patch.object(
                        SQLiteWorkStore, "read_project_export_batches", side_effect=AssertionError("full export")
                    ),
                    patch.object(SQLiteWorkStore, "validated_snapshot", side_effect=AssertionError("full state")),
                    patch.object(
                        SQLiteWorkStore, "_read_current_project_snapshot", side_effect=AssertionError("full snapshot")
                    ),
                    patch.object(mcp_execution.AutomaticCapture, "resolve", side_effect=AssertionError("capture")),
                ):
                    first = await call(request)
                    self.assertEqual(first, await call(request))
                    self.assertEqual("pinboard-verified-artifact-reference/v1", first["schema"])
                    self.assertEqual(int(reference.artifact_ref_id), first["artifact_ref_id"])
                    self.assertEqual(reference.selector, first["selector"])
                    self.assertEqual(sha256(canonical_work_brief_bytes(corrected)).hexdigest(), first["sha256"])
                    self.assertEqual(len(canonical_work_brief_bytes(corrected)), first["size_bytes"])
                    self.assertEqual("safe-to-repeat", first["retry"])
                    missing = await call(request | {"artifact_revision": 3})
                    self.assertEqual("BRIEF_NOT_FOUND", missing["code"])
                    self.assertEqual("correct-input", missing["retry"])
                    for field, value in (
                        ("attempt_id", ""),
                        ("attempt_id", "../other"),
                        ("artifact_revision", 0),
                        ("artifact_revision", True),
                        ("project_root", str(project / "unavailable-checkout")),
                        ("work_root", str(project / "uninitialized-board")),
                    ):
                        invalid = await call(request | {field: value})
                        self.assertEqual("BRIEF_LOOKUP_INVALID", invalid["code"])
                    other = await call(request | {"attempt_id": "missing-attempt"})
                    self.assertEqual("BRIEF_NOT_FOUND", other["code"])
                    path = roots.work_root / reference.selector
                    accepted = path.read_bytes()
                    for damaged in (b"corrupt", None):
                        if damaged is None:
                            path.unlink()
                        else:
                            path.write_bytes(damaged)
                        damaged_before = work_bytes()
                        rejected = await call(request)
                        self.assertEqual("ARTIFACT_BYTES_INVALID", rejected["code"])
                        self.assertEqual("do-not-retry", rejected["retry"])
                        self.assertIn(str(path), str(rejected["message"]))
                        self.assertEqual(damaged_before, work_bytes())
                        path.write_bytes(accepted)
                self.assertEqual(before, work_bytes())
                self.assertEqual(state, SQLiteWorkStore(roots.database_path).validated_snapshot())

        _run_async(scenario())

    def test_sdk_stdio_large_brief_corrections_and_stale_scope_preserve_publication_contract(self) -> None:  # noqa: PLR0915 - one installed publication journey
        temporary, project, roots = self._project()
        self.addCleanup(temporary.cleanup)
        explicit_roots = {"project_root": str(project), "work_root": str(roots.work_root)}
        brief = work_a_brief(project)

        async def scenario(diagnostics: io.TextIOWrapper) -> None:  # noqa: PLR0915 - one installed publication journey
            parameters = StdioServerParameters(command=sys.executable, args=["-m", "pinboard.mcp"], cwd=Path.cwd())
            async with (
                stdio_client(parameters, errlog=diagnostics) as streams,
                ClientSession(*streams) as session,
            ):
                await session.initialize()

                async def call(tool: str, arguments: dict[str, contracts.JsonValue]) -> dict[str, contracts.JsonValue]:
                    result = await session.call_tool(tool, arguments)
                    self.assertFalse(result.is_error)
                    content = result.structured_content
                    assert isinstance(content, dict)
                    self.assertEqual(1, len(result.content))
                    text = result.content[0]
                    assert isinstance(text, TextContent)
                    self.assertEqual(content, msgspec.json.decode(text.text))
                    return content

                reviewed = await call(
                    mcp_server.BRIEF_REVIEW_TOOL,
                    {
                        "request": {
                            **explicit_roots,
                            "operation": "publish",
                            "brief_artifact_ref_id": 1,
                            "review": msgspec.json.decode(needs_correction_review(brief)),
                        }
                    },
                )
                self.assertEqual("committed", reviewed["status"])
                context = await call(
                    mcp_server.BRIEF_REVIEW_TOOL,
                    {"request": {**explicit_roots, "operation": "status", "brief_artifact_ref_id": 1}},
                )
                self.assertEqual("needs-correction", context["status"])
                for revision, size in ((2, 70_000), (3, 61_000)):
                    with self.subTest(size=size):
                        corrected = replace_struct(brief, artifact_revision=revision)
                        padding = size - len(canonical_work_brief_bytes(corrected))
                        corrected = replace_struct(
                            corrected,
                            product_decision_and_provenance=corrected.product_decision_and_provenance + "x" * padding,
                        )
                        expected_bytes = canonical_work_brief_bytes(corrected)
                        self.assertEqual(size, len(expected_bytes))
                        before = SQLiteWorkStore(roots.database_path).validated_snapshot()
                        published = await call(
                            mcp_server.BRIEF_PUBLISH_TOOL,
                            {**explicit_roots, "brief": msgspec.to_builtins(corrected)},
                        )
                        self.assertEqual("committed", published["status"])
                        self.assertTrue(published["state_changed"])
                        self.assertEqual("committed", published["effect"])
                        self.assertEqual("do-not-retry", published["retry"])
                        self.assertEqual(
                            ["immutable-artifact", "accepted-artifact-reference", "ledger"],
                            published["changed_surfaces"],
                        )
                        reference_value = published["reference"]
                        assert isinstance(reference_value, dict) and isinstance(reference_value["artifact_ref_id"], int)
                        reopened = SQLiteWorkStore(roots.database_path)
                        reference = reopened.read_artifact_reference_by_id(
                            ArtifactRefId(reference_value["artifact_ref_id"])
                        )
                        assert reference is not None
                        self.assertEqual(expected_bytes, ArtifactRepository(roots).read(reference))
                        self.assertEqual(
                            before.artifact_references, reopened.validated_snapshot().artifact_references[:-1]
                        )

                current = await call(
                    mcp_server.ITEM_DEFINITION_TOOL,
                    {"request": {**explicit_roots, "operation": "current", "item_id": "work-a"}},
                )
                definition = current["definition"]
                assert isinstance(definition, dict)
                revised = await call(
                    mcp_server.TRANSITION_TOOL,
                    {
                        "request": {
                            **explicit_roots,
                            "role": "project",
                            "actor_task_id": "revision-owner",
                            "actor_host_id": "local",
                            "receipt": {
                                "action_id": {"kind": "revise-item", "subject": "work-a"},
                                "subject_revision": str(current["item_subject_revision"]),
                            },
                            "payload": {
                                "schema": "pinboard-item-revision/v1",
                                "expected_revision": current["definition_revision"],
                                "expected_digest": current["definition_digest"],
                                "source_task": "revision-owner",
                                "reason": "Clarify the accepted outcome.",
                                "definition": {**definition, "objective": "Revised observable outcome."},
                            },
                        }
                    },
                )
                self.assertEqual("committed", revised["status"])
                before = SQLiteWorkStore(roots.database_path).validated_snapshot()
                stale = replace_struct(brief, artifact_revision=4)
                rejected = await call(
                    mcp_server.BRIEF_PUBLISH_TOOL, {**explicit_roots, "brief": msgspec.to_builtins(stale)}
                )
                self.assertEqual("rejected", rejected["status"])
                self.assertEqual("WORK_BRIEF_INVALID", rejected["code"])
                self.assertFalse(rejected["state_changed"])
                self.assertEqual("unchanged", rejected["effect"])
                self.assertEqual("correct-input", rejected["retry"])
                self.assertEqual([], rejected["changed_surfaces"])
                self.assertEqual(before, SQLiteWorkStore(roots.database_path).validated_snapshot())
                self.assertFalse((roots.artifacts_root / "briefs" / brief.attempt_id / "4.json").exists())

        with tempfile.TemporaryFile(mode="w+") as diagnostics:
            _run_async(scenario(diagnostics))

    def test_sdk_stdio_creates_proposal_and_publishes_idempotent_brief(self) -> None:  # noqa: PLR0915 - one installed transport journey
        temporary, project, roots = self._project()
        self.addCleanup(temporary.cleanup)
        proposal = proposal_input()
        brief_value = work_a_brief(project)
        brief = msgspec.to_builtins(brief_value)
        self.assertIsInstance(brief, dict)

        async def scenario(diagnostics: io.TextIOWrapper) -> tuple[CallToolResult, CallToolResult, CallToolResult]:
            parameters = StdioServerParameters(
                command=sys.executable,
                args=["-m", "pinboard.mcp"],
                cwd=Path.cwd(),
            )
            async with (
                stdio_client(parameters, errlog=diagnostics) as streams,
                ClientSession(*streams) as session,
            ):
                await session.initialize()
                created = await session.call_tool(
                    mcp_server.PROPOSAL_CREATE_TOOL,
                    {
                        "project_root": str(project),
                        "work_root": str(roots.work_root),
                        "proposal": proposal,
                        "actor_task_id": "mcp-test-task",
                        "actor_host_id": "local",
                    },
                )
                published = await session.call_tool(
                    mcp_server.BRIEF_PUBLISH_TOOL,
                    {
                        "project_root": str(project),
                        "work_root": str(roots.work_root),
                        "brief": brief,
                    },
                )
                repeated = await session.call_tool(
                    mcp_server.BRIEF_PUBLISH_TOOL,
                    {
                        "project_root": str(project),
                        "work_root": str(roots.work_root),
                        "brief": brief,
                    },
                )
                repeated_content = repeated.structured_content
                if not isinstance(repeated_content, dict):
                    raise AssertionError("The repeated publication did not return structured content.")
                contradictory = CallToolResult(
                    content=[],
                    structured_content={**repeated_content, "effect": "committed"},
                )
                with self.assertRaisesRegex(RuntimeError, "Invalid structured content"):
                    await session.validate_tool_result(mcp_server.BRIEF_PUBLISH_TOOL, contradictory)
                return created, published, repeated

        with tempfile.TemporaryFile(mode="w+") as diagnostics:
            created, published, repeated = _run_async(scenario(diagnostics))
            diagnostics.seek(0)
            stderr = diagnostics.read()

        created_content = created.structured_content
        published_content = published.structured_content
        repeated_content = repeated.structured_content
        self.assertIsInstance(created_content, dict)
        self.assertIsInstance(published_content, dict)
        self.assertIsInstance(repeated_content, dict)
        self.assertEqual("committed", created_content["status"])
        self.assertEqual("proposal-1", created_content["proposal_id"])
        self.assertEqual("committed", published_content["status"])
        self.assertTrue(published_content["state_changed"])
        self.assertEqual("committed", published_content["effect"])
        self.assertNotEqual([], published_content["changed_surfaces"])
        self.assertEqual("do-not-retry", published_content["retry"])
        self.assertEqual("unchanged", repeated_content["status"])
        self.assertFalse(repeated_content["state_changed"])
        self.assertEqual("unchanged", repeated_content["effect"])
        self.assertEqual([], repeated_content["changed_surfaces"])
        self.assertEqual("retry-same-input", repeated_content["retry"])
        self.assertEqual(published_content["reference"], repeated_content["reference"])

        reopened = SQLiteWorkStore(roots.database_path)
        status = reopened.read_item_status(WorkItemId("proposal-1"))
        self.assertIsNotNone(status)
        reference_content = published_content["reference"]
        self.assertIsInstance(reference_content, dict)
        reference = reopened.read_artifact_reference_by_id(ArtifactRefId(reference_content["artifact_ref_id"]))
        self.assertIsNotNone(reference)
        assert reference is not None
        self.assertEqual(canonical_work_brief_bytes(brief_value), ArtifactRepository(roots).read(reference))
        self.assertIn(f"operation={mcp_server.PROPOSAL_CREATE_TOOL}", stderr)
        self.assertIn(f"operation={mcp_server.BRIEF_PUBLISH_TOOL}", stderr)
        self.assertIn("classification=unchanged", stderr)
        self.assertIn("duration_ms=", stderr)
        self.assertIn("commit=", stderr)
        self.assertNotIn("proposal-1", stderr)
        self.assertNotIn(brief_value.title, stderr)


class ResumedReviewReconciliationTest(CheckpointPackageSupport):
    def native_fixture(self, fixture: CheckpointFixture) -> CheckpointFixture:
        native = self.enterContext(native_tools())
        return replace(
            fixture,
            call_native_tool=native.call_native_tool,
            call_advertised_tool=native.call_advertised_tool,
        )

    def test_malformed_verifier_digest_recovers_from_original_review_response(self) -> None:
        fixture = self.native_fixture(self.checkpoint_fixture(review_condition="missing"))
        job = self.review_result(fixture, {"kind": "initial", "candidate_revision": fixture.candidate_revision})
        self.assertEqual("ready", job["status"], job)
        reference = self.json_object(job["prompt_reference"])
        verification: dict[str, contracts.JsonValue] = {
            "project_root": str(fixture.project),
            "work_root": str(fixture.work),
            "artifact_ref_id": reference["accepted_artifact_reference_id"],
            "selector": reference["selector"],
            "sha256": reference["sha256"],
            "size_bytes": reference["size_bytes"],
        }
        digest = reference["sha256"]
        assert isinstance(digest, str)
        before = fixture.store.validated_snapshot()
        prompt_path = fixture.work / str(reference["selector"])
        prompt_bytes = prompt_path.read_bytes()
        rejected = fixture.call_advertised_tool(mcp_server.ARTIFACT_VERIFY_TOOL, verification | {"sha256": digest[:-1]})
        self.assertEqual("ARTIFACT_VERIFY_INVALID", rejected["code"])
        self.assertEqual(
            (False, "unchanged", "correct-input", []),
            (rejected["state_changed"], rejected["effect"], rejected["retry"], rejected["changed_surfaces"]),
        )
        message = rejected["message"]
        assert isinstance(message, str)
        for required in (
            "sha256",
            "producing response",
            "conversation/tool history",
            "fresh",
            "dispatch",
            "review-job",
            "unchanged native arguments",
            "full original response",
            "complete structured error",
            "human/coordinator",
        ):
            self.assertIn(required, message)
        recovered = fixture.call_advertised_tool(mcp_server.ARTIFACT_VERIFY_TOOL, verification)
        self.assertEqual("pinboard-verified-artifact-reference/v1", recovered["schema"])
        self.assertTrue(recovered["verified"])
        self.assertEqual(reference["sha256"], recovered["sha256"])
        self.assertEqual(before, fixture.store.validated_snapshot())
        self.assertEqual(prompt_bytes, prompt_path.read_bytes())

    def test_equivalent_commit_reuses_review_only_while_review_identity_is_current(self) -> None:
        fixture = self.native_fixture(self.checkpoint_fixture(candidate_form="working-tree", committed_context=True))
        snapshot = fixture.store.read_candidate_snapshot_context(AttemptId("work-a-1"))
        attempt = fixture.store.read_attempt_context(AttemptId("work-a-1"))
        assert snapshot is not None and isinstance(attempt, query_models.NonterminalAttemptContextFacts)
        original_snapshot = (fixture.work / snapshot.reference.selector).read_bytes()
        attempt_root = fixture.work / "attempts" / "work-a-1"
        review: dict[str, contracts.JsonValue] = {
            "kind": "record-ready",
            "attempt_id": "work-a-1",
            "candidate_revision": fixture.candidate_revision,
            "candidate_snapshot_sha256": snapshot.reference.content_sha256,
            "accepted_brief_sha256": attempt.brief_reference.content_sha256,
            "result_sha256": sha256((attempt_root / "result.md").read_bytes()).hexdigest(),
            "review_sha256": sha256((attempt_root / "review.md").read_bytes()).hexdigest(),
            "reviewer_prompt_sha256": self.commission_review(fixture, fixture.candidate_revision),
            "reviewer_task_id": "independent-reviewer",
            "verdict": "ready",
            "acceptance_evidence": "The protected candidate satisfies the accepted brief.",
        }
        common: dict[str, contracts.JsonValue] = {"project_root": str(fixture.project), "work_root": str(fixture.work)}
        stale_request: dict[str, contracts.JsonValue] = {
            **common,
            "review": review | {"accepted_brief_sha256": "0" * 64},
        }
        stale = fixture.call_native_tool(mcp_server.REVIEW_JOB_TOOL, stale_request)
        self.assertEqual("rejected", stale["status"], stale)
        current_request: dict[str, contracts.JsonValue] = {**common, "review": review}
        recorded = fixture.call_native_tool(mcp_server.REVIEW_JOB_TOOL, current_request)
        self.assertEqual("recorded", recorded["status"], recorded)
        reconciliation: dict[str, contracts.JsonValue] = {
            "target_revision": "accepted-target",
            "relation": "candidate-pending-on-accepted-base",
            "permissions": {
                "source-checkout": "allowed",
                "shared-work-root": "allowed",
                "git-metadata": "allowed",
            },
        }

        def next_operation(observation: dict[str, contracts.JsonValue]) -> dict[str, contracts.JsonValue]:
            inspected = fixture.call_advertised_tool(
                mcp_server.ATTEMPT_INSPECT_TOOL,
                {
                    "project_root": str(fixture.project),
                    "work_root": str(fixture.work),
                    "attempt_id": "work-a-1",
                    "reconciliation": observation,
                },
            )
            self.assertEqual("ok", inspected["status"], inspected)
            self.assertFalse(inspected["state_changed"])
            return self.json_object(self.json_object(inspected["continuation"])["next_operation"])

        self.assertEqual("commit-then-reinspect", next_operation(reconciliation)["kind"])
        self.commit_all(fixture.project, "equivalent clean commit")
        self.assertEqual("repository-disposition", next_operation(reconciliation)["kind"])

        integrated: dict[str, contracts.JsonValue] = {
            "target_revision": "integrated-head",
            "relation": "candidate-integrated",
        }
        cases: tuple[tuple[dict[str, contracts.JsonValue], str, str], ...] = (
            (reconciliation, "repository-disposition", "git-metadata"),
            (
                integrated
                | {"cleanup_pending": True, "permissions": {"source-checkout": "allowed", "git-metadata": "allowed"}},
                "repository-cleanup",
                "git-metadata",
            ),
            (
                integrated | {"cleanup_pending": False, "permissions": {"shared-work-root": "allowed"}},
                "action",
                "shared-work-root",
            ),
        )
        for observation, expected, effect in cases:
            with self.subTest(expected=expected):
                operation = next_operation(observation)
                self.assertEqual(expected, operation["kind"])
                if expected == "action":
                    self.assertEqual("complete", self.json_object(operation["action"])["action_kind"])
                for status in ("denied", "unknown", "missing"):
                    permissions = self.json_object(observation["permissions"]).copy()
                    if status == "missing":
                        del permissions[effect]
                    else:
                        permissions[effect] = status
                    operation = next_operation(observation | {"permissions": permissions})
                    self.assertEqual("permission-recovery", operation["kind"])
                    self.assertEqual((effect, status), (operation["effect"], operation["status"]))

        (attempt_root / "review.md").write_text("review evidence changed\n", encoding="utf-8")
        self.assertEqual("review-subagent", next_operation(reconciliation)["kind"])
        self.assertEqual(original_snapshot, (fixture.work / snapshot.reference.selector).read_bytes())

    def test_recorded_ready_review_resumes_at_git_metadata_recovery_without_launch(self) -> None:  # noqa: PLR0915 - exercises the complete resumed-review sequence
        fixture = self.native_fixture(self.terminalize_brief(self.checkpoint_fixture(candidate_form="current-head")))
        snapshot = fixture.store.read_candidate_snapshot_context(AttemptId("work-a-1"))
        attempt = fixture.store.read_attempt_context(AttemptId("work-a-1"))
        assert snapshot is not None and isinstance(attempt, query_models.NonterminalAttemptContextFacts)
        attempt_root = fixture.work / "attempts" / "work-a-1"
        review: dict[str, contracts.JsonValue] = {
            "kind": "record-ready",
            "attempt_id": "work-a-1",
            "candidate_revision": fixture.candidate_revision,
            "candidate_snapshot_sha256": snapshot.reference.content_sha256,
            "accepted_brief_sha256": attempt.brief_reference.content_sha256,
            "result_sha256": sha256((attempt_root / "result.md").read_bytes()).hexdigest(),
            "review_sha256": sha256((attempt_root / "review.md").read_bytes()).hexdigest(),
            "reviewer_prompt_sha256": self.commission_review(fixture, fixture.candidate_revision),
            "reviewer_task_id": "independent-reviewer",
            "verdict": "ready",
            "acceptance_evidence": "The exact candidate satisfies the accepted checkpoint.",
        }

        for field, value in (
            ("candidate_revision", "0" * 40),
            ("candidate_snapshot_sha256", "0" * 64),
            ("accepted_brief_sha256", "0" * 64),
            ("result_sha256", "0" * 64),
            ("review_sha256", "0" * 64),
            ("reviewer_task_id", fixture.brief.owner_task_id),
            ("verdict", "not-ready"),
            ("runtime", "codex"),
        ):
            rejected = fixture.call_native_tool(
                mcp_server.REVIEW_JOB_TOOL,
                {
                    "project_root": str(fixture.project),
                    "work_root": str(fixture.work),
                    "review": review | {field: value},
                },
            )
            with self.subTest(stale_identity=field):
                self.assertEqual("rejected", rejected["status"], rejected)
                self.assertFalse(rejected["state_changed"])
                self.assertEqual([], rejected["changed_surfaces"])

        recorded = fixture.call_native_tool(
            mcp_server.REVIEW_JOB_TOOL,
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "review": review,
            },
        )
        self.assertEqual("recorded", recorded["status"], recorded)
        self.assertNotIn("native_launch", recorded)
        self.assertEqual("present", self.json_object(recorded["candidate_review"])["kind"])
        repeated = fixture.call_native_tool(
            mcp_server.REVIEW_JOB_TOOL,
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "review": review,
            },
        )
        self.assertEqual("recorded", repeated["status"], repeated)
        self.assertFalse(repeated["state_changed"])

        relaunch = fixture.call_native_tool(
            mcp_server.REVIEW_JOB_TOOL,
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "review": {
                    "kind": "initial",
                    "attempt_id": "work-a-1",
                    "candidate_revision": fixture.candidate_revision,
                    "runtime": "codex",
                    "background": False,
                },
            },
        )
        self.assertEqual("rejected", relaunch["status"], relaunch)
        self.assertEqual("ACTION_NOT_AVAILABLE", relaunch["code"])
        self.assertNotIn("native_launch", relaunch)
        relaunch_message = relaunch["message"]
        assert isinstance(relaunch_message, str)
        self.assertIn(f"Candidate {fixture.candidate_revision} is already favorably reviewed", relaunch_message)
        self.assertIn("repository reconciliation", relaunch_message)
        self.assertNotIn("requires the current review attempt", relaunch_message)

        unreconciled = fixture.call_advertised_tool(
            mcp_server.ATTEMPT_INSPECT_TOOL,
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "attempt_id": "work-a-1",
                "reconciliation": None,
            },
        )
        self.assertEqual("ok", unreconciled["status"], unreconciled)
        self.assertFalse(unreconciled["state_changed"])
        self.assertNotIn("native_launch", unreconciled)
        unreconciled_continuation = self.json_object(unreconciled["continuation"])
        self.assertEqual("review", unreconciled_continuation["state"])
        reconcile = self.json_object(unreconciled_continuation["next_operation"])
        self.assertEqual("reconcile-repository", reconcile["kind"])
        self.assertEqual(fixture.candidate_revision, reconcile["candidate_revision"])
        self.assertTrue(reconcile["condition"])

        reconciliation: dict[str, contracts.JsonValue] = {
            "target_revision": "squash-equivalent-head",
            "relation": "candidate-pending-on-squash-equivalent-base",
            "permissions": {
                "source-checkout": "allowed",
                "shared-work-root": "allowed",
                "git-metadata": "denied",
            },
        }
        inspected = fixture.call_native_tool(
            mcp_server.ATTEMPT_INSPECT_TOOL,
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "attempt_id": "work-a-1",
                "reconciliation": reconciliation,
            },
        )
        continuation = self.json_object(inspected["continuation"])
        operation = self.json_object(continuation["next_operation"])
        self.assertEqual(
            {
                "kind": "permission-recovery",
                "target_revision": "squash-equivalent-head",
                "effect": "git-metadata",
                "status": "denied",
            },
            operation,
        )
        self.assertEqual("present", self.json_object(inspected["candidate_review"])["kind"])
        self.assertNotIn("native_launch", inspected)

        with patch(
            "pinboard.adapters.candidate_evidence.root.observe_candidate_checkout_identity",
            side_effect=RootError(RootErrorCode.PROJECT_GIT_CHECKOUT_UNAVAILABLE, "git unavailable"),
        ):
            permission_first = fixture.call_native_tool(
                mcp_server.ATTEMPT_INSPECT_TOOL,
                {
                    "project_root": str(fixture.project),
                    "work_root": str(fixture.work),
                    "attempt_id": "work-a-1",
                    "reconciliation": reconciliation,
                },
            )
        permission_operation = self.json_object(self.json_object(permission_first["continuation"])["next_operation"])
        self.assertEqual("permission-recovery", permission_operation["kind"])

        refresh_reconciliation: dict[str, contracts.JsonValue] = {
            "target_revision": "new-target",
            "relation": "target-stale",
        }
        with patch(
            "pinboard.adapters.candidate_evidence.root.observe_candidate_checkout_identity",
            side_effect=RootError(RootErrorCode.PROJECT_GIT_CHECKOUT_UNAVAILABLE, "git unavailable"),
        ):
            refresh_first = fixture.call_native_tool(
                mcp_server.ATTEMPT_INSPECT_TOOL,
                {
                    "project_root": str(fixture.project),
                    "work_root": str(fixture.work),
                    "attempt_id": "work-a-1",
                    "reconciliation": refresh_reconciliation,
                },
            )
        refresh_operation = self.json_object(self.json_object(refresh_first["continuation"])["next_operation"])
        self.assertEqual("refresh-target", refresh_operation["kind"])

        ready_reconciliation: dict[str, contracts.JsonValue] = {
            "target_revision": "squash-equivalent-head",
            "relation": "candidate-pending-on-squash-equivalent-base",
            "permissions": {
                "source-checkout": "allowed",
                "shared-work-root": "allowed",
                "git-metadata": "allowed",
            },
        }
        ready_inspected = fixture.call_native_tool(
            mcp_server.ATTEMPT_INSPECT_TOOL,
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "attempt_id": "work-a-1",
                "reconciliation": ready_reconciliation,
            },
        )
        ready_operation = self.json_object(self.json_object(ready_inspected["continuation"])["next_operation"])
        self.assertEqual("repository-disposition", ready_operation["kind"])

        with patch(
            "pinboard.adapters.candidate_evidence.root.observe_candidate_checkout_identity",
            side_effect=RootError(RootErrorCode.PROJECT_GIT_CHECKOUT_UNAVAILABLE, "git unavailable"),
        ):
            failed = fixture.call_native_tool(
                mcp_server.ATTEMPT_INSPECT_TOOL,
                {
                    "project_root": str(fixture.project),
                    "work_root": str(fixture.work),
                    "attempt_id": "work-a-1",
                    "reconciliation": ready_reconciliation,
                },
            )
        self.assertEqual("rejected", failed["status"])
        self.assertEqual("ATTEMPT_BRIEF_INVALID", failed["code"])

        subprocess.run(["git", "switch", "--detach", "HEAD"], cwd=fixture.project, check=True, capture_output=True)
        detached = fixture.call_native_tool(
            mcp_server.ATTEMPT_INSPECT_TOOL,
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "attempt_id": "work-a-1",
                "reconciliation": ready_reconciliation,
            },
        )
        self.assertEqual("ok", detached["status"])
        detached_operation = self.json_object(self.json_object(detached["continuation"])["next_operation"])
        self.assertEqual("return-for-correction", self.json_object(detached_operation["action"])["action_kind"])
        subprocess.run(["git", "switch", snapshot.branch], cwd=fixture.project, check=True, capture_output=True)

        tracked = fixture.project / "tracked.txt"
        tracked.write_text("changed after review\n", encoding="utf-8")
        drifted = fixture.call_native_tool(
            mcp_server.ATTEMPT_INSPECT_TOOL,
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "attempt_id": "work-a-1",
                "reconciliation": ready_reconciliation,
            },
        )
        drifted_operation = self.json_object(self.json_object(drifted["continuation"])["next_operation"])
        self.assertEqual("action", drifted_operation["kind"])
        drifted_action = self.json_object(drifted_operation["action"])
        self.assertEqual("return-for-correction", drifted_action["action_kind"])
        self.assertFalse(self.json_object(drifted["continuation"])["user_input_required"])
        condition = drifted_operation["condition"]
        self.assertIsInstance(condition, str)
        assert isinstance(condition, str)
        self.assertIn("same attempt", condition)
        self.assertIn("history_id", condition)
        self.assertIn("correction-source review", condition)
        self.assertIn("no user input is required", condition)
        tracked.write_text("candidate\n", encoding="utf-8")

        stale = dict(review)
        stale["result_sha256"] = "0" * 64
        rejected = fixture.call_native_tool(
            mcp_server.REVIEW_JOB_TOOL,
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "review": stale,
            },
        )
        self.assertEqual("rejected", rejected["status"], rejected)
        self.assertFalse(rejected["state_changed"])
        self.assertEqual([], rejected["changed_surfaces"])

        (attempt_root / "review.md").write_text("changed review bytes\n", encoding="utf-8")
        changed = fixture.call_native_tool(
            mcp_server.ATTEMPT_INSPECT_TOOL,
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "attempt_id": "work-a-1",
                "reconciliation": reconciliation,
            },
        )
        changed_operation = self.json_object(self.json_object(changed["continuation"])["next_operation"])
        self.assertEqual("review-subagent", changed_operation["kind"])
        self.assertEqual("absent", self.json_object(changed["candidate_review"])["kind"])


class ContinuationCueTest(CheckpointPackageSupport):
    def test_accept_checkpoint_keeps_work_active_with_a_rebind_action(self) -> None:
        fixture = self.checkpoint_fixture(checkpoint_id="checkpoint-1")

        self.record_commissioned_review(fixture, fixture.candidate_revision, "checkpoint-reviewer")
        accepted = fixture.call_advertised_tool(
            mcp_server.TRANSITION_TOOL,
            self.native_transition_request(
                fixture,
                self.project_action(fixture, "accept-checkpoint:work-a-1"),
                {
                    "checkpoint": "checkpoint-1",
                    "candidate": fixture.candidate_revision,
                    "evidence": "Checkpoint 1 verified.",
                },
            ),
        )
        self.assertEqual("committed", accepted["status"], accepted)
        self.assertEqual("do-not-retry", accepted["retry"])
        item = self.json_object(accepted["item_status"])
        self.assertEqual("active", item["state"])
        self.assertEqual({"kind": "checkpoint-accepted", "checkpoint": "checkpoint-1"}, item["review_verdict"])
        attempt = self.json_object(self.json_array(item["attempts"])[0])
        self.assertEqual("active", attempt["state"])
        self.assertIsNone(attempt["decision_batch"])
        self.assertIsNone(attempt["pause_reason"])
        self.assertEqual("checkpoint-1", self.json_object(attempt["current_checkpoint"])["checkpoint_id"])
        self.assertIn("Item authority covers", str(accepted["continuation"]))
        self.assertIn("missing resource permission", str(accepted["continuation"]))

        inspected = fixture.call_advertised_tool(
            mcp_server.ATTEMPT_INSPECT_TOOL,
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "attempt_id": fixture.brief.attempt_id,
                "reconciliation": None,
            },
        )
        continuation = self.json_object(inspected["continuation"])
        self.assertFalse(continuation["user_input_required"])
        operation = self.json_object(continuation["next_operation"])
        self.assertEqual({"target": "attempt", "action_kind": "rebind-attempt"}, operation["action"])
        self.assertIn("Item authority covers", str(operation["condition"]))
        self.assertIn("explicit hold", str(operation["condition"]))

        action_id: dict[str, contracts.JsonValue] = {
            "kind": self.json_object(operation["action"])["action_kind"],
            "subject": continuation["attempt_id"],
        }
        discovered = fixture.call_advertised_tool(
            mcp_server.ACTIONS_TOOL,
            {
                "request": {
                    "project_root": str(fixture.project),
                    "work_root": str(fixture.work),
                    "role": "project",
                    "action_id": action_id,
                }
            },
        )
        self.assertEqual("ok", discovered["status"], discovered)
        (rebind,) = self.json_array(discovered["actions"])
        self.assertEqual(action_id, self.json_object(rebind)["action_id"])

    def test_accept_review_and_continue_commits_an_active_attempt(self) -> None:
        fixture = self.checkpoint_fixture()
        evidence = "Round 1 verified."
        continued = fixture.call_advertised_tool(
            mcp_server.TRANSITION_TOOL,
            self.native_transition_request(
                fixture,
                self.project_action(fixture, "accept-review-and-continue:work-a-1"),
                {"candidate": fixture.candidate_revision, "evidence": evidence},
            ),
        )
        self.assertEqual("committed", continued["status"], continued)
        item = self.json_object(continued["item_status"])
        self.assertEqual("active", item["state"])
        self.assertEqual({"kind": "accepted-and-continued", "evidence": evidence}, item["review_verdict"])
        attempt = self.json_object(self.json_array(item["attempts"])[0])
        self.assertEqual("active", attempt["state"])

    def test_attempt_inspect_populates_turn_continuation_only_for_active_and_review_without_decision_batch(
        self,
    ) -> None:
        fixture = self.checkpoint_fixture()
        # In review state with decision_batch=None -> populated.
        review_inspect = fixture.call_advertised_tool(
            mcp_server.ATTEMPT_INSPECT_TOOL,
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "attempt_id": "work-a-1",
                "reconciliation": None,
            },
        )
        review_cue = review_inspect["turn_continuation"]
        self.assertIsInstance(review_cue, str)
        assert isinstance(review_cue, str)
        self.assertIn("in review", review_cue)

        # Active state with decision_batch=None -> populated.
        returned = self.transition_result(
            fixture,
            self.project_action(fixture, "return-for-correction:work-a-1"),
            {"reason": "Return to active."},
        )
        self.assertEqual("committed", returned["status"], returned)
        active_inspect = fixture.call_advertised_tool(
            mcp_server.ATTEMPT_INSPECT_TOOL,
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "attempt_id": "work-a-1",
                "reconciliation": None,
            },
        )
        active_cue = active_inspect["turn_continuation"]
        self.assertIsInstance(active_cue, str)
        assert isinstance(active_cue, str)
        self.assertIn("is active", active_cue)

        # Paused with decision_batch -> None.
        paused = self.transition_result(
            fixture,
            self.project_action(fixture, "pause:work-a-1"),
            {
                "schema": "pinboard-pause-decisions/v1",
                "reason": "Need choice.",
                "decisions": [
                    {
                        "decision_id": "d1",
                        "question": "Which option?",
                        "options": ["A", "B"],
                        "recommendation": "A",
                        "unblocks": "Continue",
                        "deferral_cost": "Blocks",
                    }
                ],
            },
        )
        self.assertEqual("committed", paused["status"], paused)
        paused_inspect = fixture.call_advertised_tool(
            mcp_server.ATTEMPT_INSPECT_TOOL,
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "attempt_id": "work-a-1",
                "reconciliation": None,
            },
        )
        self.assertIsNone(paused_inspect["turn_continuation"])

        # Blocked -> None (use a fresh fixture in active state).
        blocked_fixture = self.checkpoint_fixture()
        returned_for_block = self.transition_result(
            blocked_fixture,
            self.project_action(blocked_fixture, "return-for-correction:work-a-1"),
            {"reason": "Return to active before blocking."},
        )
        self.assertEqual("committed", returned_for_block["status"], returned_for_block)
        blocked = self.transition_result(
            blocked_fixture,
            self.project_action(blocked_fixture, "block:work-a-1"),
            {"unblocker": {"kind": "outside-condition", "condition": "Waiting on external service."}},
        )
        self.assertEqual("committed", blocked["status"], blocked)
        blocked_inspect = blocked_fixture.call_advertised_tool(
            mcp_server.ATTEMPT_INSPECT_TOOL,
            {
                "project_root": str(blocked_fixture.project),
                "work_root": str(blocked_fixture.work),
                "attempt_id": "work-a-1",
                "reconciliation": None,
            },
        )
        self.assertIsNone(blocked_inspect["turn_continuation"])

    def test_proposal_create_appends_nested_attempt_cue_for_checkout_and_actor_task_id_only(self) -> None:
        fixture = self.checkpoint_fixture()
        # Nested in calling checkout on active/review branch -> appends cue.
        nested_checkout = fixture.call_advertised_tool(
            mcp_server.PROPOSAL_CREATE_TOOL,
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "proposal": {**proposal_input(), "proposal_id": "follow-up-checkout"},
                "actor_task_id": "other-task",
                "actor_host_id": "host-1",
            },
        )
        self.assertEqual("committed", nested_checkout["status"], nested_checkout)
        self.assertIn("Return to live attempt 'work-a-1'", str(nested_checkout["continuation"]))

        # Switch checkout to a different branch so checkout branch no longer matches:
        subprocess.run(
            ["git", "checkout", "-b", "other-branch"],
            cwd=fixture.project,
            check=True,
            capture_output=True,
            text=True,
        )

        # Standalone caller with different actor_task_id on main -> no nested attempt cue.
        standalone = fixture.call_advertised_tool(
            mcp_server.PROPOSAL_CREATE_TOOL,
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "proposal": {**proposal_input(), "proposal_id": "follow-up-standalone"},
                "actor_task_id": "unrelated-task",
                "actor_host_id": "host-1",
            },
        )
        self.assertEqual("committed", standalone["status"], standalone)
        self.assertNotIn("Return to live attempt", str(standalone["continuation"]))

        # Same owner_task_id as the live review attempt on another branch -> appends cue.
        nested_owner = fixture.call_advertised_tool(
            mcp_server.PROPOSAL_CREATE_TOOL,
            {
                "project_root": str(fixture.project),
                "work_root": str(fixture.work),
                "proposal": {**proposal_input(), "proposal_id": "follow-up-owner"},
                "actor_task_id": fixture.brief.owner_task_id,
                "actor_host_id": "host-1",
            },
        )
        self.assertEqual("committed", nested_owner["status"], nested_owner)
        self.assertIn("Return to live attempt 'work-a-1'", str(nested_owner["continuation"]))


if __name__ == "__main__":
    unittest.main()
