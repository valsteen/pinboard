"""The advertised field formats preserve current canonical request and result rules."""

import asyncio
import io
import re
import unittest
from collections.abc import Iterator
from dataclasses import replace
from typing import get_args
from unittest.mock import patch

import msgspec
from mcp_types import Tool

from pinboard.application import action_models, work_brief_models
from pinboard.domain import decision_models
from pinboard.mcp import contract_schemas, contracts, execution, server
from pinboard.mcp.contracts import JsonSchemaValue

type _NarrowCandidateObservationResult = contracts.CandidateObservationRejected


def pattern_pairs(
    raw: JsonSchemaValue, advertised: JsonSchemaValue
) -> Iterator[tuple[str, dict[str, JsonSchemaValue]]]:
    if isinstance(raw, dict) and isinstance(advertised, dict):
        if isinstance(pattern := raw.get("pattern"), str):
            yield pattern, advertised
        for key, child in raw.items():
            if key in advertised and key not in {"const", "enum", "default", "examples"}:
                yield from pattern_pairs(child, advertised[key])
    elif isinstance(raw, list) and isinstance(advertised, list):
        for before, after in zip(raw, advertised, strict=True):
            yield from pattern_pairs(before, after)


def advertised_matches(field: dict[str, JsonSchemaValue], value: str) -> bool:
    pattern = field["pattern"]
    assert isinstance(pattern, str)
    if re.search(pattern, value) is None:
        return False
    excluded = field.get("not")
    if excluded is not None:
        assert isinstance(excluded, dict)
        forbidden = excluded["pattern"]
        assert isinstance(forbidden, str)
        if re.search(forbidden, value) is not None:
            return False
    return True


RECORD_TEXT = "Lead sentence.\n\nProblem:\n- `views` drops a line.\n1. Indent it.\n\nReferences: review.md"
RECORD_TEXT_VALUES = (RECORD_TEXT, "x", "  surrounding whitespace  ", "carriage\rreturn", "a\n")


def advertised_tools() -> dict[str, Tool]:
    executor = execution.BoundedExecutor(worker_count=1, unfinished_limit=1)
    try:
        created = server.create_server(executor, execution.Diagnostics(io.StringIO(), event_limit=4, line_limit=256))
        return {tool.name: tool for tool in asyncio.run(created.list_tools())}
    finally:
        executor.shutdown()


def schema_field(schema: dict[str, JsonSchemaValue], definition: str, field: str) -> dict[str, JsonSchemaValue]:
    definitions = schema["$defs"]
    assert isinstance(definitions, dict)
    record = definitions[definition]
    assert isinstance(record, dict)
    properties = record["properties"]
    assert isinstance(properties, dict)
    value = properties[field]
    assert isinstance(value, dict)
    return value


def inline_records(schema: JsonSchemaValue, title: str) -> Iterator[dict[str, JsonSchemaValue]]:
    if isinstance(schema, dict):
        if schema.get("title") == title:
            yield schema
        for key, child in schema.items():
            if key not in {"const", "enum", "default", "examples"}:
                yield from inline_records(child, title)
    elif isinstance(schema, list):
        for child in schema:
            yield from inline_records(child, title)


def advertised_object_schemas(value: JsonSchemaValue) -> Iterator[str]:
    if isinstance(value, dict):
        props = value.get("properties")
        schema_prop = props.get("schema") if isinstance(props, dict) else None
        if isinstance(schema_prop, dict):
            enum = schema_prop.get("enum")
            if isinstance(enum, list):
                yield from (item for item in enum if isinstance(item, str))
            const = schema_prop.get("const")
            if isinstance(const, str):
                yield const
        for key, child in value.items():
            if key not in {"const", "enum", "default", "examples"}:
                yield from advertised_object_schemas(child)
    elif isinstance(value, list):
        for child in value:
            yield from advertised_object_schemas(child)


