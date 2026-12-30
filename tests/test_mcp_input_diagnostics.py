import asyncio
import io
import unittest
from hashlib import sha256
from pathlib import Path
from typing import override
from unittest.mock import patch

import msgspec

from pinboard.application import dispatch_models
from pinboard.domain import decision_models
from pinboard.mcp import common, contracts, execution, input_diagnostics, tool_names
from pinboard.mcp import server as mcp_server
from tests import test_mcp
from tests.native_support import NativeTools, advertised_reply, call_advertised_tool, shared_native_tools
from tests.test_proposals import proposal as proposal_input

_FORBIDDEN_LEAK_SUBSTRINGS = (
    "validation error",
    "errors.pydantic.dev",
    "pydantic",
    "Arguments",
    "matching regex",
)

_ENVELOPE_TOOLS: frozenset[str] = frozenset(
    {
        tool_names.ACTIONS_TOOL,
        tool_names.ATTEMPT_AUTHORITY_TOOL,
        tool_names.BRIEF_CONTRACT_TOOL,
        tool_names.BRIEF_DRAFT_EXPORT_TOOL,
        tool_names.BRIEF_REVIEW_TOOL,
        tool_names.BRIEF_SOURCE_PLAN_OUTPUT_TOOL,
        tool_names.BRIEF_SOURCES_TOOL,
        tool_names.CANCEL_TOOL,
        tool_names.CONSOLIDATE_TOOL,
        tool_names.DESIGN_NOTE_TOOL,
        tool_names.EVIDENCE_READ_TOOL,
        tool_names.FIXTURE_REVIEW_TOOL,
        tool_names.INITIATIVE_TOOL,
        tool_names.ITEM_DEFINITION_TOOL,
        tool_names.ITEM_STATUS_TOOL,
        tool_names.OBLIGATION_COVERAGE_TOOL,
        tool_names.ORDER_TOOL,
        tool_names.PARALLEL_PREVIEW_TOOL,
        tool_names.PR_REVIEW_TOOL,
        tool_names.PREPARATION_AUTHORITY_TOOL,
        tool_names.QUERY_TOOL,
        tool_names.TRANSITION_TOOL,
    }
)


def _example_dict(tool: str, arguments: dict[str, contracts.JsonValue] | None = None) -> dict[str, contracts.JsonValue]:
    shape = input_diagnostics.minimal_argument_shape(tool, arguments or {})
    assert shape is not None
    payload = shape.partition(": ")[2]
    decoded = msgspec.json.decode(payload)
    assert isinstance(decoded, dict)
    return decoded


def _assert_clean_rejection(
    testcase: unittest.TestCase,
    tool: str,
    arguments: dict[str, contracts.JsonValue],
    *,
    require_shape: bool = False,
) -> dict[str, contracts.JsonValue]:
    reply = advertised_reply(tool, arguments)
    testcase.assertFalse(reply.is_error, f"{tool} returned is_error=True for {arguments!r}")
    record = reply.structured_content
    testcase.assertIsInstance(record, dict, f"{tool} returned non-dict structured_content for {arguments!r}")
    assert isinstance(record, dict)
    testcase.assertEqual("rejected", record["status"], f"{tool} status mismatch: {record!r}")
    testcase.assertEqual("unchanged", record["effect"], f"{tool} effect mismatch: {record!r}")
    testcase.assertEqual("correct-input", record["retry"], f"{tool} retry mismatch: {record!r}")
    testcase.assertIs(False, record["state_changed"], f"{tool} state_changed mismatch: {record!r}")
    testcase.assertEqual([], record["changed_surfaces"], f"{tool} changed_surfaces mismatch: {record!r}")
    message = str(record["message"])
    for forbidden in _FORBIDDEN_LEAK_SUBSTRINGS:
        testcase.assertNotIn(forbidden, message, f"{tool} leaked {forbidden!r} in {message!r}")
    if require_shape:
        label, separator, example = message.splitlines()[-1].partition(": ")
        testcase.assertTrue(
            separator and label.startswith("Minimal argument shape"), f"{tool} missing shape: {message!r}"
        )
        if tool == tool_names.TRANSITION_TOOL:
            decoded = msgspec.json.decode(example)
            assert isinstance(decoded, dict)
            contracts.decode_transition_request(decoded)
        else:
            dec_hook = dispatch_models.dispatch_environment_dec_hook if tool == tool_names.DISPATCH_TOOL else None
            msgspec.json.decode(
                example,
                type=input_diagnostics._REQUEST_CONTRACTS[tool],
                strict=True,
                dec_hook=dec_hook,
            )
    return record


