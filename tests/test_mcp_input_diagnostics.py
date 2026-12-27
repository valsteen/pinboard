import unittest
from hashlib import sha256
from typing import override

import msgspec
from mcp_types import TextContent

from pinboard.domain import decision_models
from pinboard.mcp import contracts
from pinboard.mcp import server as mcp_server
from tests import test_mcp
from tests.native_support import native_tools
from tests.test_proposals import proposal as proposal_input


class McpInputDiagnosticsTest(unittest.TestCase):
    @override
    def setUp(self) -> None:
        temporary, self.project, roots = test_mcp.McpTransportTest()._project()
        self.addCleanup(temporary.cleanup)
        self.paths: dict[str, contracts.JsonValue] = {
            "project_root": str(self.project),
            "work_root": str(roots.work_root),
        }

    def test_advertised_argument_failures_name_the_correct_envelope_and_selected_leaf(self) -> None:
        paths = self.paths
        cases: list[tuple[str, dict[str, contracts.JsonValue], str | None, type[msgspec.Struct]]] = [
            (mcp_server.ITEM_DEFINITION_TOOL, paths | {"item_id": "work-a"}, None, contracts.ItemDefinitionEnvelope),
            (
                mcp_server.ITEM_DEFINITION_TOOL,
                {"request": paths | {"item_id": "work-a"}},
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
                None,
                contracts.OverviewRequest,
            ),
            (
                mcp_server.OVERVIEW_TOOL,
                paths | {"max_items": 1, "continuation": {"after_position": 1, "work_root": paths["work_root"]}},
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
        with native_tools() as native:
            for name, arguments, code, wire_type in cases:
                with self.subTest(tool=name, sdk_error=code is None):
                    reply = native.advertised_reply(name, arguments)
                    if code is None:
                        self.assertTrue(reply.is_error)
                        self.assertIsNone(reply.structured_content)
                        block = reply.content[0]
                        assert isinstance(block, TextContent)
                        message = block.text
                    else:
                        self.assertFalse(reply.is_error)
                        record = reply.structured_content
                        assert isinstance(record, dict)
                        self.assertEqual(code, record["code"])
                        self.assertEqual("correct-input", record["retry"])
                        self.assertEqual("unchanged", record["effect"])
                        self.assertIs(False, record["state_changed"])
                        self.assertEqual([], record["changed_surfaces"])
                        message = str(record["message"])
                    label, separator, example = message.splitlines()[-1].partition(": ")
                    self.assertTrue(separator and label.startswith("Minimal argument shape"))
                    shape = msgspec.json.decode(example, type=wire_type)
                    inner = arguments.get("request", arguments)
                    assert isinstance(inner, dict)
                    if isinstance(shape, contracts.ActionsEnvelope):
                        self.assertIn(f'"role":"{inner["role"]}"', example)
                        self.assertNotIn('"action_id":', example)
                        if isinstance(
                            shape.request, (contracts.WorkerActionsRequest, contracts.PreparerActionsRequest)
                        ):
                            self.assertEqual("lease-id", shape.request.lease_id)
                            self.assertEqual(1, shape.request.generation)
                    if "operation" in inner:
                        self.assertIn(f'"operation":"{inner["operation"]}"', example)
                    if isinstance(shape, contracts.ItemDefinitionEnvelope):
                        repaired = native.call_advertised_tool(
                            name, {"request": msgspec.to_builtins(shape.request) | paths | {"item_id": "work-a"}}
                        )
                        self.assertEqual("work-a", repaired["item_id"])
                    if isinstance(shape, contracts.OverviewRequest):
                        repaired = native.call_advertised_tool(name, msgspec.to_builtins(shape) | paths)
                        self.assertIn("items", repaired)

    def test_advertised_argument_examples_cover_every_canonical_operation(self) -> None:
        cases = (
            (
                mcp_server.ITEM_DEFINITION_TOOL,
                "ITEM_DEFINITION_REQUEST_INVALID",
                contracts.ItemDefinitionEnvelope,
                contracts.ItemDefinitionCurrentRequest,
            ),
            (
                mcp_server.ITEM_STATUS_TOOL,
                "ITEM_STATUS_INVALID",
                contracts.ItemStatusEnvelope,
                contracts.ItemStatusItemRequest,
            ),
            (
                mcp_server.BRIEF_REVIEW_TOOL,
                "BRIEF_REVIEW_REQUEST_INVALID",
                contracts.BriefReviewEnvelope,
                contracts.BriefReviewStatusRequest,
            ),
        )
        with native_tools() as native:
            for name, code, envelope, default in cases:
                envelope_info = msgspec.inspect.type_info(envelope)
                assert isinstance(envelope_info, msgspec.inspect.StructType)
                requests = next(field.type for field in envelope_info.fields if field.name == "request")
                assert isinstance(requests, msgspec.inspect.UnionType)
                cases_by_operation: list[tuple[dict[str, contracts.JsonValue], type[msgspec.Struct]]] = [
                    ({}, default),
                    ({"operation": "unknown-operation"}, default),
                ]
                for leaf in requests.types:
                    assert isinstance(leaf, msgspec.inspect.StructType)
                    assert leaf.tag_field == "operation" and isinstance(leaf.tag, str)
                    cases_by_operation.append(({"operation": leaf.tag}, leaf.cls))
                for request, expected_leaf in cases_by_operation:
                    with self.subTest(tool=name, request=request):
                        result = native.call_advertised_tool(name, {"request": request})
                        self.assertEqual(code, result["code"])
                        self.assertEqual("correct-input", result["retry"])
                        self.assertEqual("unchanged", result["effect"])
                        message = str(result["message"])
                        label, separator, example = message.splitlines()[-1].partition(": ")
                        self.assertTrue(separator and label.startswith("Minimal argument shape"))
                        shape = msgspec.json.decode(example, type=envelope)
                        self.assertIs(type(shape.request), expected_leaf)

    def test_advertised_regex_rejections_explain_the_named_field_without_changing_effects(self) -> None:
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
        )
        with native_tools() as native:
            for name, arguments, code, field, constraint in cases:
                with self.subTest(tool=name):
                    result = native.call_advertised_tool(name, arguments)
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

    def test_authority_status_with_invalid_subject_returns_typed_rejection(self) -> None:
        cases = (
            (mcp_server.PREPARATION_AUTHORITY_TOOL, "item_id"),
            (mcp_server.ATTEMPT_AUTHORITY_TOOL, "attempt_id"),
        )
        with native_tools() as native:
            for name, field in cases:
                with self.subTest(tool=name):
                    result = native.call_advertised_tool(
                        name, {"request": self.paths | {"operation": "status", field: "a/b"}}
                    )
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
        with native_tools() as native:
            root = native.call_advertised_tool(
                mcp_server.OVERVIEW_TOOL,
                paths | {"project_root": str(self.project / "missing"), "max_items": 1, "continuation": None},
            )
            self.assertEqual("OVERVIEW_INVALID", root["code"])
            self.assertNotIn("Minimal argument shape", str(root["message"]))
            file = native.call_advertised_tool(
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