def accepts_record_text(field: dict[str, JsonSchemaValue]) -> bool:
    """Decide JSON Schema acceptance of every record-text value for a field without a pattern."""

    minimum = field.get("minLength")
    return (
        set(field) == {"type", "minLength"}
        and field["type"] == "string"
        and isinstance(minimum, int)
        and all(len(value) >= minimum for value in RECORD_TEXT_VALUES)
        and minimum == 1
    )


class McpSchemaProjectionTest(unittest.TestCase):
    def test_record_text_fields_advertise_line_breaks_and_other_fields_stay_single_line(self) -> None:
        tools = advertised_tools()
        transition = tools[server.TRANSITION_TOOL].input_schema
        dispatch = tools[server.DISPATCH_TOOL].input_schema
        close = tools[server.CLOSE_TOOL].input_schema
        close_outcome = schema_field(close, "CloseInputPayload", "outcome")
        close_outcome_definition = close_outcome["$ref"]
        assert isinstance(close_outcome_definition, str)
        definitions = close["$defs"]
        assert isinstance(definitions, dict)
        outcome_schema = definitions[close_outcome_definition.rsplit("/", 1)[-1]]
        assert isinstance(outcome_schema, dict)
        self.assertEqual(["done", "superseded"], outcome_schema["enum"])
        for schema, definition, field in (
            (transition, "ReturnForCorrectionInputPayload", "reason"),
            (transition, "PlainPauseInputPayload", "reason"),
            (transition, "AcceptCheckpointInputPayload", "evidence"),
            (transition, "AcceptReviewAndContinueInputPayload", "evidence"),
            (transition, "ReviseItemInputPayload", "reason"),
        ):
            with self.subTest(definition=definition, field=field):
                self.assertTrue(accepts_record_text(schema_field(schema, definition, field)))
        for review in ("CorrectionSourceReviewInput", "ReusedCoverageCorrectionReview", "LocalCorrectionSourceReview"):
            with self.subTest(review=review):
                records = tuple(inline_records(dispatch, review))
                self.assertTrue(records)
                for record in records:
                    properties = record["properties"]
                    assert isinstance(properties, dict)
                    correction = properties["correction_input"]
                    assert isinstance(correction, dict)
                    fields = correction["properties"]
                    assert isinstance(fields, dict)
                    reason = fields["reason"]
                    assert isinstance(reason, dict)
                    self.assertTrue(accepts_record_text(reason))
        for schema, definition, field in (
            (transition, "RejectProposalInputPayload", "reason"),
            (transition, "HumanDecisionPayload", "question"),
            (transition, "OutsideConditionPayload", "condition"),
            (transition, "EvidenceInputPayload", "evidence"),
            (transition, "AcceptCheckpointInputPayload", "candidate"),
            (close, "CloseInputPayload", "reason"),
            (close, "CloseInputPayload", "human_decision"),
        ):
            with self.subTest(definition=definition, field=field):
                single_line = schema_field(schema, definition, field)
                if isinstance(reference := single_line.get("$ref"), str):
                    definitions = schema["$defs"]
                    assert isinstance(definitions, dict)
                    field_schema = definitions[reference.removeprefix("#/$defs/")]
                    assert isinstance(field_schema, dict)
                    single_line = field_schema
                self.assertTrue(advertised_matches(single_line, "one line"))
                self.assertFalse(advertised_matches(single_line, RECORD_TEXT))
                self.assertFalse(advertised_matches(single_line, "a\n"))
        for leaf, payload in (
            ("pause", "PlainPauseInputPayload"),
            ("return-for-correction", "ReturnForCorrectionInputPayload"),
            ("reject-proposal", "RejectProposalInputPayload"),
        ):
            with self.subTest(leaf=leaf):
                request = schema_field(
                    transition, f"ProjectTransitionRequest_typing.Literal__{leaf}____{payload}_", "payload"
                )
                self.assertEqual({"$ref": f"#/$defs/{payload}"}, request)

    def test_dispatch_inlines_the_complete_strict_contract_without_losing_metadata(self) -> None:
        canonical = contract_schemas.schema_for(contracts.DispatchRequest)
        contract_schemas.project_regex_patterns(canonical)
        advertised = advertised_tools()[server.DISPATCH_TOOL].input_schema
        definitions = canonical["$defs"]
        assert isinstance(definitions, dict)

        def compare(expected: JsonSchemaValue, actual: JsonSchemaValue) -> None:
            if isinstance(expected, dict):
                assert isinstance(actual, dict)
                if "$ref" in expected:
                    reference = expected["$ref"]
                    assert isinstance(reference, str)
                    self.assertEqual({"$ref"}, set(expected))
                    compare(definitions[reference.removeprefix("#/$defs/")], actual)
                else:
                    keys = set(expected) - {"$defs", "discriminator"}
                    self.assertEqual(keys, set(actual))
                    for key in keys:
                        compare(expected[key], actual[key])
            elif isinstance(expected, list):
                assert isinstance(actual, list)
                self.assertEqual(len(expected), len(actual))
                for first, second in zip(expected, actual, strict=True):
                    compare(first, second)
            else:
                self.assertEqual(expected, actual)

        compare(canonical, advertised)

    def test_actions_payload_schemas_accept_record_text_only_for_record_fields(self) -> None:
        for kind, definition, field in (
            (decision_models.ActionKind.PAUSE, "PlainPauseInputPayload", "reason"),
            (decision_models.ActionKind.PAUSE, "PauseDecisionsV2Input", "reason"),
            (decision_models.ActionKind.PAUSE, "PauseDecisionsV3Input", "reason"),
            (decision_models.ActionKind.RETURN_FOR_CORRECTION, "ReturnForCorrectionInputPayload", "reason"),
            (decision_models.ActionKind.ACCEPT_CHECKPOINT, "AcceptCheckpointInputPayload", "evidence"),
            (decision_models.ActionKind.ACCEPT_REVIEW_AND_CONTINUE, "AcceptReviewAndContinueInputPayload", "evidence"),
            (decision_models.ActionKind.REVISE_ITEM, "ReviseItemInputPayload", "reason"),
        ):
            with self.subTest(kind=kind):
                schema = action_models.action_payload_schema(kind)
                assert schema is not None
                self.assertTrue(accepts_record_text(schema_field(schema, definition, field)))
        for kind, definition, field in (
            (decision_models.ActionKind.REJECT_PROPOSAL, "RejectProposalInputPayload", "reason"),
            (decision_models.ActionKind.BLOCK, "HumanDecisionPayload", "question"),
            (decision_models.ActionKind.BLOCK_ITEM, "OutsideConditionPayload", "condition"),
            (decision_models.ActionKind.PAUSE, "OutsideConditionPayload", "condition"),
        ):
            with self.subTest(kind=kind):
                schema = action_models.action_payload_schema(kind)
                assert schema is not None
                pattern = schema_field(schema, definition, field)["pattern"]
                assert isinstance(pattern, str)
                self.assertIsNotNone(re.search(pattern, "one line"))
                self.assertIsNone(re.search(pattern, RECORD_TEXT))

    def test_all_registered_field_patterns_preserve_representative_values(self) -> None:
        executor = execution.BoundedExecutor(worker_count=1, unfinished_limit=1)
        self.addCleanup(executor.shutdown)
        diagnostics = execution.Diagnostics(io.StringIO(), event_limit=4, line_limit=256)

        def retain_canonical(_schema: dict[str, JsonSchemaValue]) -> None:
            return None

        with patch.object(contract_schemas, "project_regex_patterns", side_effect=retain_canonical):
            raw_server = server.create_server(executor, diagnostics)
        advertised_server = server.create_server(executor, diagnostics)

        async def tools() -> tuple[list[Tool], list[Tool]]:
            return await raw_server.list_tools(), await advertised_server.list_tools()

        raw_tools, advertised_tools = asyncio.run(tools())
        self.assertEqual({tool.name for tool in raw_tools}, {tool.name for tool in advertised_tools})
        samples = (
            "",
            ".",
            "..",
            "...",
            ". a",
            ".. a",
            ". ",
            ".. ",
            ".a.",
            "a",
            "a-b",
            "a_b",
            "a/b",
            "a\\b",
            " a",
            "a ",
            "a\tb",
            "a\n",
            "a\r",
            "a\r\n",
            "a\x00",
            "a|b",
            "0" * 40,
            "0" * 64,
            "0" * 65,
            "working-tree-state-sha256:" + "a" * 64,
            "é",
            "a\u2028",
            "\u0085a",
            "a\u0085",
            "\ufeffa",
            "a\ufeff",
        )
        seen: set[str] = set()
        for raw_tool, advertised_tool in zip(raw_tools, advertised_tools, strict=True):
            self.assertEqual(raw_tool.name, advertised_tool.name)
            for original, projected in (
                (raw_tool.input_schema, advertised_tool.input_schema),
                (raw_tool.output_schema, advertised_tool.output_schema),
            ):
                assert projected is not None
                for canonical, field in pattern_pairs(original, projected):
                    seen.add(canonical)
                    portable = field["pattern"]
                    assert isinstance(portable, str)
                    self.assertFalse(any(marker in portable for marker in (r"\A", r"\z", "(?=", "(?!", "(?<=", "(?<!")))
                    for sample in samples:
                        with self.subTest(tool=raw_tool.name, canonical=canonical, sample=sample):
                            self.assertEqual(
                                re.search(canonical, sample) is not None, advertised_matches(field, sample)
                            )
        self.assertTrue(seen)

    def test_boundary_schemas_are_cached_per_process_isolated_per_server_and_sensitive_to_overrides(self) -> None:
        executor = execution.BoundedExecutor(worker_count=1, unfinished_limit=1)
        self.addCleanup(executor.shutdown)
        diagnostics = execution.Diagnostics(io.StringIO(), event_limit=4, line_limit=256)

        first_order_schema = contract_schemas.schema_for(contracts.OrderEnvelope)
        first_order_schema["title"] = "mutated"
        self.assertNotEqual("mutated", contract_schemas.schema_for(contracts.OrderEnvelope).get("title"))

        first_dispatch_schema = contract_schemas.dispatch_request_schema(contracts.DispatchRequest)
        first_dispatch_schema["title"] = "mutated"
        self.assertNotEqual("mutated", contract_schemas.dispatch_request_schema(contracts.DispatchRequest).get("title"))

        first_transition_schema = contract_schemas.transition_request_schema()
        first_transition_schema["additionalProperties"] = True
        self.assertIs(False, contract_schemas.transition_request_schema()["additionalProperties"])

        first_result_schema = contract_schemas.typed_result_schema(contracts.OrderResult)
        first_result_schema["type"] = "array"
        self.assertEqual("object", contract_schemas.typed_result_schema(contracts.OrderResult)["type"])

        first_server = server.create_server(executor, diagnostics)
        with (
            patch.object(msgspec.json, "schema", side_effect=AssertionError("recomputed request schema")),
            patch.object(msgspec.json, "schema_components", side_effect=AssertionError("recomputed union schema")),
            patch.object(
                contract_schemas, "_portable_pattern", side_effect=AssertionError("reprojected cached schema")
            ),
        ):
            second_server = server.create_server(executor, diagnostics)

        first_tool = first_server._tool_manager.get_tool(server.ORDER_TOOL)
        second_tool = second_server._tool_manager.get_tool(server.ORDER_TOOL)
        assert first_tool is not None and second_tool is not None
        assert first_tool.fn_metadata.output_schema is not None
        assert second_tool.fn_metadata.output_schema is not None
        first_tool.parameters["title"] = "mutated-input"
        first_defs = first_tool.fn_metadata.output_schema["$defs"]
        assert isinstance(first_defs, dict)
        first_defs.clear()
        self.assertNotEqual("mutated-input", second_tool.parameters.get("title"))
        second_defs = second_tool.fn_metadata.output_schema["$defs"]
        assert isinstance(second_defs, dict)
        self.assertIn("OrderCommitted", second_defs)

        with patch.object(
            server,
            "CANDIDATE_OBSERVE",
            replace(server.CANDIDATE_OBSERVE, results=_NarrowCandidateObservationResult),
        ):
            narrow_server = server.create_server(executor, diagnostics)
        restored_server = server.create_server(executor, diagnostics)

        narrow_tool = narrow_server._tool_manager.get_tool(server.CANDIDATE_OBSERVE_TOOL)
        restored_tool = restored_server._tool_manager.get_tool(server.CANDIDATE_OBSERVE_TOOL)
        assert narrow_tool is not None and narrow_tool.fn_metadata.output_schema is not None
        assert restored_tool is not None and restored_tool.fn_metadata.output_schema is not None
        narrow_defs = narrow_tool.fn_metadata.output_schema["$defs"]
        restored_defs = restored_tool.fn_metadata.output_schema["$defs"]
        assert isinstance(narrow_defs, dict) and isinstance(restored_defs, dict)
        self.assertNotIn("CandidateObserved", narrow_defs)
        self.assertIn("CandidateObserved", restored_defs)

    def _assert_portable_patterns(self, schema: JsonSchemaValue) -> None:
        patterns = tuple(advertised_patterns(schema))
        self.assertTrue(patterns)
        for pattern in patterns:
            with self.subTest(pattern=pattern):
                self.assertFalse(any(marker in pattern for marker in (r"\A", r"\z", "(?=", "(?!", "(?<=", "(?<!")))
                self.assertIsNone(REGEX_UNICODE_ESCAPE.search(pattern))

    def test_delta_review_payload_schema_is_projected_cached_isolated_and_pinned(self) -> None:
        def retain_canonical(_schema: dict[str, JsonSchemaValue]) -> None:
            return None

        contract_schemas._cached_delta_review_payload_schema.cache_clear()
        try:
            with patch.object(contract_schemas, "project_regex_patterns", side_effect=retain_canonical):
                projected = contract_schemas.delta_review_payload_schema()
        finally:
            contract_schemas._cached_delta_review_payload_schema.cache_clear()

        self._assert_portable_patterns(projected)
        projected["title"] = "mutated"
        fresh = contract_schemas.delta_review_payload_schema()
        self.assertEqual("WorkBriefDeltaReview", fresh.get("title"))

        result_schema = contract_schemas.typed_result_schema(contracts.BriefReviewResult)
        pinned = schema_field(result_schema, "DeltaBriefReviewScope", "payload_schema")
        self.assertEqual({"const": fresh}, pinned)

    def test_file_only_review_payload_schemas_are_discoverable_and_dispatch_fits_budget(self) -> None:
        tools = advertised_tools()
        dispatch_tool = tools[server.DISPATCH_TOOL]
        brief_review_tool = tools[server.BRIEF_REVIEW_TOOL]
        self.assertLessEqual(len(msgspec.json.encode(dispatch_tool.input_schema)), 65_536)
        assert dispatch_tool.description is not None and brief_review_tool.description is not None
        for description in (brief_review_tool.description, dispatch_tool.description):
            self.assertIn("review_scope.payload_schema", description)
            self.assertIn("pinboard-work-brief-review/v4", description)

        input_advertised = {name for tool in tools.values() for name in advertised_object_schemas(tool.input_schema)}
        brief_review_output = brief_review_tool.output_schema
        assert brief_review_output is not None
        directed_payload_schemas: dict[str, dict[str, JsonSchemaValue]] = {}
        for scope_name in ("FullBriefReviewScope", "DeltaBriefReviewScope"):
            review_schema_prop = schema_field(brief_review_output, scope_name, "review_schema")
            schema_names = review_schema_prop["enum"]
            assert isinstance(schema_names, list)
            for schema_name in schema_names:
                assert isinstance(schema_name, str)
                if schema_name in input_advertised:
                    continue
                payload_const = schema_field(brief_review_output, scope_name, "payload_schema").get("const")
                self.assertIsInstance(payload_const, dict)
                assert isinstance(payload_const, dict)
                self.assertIn(schema_name, set(advertised_object_schemas(payload_const)))
                self._assert_portable_patterns(payload_const)
                directed_payload_schemas[schema_name] = payload_const

        self.assertIn("pinboard-work-brief-review/v4", directed_payload_schemas)
        for member in get_args(work_brief_models.ReadyWorkBriefReview.__value__):
            member_schemas = set(advertised_object_schemas(contract_schemas.schema_for(member)))
            self.assertTrue(member_schemas)
            self.assertTrue(member_schemas <= input_advertised | set(directed_payload_schemas))