class McpInputDiagnosticsTest(unittest.TestCase):
    @override
    def setUp(self) -> None:
        temporary, self.project, roots = test_mcp.McpTransportTest()._project()
        self.addCleanup(temporary.cleanup)
        self.work_root = roots.work_root
        self.paths: dict[str, contracts.JsonValue] = {
            "project_root": str(self.project),
            "work_root": str(roots.work_root),
        }

    def test_advertised_argument_failures_name_the_correct_envelope_and_selected_leaf(self) -> None:
        paths = self.paths
        cases: list[tuple[str, dict[str, contracts.JsonValue], str, type[msgspec.Struct]]] = [
            (
                mcp_server.ITEM_DEFINITION_TOOL,
                paths | {"item_id": "work-a"},
                "ITEM_DEFINITION_REQUEST_INVALID",
                contracts.ItemDefinitionEnvelope,
            ),
            (
                mcp_server.ITEM_DEFINITION_TOOL,
                {"request": paths | {"operation": "current"}},
                "ITEM_DEFINITION_REQUEST_INVALID",
                contracts.ItemDefinitionEnvelope,
            ),
            (
                mcp_server.ITEM_STATUS_TOOL,
                {"request": paths | {"operation": "branch"}},
                "ITEM_STATUS_INVALID",
                contracts.ItemStatusEnvelope,
            ),
            (
                mcp_server.BRIEF_REVIEW_TOOL,
                {"request": paths | {"operation": "publish-file", "brief_artifact_ref_id": 1}},
                "BRIEF_REVIEW_REQUEST_INVALID",
                contracts.BriefReviewEnvelope,
            ),
            (
                mcp_server.OVERVIEW_TOOL,
                {"request": paths | {"max_items": 1, "continuation": None}},
                "OVERVIEW_INVALID",
                contracts.OverviewRequest,
            ),
            (
                mcp_server.OVERVIEW_TOOL,
                paths | {"max_items": 1},
                "OVERVIEW_INVALID",
                contracts.OverviewRequest,
            ),
        ]
        cases.extend(
            (
                mcp_server.ACTIONS_TOOL,
                dict[str, contracts.JsonValue](request=paths | {"role": role.value, "unexpected": True}),
                "ACTIONS_INVALID",
                contracts.ActionsEnvelope,
            )
            for role in decision_models.Role
        )
        for name, arguments, code, wire_type in cases:
            with self.subTest(tool=name, arguments=arguments):
                reply = advertised_reply(name, arguments)
                self.assertFalse(reply.is_error)
                record = reply.structured_content
                assert isinstance(record, dict)
                self.assertEqual("rejected", record["status"])
                self.assertEqual(code, record["code"])
                self.assertEqual("correct-input", record["retry"])
                self.assertEqual("unchanged", record["effect"])
                self.assertIs(False, record["state_changed"])
                self.assertEqual([], record["changed_surfaces"])
                message = str(record["message"])
                for forbidden in _FORBIDDEN_LEAK_SUBSTRINGS:
                    self.assertNotIn(forbidden, message)
                label, separator, example = message.splitlines()[-1].partition(": ")
                self.assertTrue(separator and label.startswith("Minimal argument shape"))
                shape = msgspec.json.decode(example, type=wire_type)
                inner = arguments.get("request", arguments)
                assert isinstance(inner, dict)
                if isinstance(shape, contracts.ActionsEnvelope):
                    self.assertIn(f'"role":"{inner["role"]}"', example)
                    self.assertNotIn('"action_id":', example)
                    if isinstance(shape.request, (contracts.WorkerActionsRequest, contracts.PreparerActionsRequest)):
                        self.assertEqual("lease-id", shape.request.lease_id)
                        self.assertEqual(1, shape.request.generation)
                if "operation" in inner:
                    self.assertIn(f'"operation":"{inner["operation"]}"', example)
                if isinstance(shape, contracts.ItemDefinitionEnvelope):
                    repaired = call_advertised_tool(
                        name, {"request": msgspec.to_builtins(shape.request) | paths | {"item_id": "work-a"}}
                    )
                    self.assertEqual("work-a", repaired["item_id"])
                if isinstance(shape, contracts.OverviewRequest):
                    repaired = call_advertised_tool(name, msgspec.to_builtins(shape) | paths)
                    self.assertIn("items", repaired)

    def test_advertised_argument_examples_cover_every_canonical_operation(self) -> None:
        cases = (
            (
                mcp_server.ITEM_DEFINITION_TOOL,
                "ITEM_DEFINITION_REQUEST_INVALID",
                contracts.ItemDefinitionEnvelope,
            ),
            (
                mcp_server.ITEM_STATUS_TOOL,
                "ITEM_STATUS_INVALID",
                contracts.ItemStatusEnvelope,
            ),
            (
                mcp_server.BRIEF_REVIEW_TOOL,
                "BRIEF_REVIEW_REQUEST_INVALID",
                contracts.BriefReviewEnvelope,
            ),
        )
        for name, code, envelope in cases:
            envelope_info = msgspec.inspect.type_info(envelope)
            assert isinstance(envelope_info, msgspec.inspect.StructType)
            requests = next(field.type for field in envelope_info.fields if field.name == "request")
            assert isinstance(requests, msgspec.inspect.UnionType)
            expected_tags: list[str] = []
            for leaf in requests.types:
                assert isinstance(leaf, msgspec.inspect.StructType)
                assert leaf.tag_field == "operation" and isinstance(leaf.tag, str)
                expected_tags.append(leaf.tag)
            unrecognized_requests: tuple[dict[str, contracts.JsonValue], ...] = (
                {},
                {"operation": "unknown-operation"},
            )
            for request in unrecognized_requests:
                with self.subTest(tool=name, request=request):
                    result = call_advertised_tool(name, {"request": request})
                    self.assertEqual(code, result["code"])
                    self.assertEqual("correct-input", result["retry"])
                    self.assertEqual("unchanged", result["effect"])
                    message = str(result["message"])
                    self.assertNotIn("Minimal argument shape", message)
                    self.assertNotIn("Unexpected field(s) in request", message)
                    self.assertNotIn("Missing required field(s) in request", message)
                    self.assertIn(f"Valid request.operation values: {', '.join(expected_tags)}.", message)
            for leaf in requests.types:
                assert isinstance(leaf, msgspec.inspect.StructType)
                assert leaf.tag_field == "operation" and isinstance(leaf.tag, str)
                with self.subTest(tool=name, operation=leaf.tag):
                    result = call_advertised_tool(name, {"request": {"operation": leaf.tag}})
                    self.assertEqual(code, result["code"])
                    self.assertEqual("correct-input", result["retry"])
                    self.assertEqual("unchanged", result["effect"])
                    message = str(result["message"])
                    label, separator, example = message.splitlines()[-1].partition(": ")
                    self.assertTrue(separator and label.startswith("Minimal argument shape"))
                    shape = msgspec.json.decode(example, type=envelope)
                    self.assertIs(type(shape.request), leaf.cls)

    def test_all_37_tools_matrix_missing_unknown_wrapper_and_outer_types(self) -> None:
        all_tools = set(input_diagnostics._REQUEST_CONTRACTS.keys()) | {tool_names.TRANSITION_TOOL}
        listed_tools = {tool.name for tool in asyncio.run(shared_native_tools().server.list_tools())}
        self.assertEqual(listed_tools, all_tools)
        self.assertEqual(37, len(all_tools))
        for tool in sorted(all_tools):
            with self.subTest(tool=tool, case="empty-missing"):
                _assert_clean_rejection(self, tool, {}, require_shape=True)
            with self.subTest(tool=tool, case="unknown-non-ident-and-spoofed-ctx"):
                _assert_clean_rejection(
                    self,
                    tool,
                    {"bad-key!": 1, "ctx": "spoofed"},
                    require_shape=True,
                )
            with self.subTest(tool=tool, case="wrong-wrapper-vs-flat"):
                if tool in _ENVELOPE_TOOLS:
                    flat_args: dict[str, contracts.JsonValue] = self.paths | {"item_id": "work-a"}
                    record = _assert_clean_rejection(self, tool, flat_args, require_shape=True)
                    self.assertIn("request", str(record["message"]))
                else:
                    wrapped_args: dict[str, contracts.JsonValue] = {"request": self.paths}
                    record = _assert_clean_rejection(self, tool, wrapped_args, require_shape=True)
                    self.assertIn("no request wrapper", str(record["message"]))
            with self.subTest(tool=tool, case="wrong-outer-type"):
                if tool in _ENVELOPE_TOOLS:
                    _assert_clean_rejection(self, tool, {"request": "not-an-object"}, require_shape=True)
                else:
                    bad_type = _example_dict(tool) | {"project_root": 123, "work_root": 456}
                    _assert_clean_rejection(self, tool, bad_type, require_shape=False)

    def test_multi_missing_required_keys_reports_every_missing_key_at_once(self) -> None:
        record = _assert_clean_rejection(
            self,
            tool_names.ATTEMPT_INSPECT_TOOL,
            {"attempt_id": "work-a-1", "reconciliation": None},
            require_shape=True,
        )
        message = str(record["message"])
        self.assertIn("project_root", message)
        self.assertIn("work_root", message)
        def_record = _assert_clean_rejection(
            self,
            tool_names.ITEM_DEFINITION_TOOL,
            {"request": {"operation": "current", "item_id": "work-a"}},
            require_shape=True,
        )
        def_message = str(def_record["message"])
        self.assertIn("project_root", def_message)
        self.assertIn("work_root", def_message)

    def test_multi_envelope_shapes_and_transition_close_precedence(self) -> None:
        self.assertIsNone(
            input_diagnostics.minimal_argument_shape(
                tool_names.ACTIONS_TOOL, {"request": {"subject": {"kind": "item", "item_id": "x"}}}
            )
        )
        actions_shape = input_diagnostics.minimal_argument_shape(
            tool_names.ACTIONS_TOOL, {"request": {"role": "observer", "subject": {"kind": "item", "item_id": "x"}}}
        )
        assert actions_shape is not None
        msgspec.json.decode(actions_shape.partition(": ")[2], type=contracts.SubjectActionsEnvelope, strict=True)
        order_shape = input_diagnostics.minimal_argument_shape(
            tool_names.ORDER_TOOL, {"request": {"order": {"schema": "pinboard-live-order-place/v1"}}}
        )
        assert order_shape is not None
        msgspec.json.decode(order_shape.partition(": ")[2], type=contracts.PlaceOrderEnvelope, strict=True)
        small_shape = input_diagnostics.minimal_argument_shape(
            tool_names.BRIEF_PUBLISH_TOOL, {"brief": {"schema": "pinboard-small-work-brief/v1"}}
        )
        assert small_shape is not None
        msgspec.json.decode(small_shape.partition(": ")[2], type=contracts.SmallBriefPublishRequest, strict=True)

        # ValueError paths from decode_transition_request return structured rejection with shape.
        bad_requests: tuple[dict[str, contracts.JsonValue], ...] = (
            {"request": "not-a-dict"},
            {"request": {"role": "project"}},
            {"request": {"action": {"kind": "pause"}}},
            {
                "request": {
                    "receipt": {"action_id": {"kind": "nonexistent", "subject": "work-a"}, "subject_revision": "1"}
                }
            },
        )
        for bad_request in bad_requests:
            with self.subTest(bad_request=bad_request):
                _assert_clean_rejection(self, tool_names.TRANSITION_TOOL, bad_request, require_shape=True)

        # Close-receipt refusal precedence is preserved on invalid transition requests.
        close_attempt = _assert_clean_rejection(
            self,
            tool_names.TRANSITION_TOOL,
            {
                "request": self.paths
                | {
                    "role": "project",
                    "receipt": {"action_id": {"kind": "close", "subject": "work-a"}, "subject_revision": "1"},
                    "payload": {"outcome": "done"},
                }
            },
            require_shape=False,
        )
        self.assertIn("pinboard_close", str(close_attempt["message"]))
        self.assertNotIn("Minimal argument shape", str(close_attempt["message"]))

    def test_advertised_regex_rejections_cover_formerly_bypassing_modules_and_untruncated_query(self) -> None:
        paths = self.paths
        transition: dict[str, contracts.JsonValue] = paths | {
            "role": "project",
            "receipt": {
                "action_id": {"kind": "accept-checkpoint", "subject": "work-a-1"},
                "subject_revision": "1",
            },
            "payload": {"checkpoint": "delivery", "candidate": "candidate", "evidence": "Review evidence."},
            "actor_task_id": "project/task",
            "actor_host_id": "local",
        }
        cases: tuple[tuple[str, dict[str, contracts.JsonValue], str, str, str], ...] = (
            (
                mcp_server.PROPOSAL_CREATE_TOOL,
                paths
                | {
                    "proposal": proposal_input() | {"proposal_id": "ID with spaces"},
                    "actor_task_id": "test-task",
                    "actor_host_id": "local",
                },
                "PROPOSAL_INVALID",
                "$.proposal.proposal_id",
                "lowercase ASCII letters or digits",
            ),
            (
                mcp_server.REVIEW_JOB_TOOL,
                paths
                | {
                    "review": {
                        "kind": "initial",
                        "attempt_id": "a/b",
                        "candidate_revision": "candidate",
                        "runtime": "codex",
                        "background": False,
                    }
                },
                "REVIEW_JOB_INVALID",
                "$.review.attempt_id",
                "one path component without slashes",
            ),
            (
                mcp_server.TRANSITION_TOOL,
                {"request": transition},
                "TRANSITION_INPUT_INVALID",
                "$.request.actor_task_id",
                "runtime-issued ID without slashes",
            ),
            (
                mcp_server.ITEM_STATUS_TOOL,
                {"request": paths | {"operation": "item", "item_id": "a/b"}},
                "ITEM_STATUS_INVALID",
                "$.request.item_id",
                "one path component without slashes",
            ),
            (
                mcp_server.QUERY_TOOL,
                {"request": paths | {"depends_on": "BAD ID"}},
                "QUERY_INVALID",
                "$.request.depends_on",
                "lowercase ASCII letters or digits",
            ),
            (
                mcp_server.INITIATIVE_TOOL,
                {"request": paths | {"operation": "read", "initiative_id": "BAD ID"}},
                "INITIATIVE_INPUT_INVALID",
                "$.request.initiative_id",
                "Start with a lowercase ASCII letter or digit",
            ),
            (
                mcp_server.OBLIGATION_COVERAGE_TOOL,
                {"request": paths | {"operation": "planned-replacement", "item_id": "BAD ID"}},
                "TRANSITION_INPUT_INVALID",
                "$.request.item_id",
                "lowercase ASCII letters or digits",
            ),
            (
                mcp_server.DESIGN_NOTE_TOOL,
                {"request": paths | {"operation": "history", "item_id": "BAD ID"}},
                "input-invalid",
                "$.request.item_id",
                "lowercase ASCII letters or digits",
            ),
            (
                mcp_server.PR_REVIEW_TOOL,
                {"request": paths | {"operation": "status", "item_id": "a/b"}},
                "PR_REVIEW_INVALID",
                "$.request.item_id",
                "one path component without slashes",
            ),
            (
                mcp_server.EVIDENCE_READ_TOOL,
                {"request": paths | {"operation": "file-start", "path": "bad\x00path", "max_batch_bytes": 1000}},
                "EVIDENCE_READ_INVALID",
                "$.request.path",
                "nonempty string without NUL characters",
            ),
            (
                mcp_server.CANCEL_TOOL,
                {"request": paths | {"operation": "preview", "item_id": "BAD ID"}},
                "TRANSITION_INPUT_INVALID",
                "$.request.item_id",
                "lowercase ASCII letters or digits",
            ),
            (
                mcp_server.CONSOLIDATE_TOOL,
                {
                    "request": paths
                    | {
                        "operation": "preview",
                        "actor_task_id": "bad/task",
                        "selection": {
                            "sources": [{"item_id": "source-a", "replacement_cost": "cost"}],
                            "campaign": {"item_id": "campaign-a", "create": False, "definition": None},
                            "checkpoint_targets": [],
                            "membership_intent": {"kind": "no-initiatives"},
                        },
                    }
                },
                "TRANSITION_INPUT_INVALID",
                "$.request.actor_task_id",
                "runtime-issued ID without slashes",
            ),
        )
        for name, arguments, code, field, constraint in cases:
            with self.subTest(tool=name):
                result = call_advertised_tool(name, arguments)
                self.assertEqual(code, result["code"])
                self.assertEqual("correct-input", result["retry"])
                self.assertEqual("unchanged", result["effect"])
                self.assertIs(False, result["state_changed"])
                self.assertEqual([], result["changed_surfaces"])
                message = str(result["message"])
                self.assertIn(field, message)
                self.assertIn(constraint, message)
                self.assertNotIn("matching regex", message)
                self.assertNotIn("Minimal argument shape", message)

        # Query decode errors with long payloads must not be truncated at 500 characters.
        long_unknown_keys: dict[str, contracts.JsonValue] = {f"unknown_field_{index:02d}": index for index in range(40)}
        query_long = _assert_clean_rejection(
            self, mcp_server.QUERY_TOOL, {"request": long_unknown_keys}, require_shape=True
        )
        self.assertGreater(len(str(query_long["message"])), 500)
        self.assertFalse(str(query_long["message"]).endswith("…"))

        # Every one of the 37 registered tools formats project_root regex failures in plain English.
        all_tools = set(input_diagnostics._REQUEST_CONTRACTS.keys()) | {tool_names.TRANSITION_TOOL}
        self.assertEqual(37, len(all_tools))
        for tool in sorted(all_tools):
            with self.subTest(tool=tool, case="all-37-regex-project-root"):
                example = _example_dict(tool)
                if tool in _ENVELOPE_TOOLS:
                    inner = example["request"]
                    assert isinstance(inner, dict)
                    inner["project_root"] = "bad\x00root"
                else:
                    example["project_root"] = "bad\x00root"
                record = _assert_clean_rejection(self, tool, example, require_shape=False)
                message = str(record["message"])
                if tool in {tool_names.DESIGN_NOTE_TOOL, tool_names.INITIATIVE_TOOL}:
                    # These two contracts type project_root as min_length=1 str without a NUL regex;
                    # their regex fields are covered in the explicit cases above.
                    self.assertIn("embedded null byte", message)
                else:
                    self.assertIn("nonempty string without NUL characters", message)
                self.assertNotIn("matching regex", message)
                self.assertNotIn("Minimal argument shape", message)

    def test_invalid_outer_arguments_skip_trace_preflight_disk_reads_and_sqlite(self) -> None:
        executor = execution.BoundedExecutor(worker_count=1, unfinished_limit=1)
        self.addCleanup(executor.shutdown)
        capture = execution.AutomaticCapture(common.select_capture_item)
        server = mcp_server.create_server(
            executor, execution.Diagnostics(io.StringIO(), event_limit=4, line_limit=256), capture=capture
        )
        native = NativeTools(server)
        self.addCleanup(native.close)

        missing_brief = self.project / "never-read-brief.json"
        invalid_cases: tuple[tuple[str, dict[str, contracts.JsonValue]], ...] = (
            (tool_names.ITEM_STATUS_TOOL, {}),
            (tool_names.ITEM_STATUS_TOOL, {"request": "bad"}),
            (tool_names.ITEM_STATUS_TOOL, {"request": {"project_root": "", "work_root": str(self.work_root)}}),
            (tool_names.ITEM_STATUS_TOOL, {"request": {"project_root": 123, "work_root": str(self.work_root)}}),
            (tool_names.ITEM_STATUS_TOOL, {"request": {"project_root": str(self.project), "work_root": ""}}),
            (tool_names.ITEM_STATUS_TOOL, {"request": {"project_root": str(self.project), "work_root": 123}}),
            (
                tool_names.ITEM_STATUS_TOOL,
                {"project_root": str(self.project), "work_root": str(self.work_root), "item_id": "work-a"},
            ),
            (
                tool_names.BRIEF_PUBLISH_FILE_TOOL,
                {
                    "project_root": "",
                    "work_root": str(self.work_root),
                    "brief_path": str(missing_brief),
                    "brief_sha256": "0" * 64,
                },
            ),
            (
                tool_names.BRIEF_PUBLISH_FILE_TOOL,
                {
                    "project_root": 123,
                    "work_root": str(self.work_root),
                    "brief_path": str(missing_brief),
                    "brief_sha256": "0" * 64,
                },
            ),
            (
                tool_names.BRIEF_PUBLISH_FILE_TOOL,
                {
                    "project_root": str(self.project),
                    "work_root": "",
                    "brief_path": str(missing_brief),
                    "brief_sha256": "0" * 64,
                },
            ),
        )
        with (
            patch.object(
                execution.contributor_traces,
                "read_project_trace_settings",
                side_effect=AssertionError("trace settings must not be read on invalid outer input"),
            ),
            patch.object(
                common,
                "select_capture_item",
                side_effect=AssertionError("SQLite item selector must not run on invalid outer input"),
            ),
            patch.object(
                Path,
                "read_bytes",
                side_effect=AssertionError("disk read must not run on invalid outer input"),
            ),
        ):
            for tool, arguments in invalid_cases:
                with self.subTest(tool=tool, arguments=arguments):
                    reply = native.advertised_reply(tool, arguments)
                    self.assertFalse(reply.is_error)
                    record = reply.structured_content
                    assert isinstance(record, dict)
                    self.assertEqual("rejected", record["status"])
                    self.assertEqual("unchanged", record["effect"])
                    self.assertEqual("correct-input", record["retry"])
                    self.assertIs(False, record["state_changed"])
                    self.assertEqual([], record["changed_surfaces"])

    def test_authority_status_with_invalid_subject_returns_typed_rejection(self) -> None:
        cases = (
            (mcp_server.PREPARATION_AUTHORITY_TOOL, "item_id"),
            (mcp_server.ATTEMPT_AUTHORITY_TOOL, "attempt_id"),
        )
        for name, field in cases:
            with self.subTest(tool=name):
                result = call_advertised_tool(name, {"request": self.paths | {"operation": "status", field: "a/b"}})
                self.assertEqual("rejected", result["status"])
                self.assertEqual("TRANSITION_INPUT_INVALID", result["code"])
                self.assertEqual("invalid", result[field])
                self.assertEqual("correct-input", result["retry"])
                self.assertEqual("unchanged", result["effect"])
                self.assertIs(False, result["state_changed"])
                self.assertEqual([], result["changed_surfaces"])
                message = str(result["message"])
                self.assertIn(f"$.request.{field}", message)
                self.assertIn("one path component without slashes", message)
                self.assertNotIn("matching regex", message)

    def test_argument_shapes_stay_off_root_and_selected_file_failures(self) -> None:
        paths = self.paths
        review = self.project / "invalid-review.json"
        review.write_bytes(b"{}")
        root = call_advertised_tool(
            mcp_server.OVERVIEW_TOOL,
            paths | {"project_root": str(self.project / "missing"), "max_items": 1, "continuation": None},
        )
        self.assertEqual("OVERVIEW_INVALID", root["code"])
        self.assertNotIn("Minimal argument shape", str(root["message"]))
        file = call_advertised_tool(
            mcp_server.BRIEF_REVIEW_TOOL,
            {
                "request": paths
                | {
                    "operation": "publish-file",
                    "brief_artifact_ref_id": 1,
                    "review_path": str(review),
                    "review_sha256": sha256(review.read_bytes()).hexdigest(),
                }
            },
        )
        self.assertEqual("BRIEF_REVIEW_REQUEST_INVALID", file["code"])
        self.assertIn("Cannot decode selected review", str(file["message"]))
        self.assertNotIn("Minimal argument shape", str(file["message"]))

    def test_missing_or_unknown_union_tag_lists_valid_values_without_guessing_branch(self) -> None:
        paths = self.paths
        cases: tuple[tuple[str, dict[str, contracts.JsonValue], str, tuple[str, ...]], ...] = (
            (
                tool_names.ATTEMPT_AUTHORITY_TOOL,
                paths
                | {
                    "operation": "acquir",
                    "attempt_id": "work-a-1",
                    "task_id": "task-1",
                    "host_id": "Mac",
                    "ttl_seconds": 60,
                },
                "operation",
                ("status", "acquire", "renew", "release", "revoke"),
            ),
            (
                tool_names.BRIEF_REVIEW_TOOL,
                paths | {"brief_artifact_ref_id": 1, "artifact_revision": 1, "review": {}},
                "operation",
                ("publish", "publish-file", "status"),
            ),
            (
                tool_names.INITIATIVE_TOOL,
                paths | {"initiative_id": "init-a"},
                "operation",
                (
                    "create",
                    "revise",
                    "member-add",
                    "member-remove",
                    "mark-off-roadmap",
                    "clear-off-roadmap",
                    "decision",
                    "assess",
                    "read",
                    "roadmap",
                    "live-summary",
                ),
            ),
            (
                tool_names.DESIGN_NOTE_TOOL,
                paths | {"operation": "get", "item_id": "work-a"},
                "operation",
                ("publish", "publish-file", "read", "history"),
            ),
            (
                tool_names.CONSOLIDATE_TOOL,
                paths | {"selection": {}, "binding": {}, "human_confirmation": "yes"},
                "operation",
                ("preview", "confirm"),
            ),
            (
                tool_names.PR_REVIEW_TOOL,
                paths | {"operation": "review", "item_id": "work-a", "round": {}},
                "operation",
                (
                    "status",
                    "actions",
                    "start",
                    "start-file",
                    "review-brief",
                    "review-brief-file",
                    "observe",
                    "round",
                    "round-file",
                    "close",
                ),
            ),
            (
                tool_names.ACTIONS_TOOL,
                paths | {"role": "admin"},
                "role",
                ("observer", "project", "worker", "preparer"),
            ),
            (
                tool_names.ACTIONS_TOOL,
                paths,
                "role",
                ("observer", "project", "worker", "preparer"),
            ),
        )
        for tool, request, tag_field, expected_tags in cases:
            with self.subTest(tool=tool, tag_field=tag_field, supplied_tag=request.get(tag_field)):
                record = _assert_clean_rejection(self, tool, {"request": request}, require_shape=False)
                message = str(record["message"])
                self.assertNotIn("Unexpected field(s) in request", message)
                self.assertNotIn("Missing required field(s) in request", message)
                self.assertNotIn("Minimal argument shape", message)
                self.assertIn(f"Valid request.{tag_field} values: {', '.join(expected_tags)}.", message)

    def test_transition_preparer_and_unrecognized_role_examples(self) -> None:
        paths = self.paths
        preparer_record = _assert_clean_rejection(
            self,
            tool_names.TRANSITION_TOOL,
            {
                "request": paths
                | {
                    "role": "preparer",
                    "receipt": {
                        "action_id": {"kind": "activate", "subject": "work-a"},
                        "subject_revision": "1",
                    },
                    "payload": {"brief_artifact_ref_id": 1},
                    "actor_task_id": "task-1",
                }
            },
            require_shape=True,
        )
        preparer_message = str(preparer_record["message"])
        shape = preparer_message.splitlines()[-1].partition(": ")[2]
        self.assertNotIn('"role":"project"', shape)
        self.assertNotIn('"actor_task_id"', shape)
        self.assertIn('"role":"preparer"', shape)
        self.assertIn('"lease_id"', shape)
        self.assertIn('"generation"', shape)

        for bad_role in ("observer", "bogus"):
            with self.subTest(role=bad_role):
                bad_record = _assert_clean_rejection(
                    self,
                    tool_names.TRANSITION_TOOL,
                    {
                        "request": paths
                        | {
                            "role": bad_role,
                            "receipt": {
                                "action_id": {"kind": "pause", "subject": "work-a-1"},
                                "subject_revision": "1",
                            },
                            "payload": {},
                        }
                    },
                    require_shape=False,
                )
                bad_message = str(bad_record["message"])
                self.assertNotIn("Minimal argument shape", bad_message)
                self.assertNotIn('"role":"project"', bad_message)
                self.assertIn("Valid request.role values: project, worker, preparer.", bad_message)

    def test_deep_nested_errors_omit_minimal_argument_shape(self) -> None:
        paths = self.paths
        cases: tuple[tuple[str, dict[str, contracts.JsonValue], str, tuple[str, ...]], ...] = (
            (
                tool_names.TRANSITION_TOOL,
                {
                    "request": paths
                    | {
                        "role": "project",
                        "receipt": {
                            "action_id": {"kind": "pause", "subject": "work-a-1"},
                            "subject_revision": "1",
                        },
                        "payload": {
                            "schema": "pinboard-pause-decisions/v2",
                            "reason": "Waiting on human.",
                            "decisions": [
                                {
                                    "decision_id": "input-policy",
                                    "question": "Approve the request contract?",
                                    "options": ["Approve", "Keep current"],
                                    "recommendation": "Approve",
                                    "unblocks": "Input handling",
                                    "deferral_cost": "Input work waits.",
                                    "stop_kind": "brief-or-contract-amendment",
                                    "conflicting_authorities": [],
                                }
                            ],
                        },
                        "actor_task_id": "task-1",
                        "actor_host_id": "Mac",
                    }
                },
                "conflicting_authorities",
                ("Minimal argument shape", "accept-checkpoint"),
            ),
            (
                tool_names.TRANSITION_TOOL,
                {
                    "request": paths
                    | {
                        "role": "project",
                        "receipt": {
                            "action_id": {"kind": "pause", "subject": "work-a-1"},
                            "subject_revision": "1",
                        },
                        "payload": {"reason": "Waiting on human."},
                        "actor_task_id": "task-1",
                        "actor_host_id": "Mac",
                    }
                },
                "unblocker",
                ("Minimal argument shape", "accept-checkpoint"),
            ),
            (
                tool_names.TRANSITION_TOOL,
                {
                    "request": paths
                    | {
                        "role": "project",
                        "receipt": {
                            "action_id": {"kind": "return-for-correction", "subject": "work-a-1"},
                            "subject_revision": "1",
                        },
                        "payload": {"reason": "Fix issue.", "unexpected_nested": True},
                        "actor_task_id": "task-1",
                        "actor_host_id": "Mac",
                    }
                },
                "unexpected_nested",
                ("Minimal argument shape", "accept-checkpoint"),
            ),
            (
                tool_names.BRIEF_PUBLISH_TOOL,
                paths
                | {
                    "brief": {
                        "schema": "pinboard-work-brief/v6",
                        "item_id": "work-a",
                        "attempt_id": "work-a-1",
                        "artifact_revision": 1,
                        "title": "Title",
                        "accepted_scope": {"revision": 1, "digest": "0" * 64},
                        "checkout_selection": "main",
                        "branch": "main",
                        "base_revision": "0" * 40,
                        "owner_task_id": "task-1",
                        "product_decision_and_provenance": "Provenance",
                        "outcome": "Outcome",
                        "supported_production_roots": ["src"],
                        "bootstrap": [],
                        "compatibility": [],
                        "edit_boundaries": [],
                        "scope": ["Scope"],
                        "exclusions": [],
                        "testing_strategy": "Tests",
                        "obligation_correspondence": [
                            {"obligation_id": "ob-1", "target": {"kind": "criterion", "number": 1}}
                        ],
                        "checkpoint": {"checkpoint_id": "delivery"},
                    }
                },
                "$.brief.checkpoint",
                ("Minimal argument shape", '"base_revision":"example"'),
            ),
            (
                tool_names.ATTEMPT_INSPECT_TOOL,
                paths
                | {
                    "attempt_id": "work-a-1",
                    "reconciliation": {"target_revision": "0" * 40},
                },
                "relation",
                ("Minimal argument shape", '"reconciliation":null'),
            ),
            (
                tool_names.PROPOSAL_CREATE_TOOL,
                paths
                | {
                    "proposal": proposal_input() | {"extra_nested": True},
                    "actor_task_id": "task-1",
                    "actor_host_id": "Mac",
                },
                "extra_nested",
                ("Minimal argument shape", '"base_revision":"example"'),
            ),
            (
                tool_names.OVERVIEW_TOOL,
                paths | {"max_items": 1, "continuation": {"after_position": 1, "work_root": paths["work_root"]}},
                "$.continuation",
                ("Minimal argument shape",),
            ),
            (
                tool_names.CONSOLIDATE_TOOL,
                {
                    "request": paths
                    | {
                        "operation": "preview",
                        "actor_task_id": "task-1",
                        "selection": {},
                    }
                },
                "$.request.selection",
                ("Minimal argument shape",),
            ),
        )
        for tool, arguments, expected_token, forbidden_tokens in cases:
            with self.subTest(tool=tool, expected_token=expected_token):
                record = _assert_clean_rejection(self, tool, arguments, require_shape=False)
                message = str(record["message"])
                self.assertIn(expected_token, message)
                for forbidden in forbidden_tokens:
                    self.assertNotIn(forbidden, message)

    def test_read_operations_lead_with_actual_error_before_guidance(self) -> None:
        paths = self.paths
        cases: tuple[tuple[str, dict[str, contracts.JsonValue], str, str, str], ...] = (
            (
                tool_names.ROOT_DISCOVERY_TOOL,
                {"project_root": "bad\x00root", "work_root": None},
                "Cannot discover Pinboard roots: ",
                "nonempty string without NUL characters",
                "Supply an existing Git checkout",
            ),
            (
                tool_names.ATTEMPT_INSPECT_TOOL,
                paths | {"attempt_id": "a/b", "reconciliation": None},
                "Cannot inspect attempt: ",
                "one path component without slashes",
                "Use reconciliation:null",
            ),
            (
                tool_names.ARTIFACT_VERIFY_TOOL,
                paths
                | {
                    "artifact_ref_id": 1,
                    "selector": "artifacts/example/1.txt",
                    "sha256": "not-a-digest",
                    "size_bytes": 1,
                },
                "Cannot verify artifact request: ",
                "64 lowercase hexadecimal characters",
                "Compare supplied project_root",
            ),
            (
                tool_names.BRIEF_LOOKUP_TOOL,
                paths | {"attempt_id": "a/b", "artifact_revision": 1},
                "Cannot look up brief for ",
                "one path component without slashes",
                "Correct the named input or root condition",
            ),
        )
        for tool, arguments, prefix, error_text, guidance_text in cases:
            with self.subTest(tool=tool):
                record = _assert_clean_rejection(self, tool, arguments, require_shape=False)
                message = str(record["message"])
                self.assertTrue(message.startswith(prefix), message)
                self.assertLess(message.index(error_text), message.index(guidance_text), message)