REGEX_UNICODE_ESCAPE = re.compile(r"(?<!\\)(?:\\\\)*\\[uU]")


def advertised_patterns(value: JsonSchemaValue) -> Iterator[str]:
    if isinstance(value, dict):
        if isinstance(pattern := value.get("pattern"), str):
            yield pattern
        for key, child in value.items():
            if key not in {"const", "enum", "default", "examples"}:
                yield from advertised_patterns(child)
    elif isinstance(value, list):
        for child in value:
            yield from advertised_patterns(child)


def unescape_unicode(pattern: str) -> str:
    return re.sub(r"\\u([0-9a-fA-F]{4})", lambda match: chr(int(match[1], 16)), pattern)


class PortableSchemaPatternTest(unittest.TestCase):
    """RE2-compiling MCP clients such as Antigravity reject a \\u escape and refuse every Pinboard tool."""

    def test_no_advertised_pattern_contains_a_unicode_regex_escape(self) -> None:
        tools = advertised_tools()
        self.assertTrue(tools)
        checked = 0
        for tool in tools.values():
            for schema in (tool.input_schema, tool.output_schema):
                assert schema is not None
                for pattern in advertised_patterns(schema):
                    checked += 1
                    with self.subTest(tool=tool.name, pattern=pattern):
                        self.assertIsNone(REGEX_UNICODE_ESCAPE.search(pattern))
        self.assertGreater(checked, 0)
        self.assertIsNotNone(REGEX_UNICODE_ESCAPE.search(r"[\u2028]"))
        self.assertIsNone(REGEX_UNICODE_ESCAPE.search(r"[\\u]"))

    def test_changed_patterns_equal_their_former_escaped_text_with_literal_characters(self) -> None:
        component = r"[^./\\\x00-\x1f\x7f\u2028\u2029*?\[\]]|\.[^./\\\x00-\x1f\x7f\u2028\u2029*?\[\]]"
        name = rf"(?:{component}|\.\.[^/\\\x00-\x1f\x7f\u2028\u2029*?\[\]])[^/\\\x00-\x1f\x7f\u2028\u2029*?\[\]]*"
        space = r"\u0009-\u000d\u001c-\u0020\u0085\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000"
        trimmed = (
            rf"^(?:[^.{space}/\r\n\x00](?:[^/\r\n\x00]*[^{space}/\r\n\x00])?"
            rf"|\.(?:[^.{space}/\r\n\x00]|[^./\r\n\x00][^/\r\n\x00]*[^{space}/\r\n\x00]"
            rf"|\.[^/\r\n\x00]*[^{space}/\r\n\x00]))$"
        )
        task_id = schema_field(
            advertised_tools()[server.ATTEMPT_AUTHORITY_TOOL].input_schema, "AttemptAuthorityAcquireRequest", "task_id"
        )
        excluded = task_id["not"]
        assert isinstance(excluded, dict)
        for current, former in (
            (
                action_models.CanonicalRepoRelativeFile.__value__.__metadata__[0].pattern,
                rf"\A{name}(?:/{name})*\z",
            ),
            (
                action_models.IntegrationTarget.__value__.__metadata__[0].pattern,
                r"\A[^\r\n\x00\u2028\u2029-][^\r\n\x00\u2028\u2029]*\z",
            ),
            (task_id["pattern"], trimmed),
            (excluded["pattern"], r"[\r\n\u2028\u2029]$"),
        ):
            with self.subTest(former=former):
                self.assertIn(r"\u", former)
                self.assertEqual(unescape_unicode(former), current)
