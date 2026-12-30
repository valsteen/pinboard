"""Render caller repair details at MCP input boundaries from declared request contracts."""

from collections.abc import Mapping
from dataclasses import dataclass
from functools import cache
from typing import TypeForm

import msgspec

from pinboard.application import (
    action_models,
    brief_source_models,
    consolidation_models,
    dispatch_models,
    work_brief_models,
)
from pinboard.domain import decision_models
from pinboard.domain.identifiers import RUNTIME_IDENTITY_PATTERN
from pinboard.mcp import (
    consolidation_contracts,
    contracts,
    design_note_contracts,
    initiative_contracts,
    query_contracts,
    tool_names,
)
from pinboard.mcp.contracts import JsonValue

_REGEX_ERROR_PREFIX = "Expected `str` matching regex "


def _pattern(field_type: TypeForm[str]) -> str:
    field = msgspec.inspect.type_info(field_type)
    assert isinstance(field, msgspec.inspect.StrType) and field.pattern is not None
    return field.pattern


_PATTERN_DESCRIPTIONS = {
    repr(pattern): description
    for pattern, description in {
        r"\A[^\x00]+\z": "Use a nonempty string without NUL characters",
        r"\A[^\x00\r\n]+\z": "Use nonempty text without NUL, carriage return, or newline characters",
        r"\A(?!\.{1,2}\z)[^/\r\n\x00]+\z": (
            "Use one path component without slashes, line breaks, or NUL characters, other than . or .."
        ),
        RUNTIME_IDENTITY_PATTERN: (
            "Use a runtime-issued ID without slashes, line breaks, NUL characters, or edge whitespace, other than . or .."
        ),
        r"\A[a-z0-9]+(?:-[a-z0-9]+)*\z": "Use lowercase ASCII letters or digits, with single hyphens between groups",
        r"\A[a-z0-9][a-z0-9-]*\z": "Start with a lowercase ASCII letter or digit and use only those characters or hyphens",
        r"\A[a-z0-9_]+\z": "Use lowercase ASCII letters, digits, or underscores",
        r"\A[^\n]+\z": "Use a nonempty line of text without a newline",
        r"\A[^\r\n]+\z": "Use a nonempty line of text without a carriage return or newline",
        r"\A\S(?:[^\n]*\S)?\z": "Use a nonempty line of text without leading or trailing whitespace",
        r"\A\S(?:[^\r\n]*\S)?\z": "Use a nonempty line of text without leading or trailing whitespace",
        r"\A[^\s|\n](?:[^|\n]*[^\s|\n])?\z": "Use a nonempty line without vertical bars or leading or trailing whitespace",
        r"\A[0-9a-f]{64}\z": "Use exactly 64 lowercase hexadecimal characters",
        r"\A(?:[0-9a-f]{40}|[0-9a-f]{64})\z": "Use a full Git commit ID of 40 or 64 lowercase hexadecimal characters",
        r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$": "Use a full Git commit ID of 40 or 64 lowercase hexadecimal characters",
        r"\A[1-9][0-9]{0,18}\z": "Use a decimal string of 1 to 19 digits with no leading zero",
        r"\Aworking-tree-sha256:[0-9a-f]{64}\z": "Use working-tree-sha256: followed by 64 lowercase hexadecimal characters",
        r"\Aworking-tree-state-sha256:[0-9a-f]{64}\z": (
            "Use working-tree-state-sha256: followed by 64 lowercase hexadecimal characters"
        ),
        _pattern(action_models.IntegrationTarget): "Use a one-line Git ref or full commit ID without a leading hyphen",
        _pattern(action_models.CanonicalRepoRelativeFile): (
            "Use a repository-relative file path without . or .. components, wildcards, backslashes, or control characters"
        ),
    }.items()
}

_HEX64_PATTERN = r"\A[0-9a-f]{64}\z"
_HEX40_OR_64_PATTERNS = frozenset((r"\A(?:[0-9a-f]{40}|[0-9a-f]{64})\z", r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$"))
_DECIMAL_STRING_PATTERN = r"\A[1-9][0-9]{0,18}\z"
_WORKING_TREE_SHA256_PATTERN = r"\Aworking-tree-sha256:[0-9a-f]{64}\z"
_WORKING_TREE_STATE_SHA256_PATTERN = r"\Aworking-tree-state-sha256:[0-9a-f]{64}\z"
_REPO_RELATIVE_FILE_PATTERN = _pattern(action_models.CanonicalRepoRelativeFile)
_INTEGRATION_TARGET_PATTERN = _pattern(action_models.IntegrationTarget)

_FIELD_NAME_EXAMPLES: dict[str, str] = {
    "project_root": "/project",
    "work_root": "/project/.pinboard",
    "checkout": "/project",
    "item_id": "item-id",
    "source_item": "source-item",
    "replacement_item": "replacement-item",
    "initiative_id": "initiative-id",
    "proposal_id": "proposal-id",
    "attempt_id": "item-1",
    "branch": "branch-name",
    "target": "main",
    "lease_id": "lease-id",
    "actor_task_id": "task-id",
    "actor_host_id": "local",
    "reviewer_task_id": "reviewer-task",
    "prepared_by_task_id": "task-id",
    "human_task_id": "human-task",
    "task_id": "task-id",
    "host_id": "local",
    "owner_task_id": "task-id",
    "checkpoint": "delivery",
    "checkpoint_id": "delivery",
    "selector": "artifacts/example/1.txt",
    "destination": "/path/to/output.json",
    "path": "/path/to/file.json",
    "brief_path": "/path/to/brief.json",
    "note_path": "/path/to/note.json",
    "review_path": "/path/to/review.json",
    "brief_review_path": "/path/to/brief-review.json",
    "round_path": "/path/to/round.json",
    "date": "2026-01-01",
    "created_at": "2026-01-01T00:00:00Z",
    "local_ref": "HEAD",
}

_REQUEST_CONTRACTS: dict[str, type[msgspec.Struct]] = {
    tool_names.ACTIONS_TOOL: contracts.ActionsEnvelope,
    tool_names.ARTIFACT_VERIFY_TOOL: contracts.ArtifactVerifyRequest,
    tool_names.ATTEMPT_AUTHORITY_TOOL: contracts.AttemptAuthorityEnvelope,
    tool_names.ATTEMPT_INSPECT_TOOL: contracts.AttemptInspectRequest,
    tool_names.BRIEF_CONTRACT_TOOL: contracts.BriefContractEnvelope,
    tool_names.BRIEF_DRAFT_EXPORT_TOOL: contracts.BriefDraftExportEnvelope,
    tool_names.BRIEF_LOOKUP_TOOL: contracts.BriefLookupRequest,
    tool_names.BRIEF_PUBLISH_TOOL: contracts.BriefPublishRequest,
    tool_names.BRIEF_PUBLISH_FILE_TOOL: contracts.BriefPublishFileRequest,
    tool_names.BRIEF_REVIEW_TOOL: contracts.BriefReviewEnvelope,
    tool_names.BRIEF_SOURCE_PLAN_OUTPUT_TOOL: contracts.BriefSourcePlanOutputEnvelope,
    tool_names.BRIEF_SOURCES_TOOL: contracts.BriefSourcesEnvelope,
    tool_names.CANCEL_TOOL: contracts.CancellationEnvelope,
    tool_names.CANDIDATE_OBSERVE_TOOL: contracts.CandidateObserveRequest,
    tool_names.CANDIDATE_RESTORE_TOOL: contracts.CandidateRestoreRequest,
    tool_names.CLOSE_TOOL: contracts.CloseRequest,
    tool_names.CONSOLIDATE_TOOL: consolidation_contracts.Envelope,
    tool_names.CORRECTION_CONTEXT_TOOL: contracts.CorrectionContextRequest,
    tool_names.DESIGN_NOTE_TOOL: design_note_contracts.Envelope,
    tool_names.DISPATCH_TOOL: contracts.DispatchRequest,
    tool_names.EVIDENCE_READ_TOOL: contracts.EvidenceReadEnvelope,
    tool_names.FIXTURE_REVIEW_TOOL: contracts.FixtureReviewEnvelope,
    tool_names.INITIATIVE_TOOL: initiative_contracts.Envelope,
    tool_names.ITEM_DEFINITION_TOOL: contracts.ItemDefinitionEnvelope,
    tool_names.ITEM_STATUS_TOOL: contracts.ItemStatusEnvelope,
    tool_names.OBLIGATION_COVERAGE_TOOL: contracts.ObligationCoverageEnvelope,
    tool_names.ORDER_TOOL: contracts.OrderEnvelope,
    tool_names.OVERVIEW_TOOL: contracts.OverviewRequest,
    tool_names.PARALLEL_PREVIEW_TOOL: contracts.ParallelPreviewEnvelope,
    tool_names.PR_REVIEW_TOOL: contracts.PrReviewEnvelope,
    tool_names.PREPARATION_AUTHORITY_TOOL: contracts.PreparationAuthorityEnvelope,
    tool_names.PROPOSAL_CREATE_TOOL: contracts.ProposalCreateRequest,
    tool_names.QUERY_TOOL: query_contracts.QueryEnvelope,
    tool_names.RETURN_CONTEXT_TOOL: contracts.ReturnContextRequest,
    tool_names.REVIEW_JOB_TOOL: contracts.ReviewJobRequest,
    tool_names.ROOT_DISCOVERY_TOOL: contracts.RootDiscoveryRequest,
}


def describe_input_error(error: Exception) -> str:
    """Keep the original field path while replacing msgspec's escaped pattern."""
    message = str(error)
    if not isinstance(error, msgspec.ValidationError) or not message.startswith(_REGEX_ERROR_PREFIX):
        return message
    pattern, location, field = message.removeprefix(_REGEX_ERROR_PREFIX).partition(" - at ")
    constraint = _PATTERN_DESCRIPTIONS.get(pattern, "Use the field format shown in the tool's input schema")
    return f"{constraint}{location}{field}"


def _selected_request_type(tool: str, arguments: Mapping[str, JsonValue]) -> type[msgspec.Struct] | None:
    if tool == tool_names.TRANSITION_TOOL:
        return None
    inner = arguments.get("request")
    if tool == tool_names.ACTIONS_TOOL and isinstance(inner, dict) and "subject" in inner:
        return contracts.SubjectActionsEnvelope
    if tool == tool_names.ORDER_TOOL and isinstance(inner, dict):
        order = inner.get("order")
        if isinstance(order, dict) and order.get("schema") == "pinboard-live-order-place/v1":
            return contracts.PlaceOrderEnvelope
    if tool == tool_names.BRIEF_PUBLISH_TOOL:
        brief = arguments.get("brief")
        if isinstance(brief, dict) and brief.get("schema") == "pinboard-small-work-brief/v1":
            return contracts.SmallBriefPublishRequest
    return _REQUEST_CONTRACTS.get(tool)


def _example_string(field_name: str, info: msgspec.inspect.StrType) -> str:
    pattern = info.pattern
    if pattern == _HEX64_PATTERN:
        return "0" * 64
    if pattern in _HEX40_OR_64_PATTERNS:
        return "0" * 40
    if pattern == _DECIMAL_STRING_PATTERN:
        return "1"
    if pattern == _WORKING_TREE_SHA256_PATTERN:
        return "working-tree-sha256:" + "0" * 64
    if pattern == _WORKING_TREE_STATE_SHA256_PATTERN:
        return "working-tree-state-sha256:" + "0" * 64
    if pattern == _REPO_RELATIVE_FILE_PATTERN:
        return "path/to/file.py"
    if pattern == _INTEGRATION_TARGET_PATTERN:
        return "main"
    hint = _FIELD_NAME_EXAMPLES.get(field_name)
    if hint is not None and (info.min_length is None or len(hint) >= info.min_length):
        return hint
    value = "example"
    if info.min_length is not None and len(value) < info.min_length:
        value = "a" * info.min_length
    if info.max_length is not None and len(value) > info.max_length:
        value = value[: info.max_length]
    return value


def _example_int(info: msgspec.inspect.IntType) -> int:
    value = 1
    if info.ge is not None and value < info.ge:
        value = info.ge
    if info.gt is not None and value <= info.gt:
        value = info.gt + 1
    if info.le is not None and value > info.le:
        value = info.le
    if info.lt is not None and value >= info.lt:
        value = info.lt - 1
    return value


def _example_float(info: msgspec.inspect.FloatType) -> float:
    value = 1.0
    if info.ge is not None and value < info.ge:
        value = float(info.ge)
    if info.gt is not None and value <= info.gt:
        value = float(info.gt) + 1.0
    if info.le is not None and value > info.le:
        value = float(info.le)
    if info.lt is not None and value >= info.lt:
        value = float(info.lt) - 1.0
    return value


_TRANSITION_ROLES = ("project", "worker", "preparer")


def _union_tag_choices(union: msgspec.inspect.UnionType) -> tuple[str, tuple[str, ...]] | None:
    tag_field: str | None = None
    tags: list[str] = []
    for member in union.types:
        if (
            not isinstance(member, msgspec.inspect.StructType)
            or member.tag_field is None
            or not isinstance(member.tag, str)
        ):
            return None
        if tag_field is None:
            tag_field = member.tag_field
        elif tag_field != member.tag_field:
            return None
        if member.tag not in tags:
            tags.append(member.tag)
    if tag_field is None or not tags:
        return None
    return tag_field, tuple(tags)


def _request_union_info(
    info: msgspec.inspect.StructType | None,
) -> tuple[msgspec.inspect.UnionType, str, tuple[str, ...]] | None:
    if info is None or len(info.fields) != 1 or info.fields[0].encode_name != "request":
        return None
    field_type = info.fields[0].type
    if not isinstance(field_type, msgspec.inspect.UnionType):
        return None
    choices = _union_tag_choices(field_type)
    if choices is None:
        return None
    tag_field, valid_tags = choices
    return field_type, tag_field, valid_tags


def _match_union_leaf(
    union: msgspec.inspect.UnionType,
    inner: Mapping[str, JsonValue],
) -> msgspec.inspect.StructType | None:
    for member in union.types:
        if (
            isinstance(member, msgspec.inspect.StructType)
            and member.tag_field is not None
            and isinstance(member.tag, (str, int, bool))
            and inner.get(member.tag_field) == member.tag
        ):
            return member
    return None


def _select_union_branch(
    types: tuple[msgspec.inspect.Type, ...],
    supplied: Mapping[str, JsonValue] | None,
) -> msgspec.inspect.Type:
    if any(isinstance(member, msgspec.inspect.NoneType) for member in types):
        return msgspec.inspect.NoneType()
    if supplied is not None:
        for member in types:
            if (
                isinstance(member, msgspec.inspect.StructType)
                and member.tag_field is not None
                and isinstance(member.tag, (str, int, bool))
                and supplied.get(member.tag_field) == member.tag
            ):
                return member
    return types[0]


def _synthesize_scalar(info: msgspec.inspect.Type, field_name: str) -> JsonValue | None:
    if isinstance(info, msgspec.inspect.BoolType):
        return False
    if isinstance(info, msgspec.inspect.IntType):
        return _example_int(info)
    if isinstance(info, msgspec.inspect.FloatType):
        return _example_float(info)
    if isinstance(info, msgspec.inspect.StrType):
        return _example_string(field_name, info)
    if isinstance(info, msgspec.inspect.DateType):
        return "2026-01-01"
    if isinstance(info, msgspec.inspect.DateTimeType):
        return "2026-01-01T00:00:00Z"
    if isinstance(info, msgspec.inspect.LiteralType):
        value = info.values[0]
        return value if isinstance(value, (str, int, bool)) else str(value)
    if isinstance(info, msgspec.inspect.EnumType):
        schema: dict[str, contracts.JsonSchemaValue] = msgspec.json.schema(info.cls)
        target: contracts.JsonSchemaValue = schema
        ref = schema.get("$ref")
        defs = schema.get("$defs")
        if isinstance(ref, str) and ref.startswith("#/$defs/") and isinstance(defs, dict):
            target = defs.get(ref.removeprefix("#/$defs/"))
        values = target.get("enum") if isinstance(target, dict) else None
        if isinstance(values, list) and values:
            first = values[0]
            if isinstance(first, (str, int, bool)):
                return first
        return "example"
    return None


def _synthesize_value(
    info: msgspec.inspect.Type,
    field_name: str,
    supplied: Mapping[str, JsonValue] | None,
    seen: frozenset[type[msgspec.Struct]],
) -> JsonValue:
    if isinstance(info, msgspec.inspect.NoneType):
        return None
    if (scalar := _synthesize_scalar(info, field_name)) is not None:
        return scalar
    if isinstance(info, msgspec.inspect.TupleType):
        return [_synthesize_value(item, field_name, None, seen) for item in info.item_types]
    if isinstance(info, (msgspec.inspect.ListType, msgspec.inspect.VarTupleType)):
        count = info.min_length or (1 if field_name in {"sources", "contracts", "families"} else 0)
        return [_synthesize_value(info.item_type, field_name, None, seen) for _ in range(count)]
    if isinstance(info, (msgspec.inspect.DictType, msgspec.inspect.RawType, msgspec.inspect.AnyType)):
        return {}
    if isinstance(info, msgspec.inspect.UnionType):
        return _synthesize_value(_select_union_branch(info.types, supplied), field_name, supplied, seen)
    if isinstance(info, msgspec.inspect.StructType):
        return _synthesize_struct(info, supplied, seen)
    if isinstance(info, msgspec.inspect.CustomType):
        if info.cls is decision_models.ActionKind:
            return decision_models.ActionKind.INSPECT.value
        if info.cls is dispatch_models.FreshContextRequired:
            return True
    return "example"


def _example_brief_source_plan() -> dict[str, JsonValue]:
    segment: dict[str, JsonValue] = {
        "authority_id": "example",
        "selector": "artifacts/example/1.txt",
        "index": 0,
        "start_line": 1,
        "end_line": 1,
        "content_byte_count": 1,
        "content_sha256": "0" * 64,
        "ends_with_newline": True,
    }
    return {
        "schema": "pinboard-brief-source-plan/v1",
        "manifest_sha256": "0" * 64,
        "max_batch_bytes": 1,
        "sources": [
            {
                "authority_id": "example",
                "selector": "artifacts/example/1.txt",
                "families": ["example"],
                "selected_sha256": "0" * 64,
                "selected_byte_count": 1,
                "start_line": 1,
                "end_line": 1,
                "whole_file": True,
                "segments": [segment],
            }
        ],
        "batches": [
            {
                "index": 0,
                "content_byte_count": 1,
                "estimated_rendered_byte_count": 1,
                "segments": [segment],
            }
        ],
    }


def _synthesize_struct(
    info: msgspec.inspect.StructType,
    supplied: Mapping[str, JsonValue] | None,
    seen: frozenset[type[msgspec.Struct]],
) -> dict[str, JsonValue]:
    if info.cls is brief_source_models.CheckoutPlanView:
        return _example_brief_source_plan()
    if info.cls in seen:
        return {}
    next_seen = seen | {info.cls}
    result: dict[str, JsonValue] = {}
    if info.tag_field is not None and info.tag is not None:
        result[info.tag_field] = info.tag
    for field in info.fields:
        if not field.required:
            continue
        nested_supplied: Mapping[str, JsonValue] | None = None
        if supplied is not None:
            candidate = supplied.get(field.encode_name)
            if isinstance(candidate, dict):
                nested_supplied = candidate
        result[field.encode_name] = _synthesize_value(
            field.type,
            field.encode_name,
            nested_supplied,
            next_seen,
        )
    if info.cls is consolidation_models.Campaign and "item_id" in result:
        result["item_id"] = "campaign-id"
    if info.cls is work_brief_models.CurrentObligationCorrespondence and "target" in result:
        result["target"] = {"kind": "criterion", "number": 1}
    return result


@cache
def _struct_type_info(request_type: type[msgspec.Struct]) -> msgspec.inspect.StructType:
    info = msgspec.inspect.type_info(request_type)
    assert isinstance(info, msgspec.inspect.StructType)
    return info


def _transition_example(arguments: Mapping[str, JsonValue]) -> dict[str, JsonValue] | None:
    inner = arguments.get("request")
    if isinstance(inner, dict) and "role" in inner:
        role = inner["role"]
        if role not in _TRANSITION_ROLES:
            return None
    else:
        role = decision_models.Role.PROJECT.value
    if role == decision_models.Role.WORKER.value:
        return {
            "request": {
                "project_root": "/project",
                "work_root": "/project/.pinboard",
                "role": "worker",
                "receipt": {
                    "action_id": {"kind": "submit-review", "subject": "item-1"},
                    "subject_revision": "1",
                },
                "payload": {"candidate": "0" * 40},
                "lease_id": "lease-id",
                "generation": 1,
            }
        }
    if role == decision_models.Role.PREPARER.value:
        return {
            "request": {
                "project_root": "/project",
                "work_root": "/project/.pinboard",
                "role": "preparer",
                "receipt": {
                    "action_id": {"kind": "activate", "subject": "item-id"},
                    "subject_revision": "1",
                },
                "payload": {"brief_artifact_ref_id": 1},
                "lease_id": "lease-id",
                "generation": 1,
            }
        }
    return {
        "request": {
            "project_root": "/project",
            "work_root": "/project/.pinboard",
            "role": "project",
            "receipt": {
                "action_id": {"kind": "accept-checkpoint", "subject": "item-1"},
                "subject_revision": "1",
            },
            "payload": {"checkpoint": "delivery", "candidate": "0" * 40, "evidence": "Review evidence."},
            "actor_task_id": "task-id",
            "actor_host_id": "local",
        }
    }


def _envelope_shape_info(
    tool: str, arguments: Mapping[str, JsonValue]
) -> tuple[bool, tuple[str, ...], frozenset[str], msgspec.inspect.StructType | None]:
    if tool == tool_names.TRANSITION_TOOL:
        return True, ("request",), frozenset({"request"}), None
    request_type = _selected_request_type(tool, arguments)
    if request_type is None:
        return False, (), frozenset(), None
    info = _struct_type_info(request_type)
    required = tuple(field.encode_name for field in info.fields if field.required)
    allowed = frozenset(field.encode_name for field in info.fields)
    is_envelope = required == ("request",) and allowed == frozenset({"request"})
    return is_envelope, required, allowed, info


def _selected_request_leaf(
    info: msgspec.inspect.StructType | None,
    inner: Mapping[str, JsonValue],
) -> msgspec.inspect.StructType | None:
    if info is None or len(info.fields) != 1 or info.fields[0].encode_name != "request":
        return None
    field_type = info.fields[0].type
    if isinstance(field_type, msgspec.inspect.StructType):
        return field_type
    if isinstance(field_type, msgspec.inspect.UnionType):
        return _match_union_leaf(field_type, inner)
    return None


def _append_envelope_details(
    parts: list[str],
    tool: str,
    info: msgspec.inspect.StructType | None,
    inner: JsonValue,
) -> None:
    if tool == tool_names.TRANSITION_TOOL:
        if isinstance(inner, dict) and "role" in inner and inner["role"] not in _TRANSITION_ROLES:
            parts.append(f"Valid request.role values: {', '.join(_TRANSITION_ROLES)}.")
        return
    union_info = _request_union_info(info)
    if not isinstance(inner, dict):
        if union_info is not None:
            parts.append(f"Valid request.{union_info[1]} values: {', '.join(union_info[2])}.")
        return
    if union_info is not None:
        union, tag_field, valid_tags = union_info
        leaf = _match_union_leaf(union, inner)
        if leaf is None:
            parts.append(f"Valid request.{tag_field} values: {', '.join(valid_tags)}.")
        else:
            _append_leaf_diff(parts, leaf, inner)
        return
    if (leaf := _selected_request_leaf(info, inner)) is not None:
        _append_leaf_diff(parts, leaf, inner)


def _field_summary(tool: str, arguments: Mapping[str, JsonValue]) -> str | None:
    is_envelope, required, allowed, info = _envelope_shape_info(tool, arguments)
    if not required and not allowed:
        return None
    missing = tuple(name for name in required if name not in arguments)
    unknown = tuple(key for key in arguments if key not in allowed)
    parts: list[str] = []
    if is_envelope:
        inner = arguments.get("request")
        if "request" in missing:
            parts.append("Missing required top-level field: request. Put all arguments inside request.")
        elif not isinstance(inner, dict):
            parts.append("Top-level field request must be an object.")
        if unknown:
            parts.append(f"Unexpected top-level field(s): {', '.join(unknown)}.")
        _append_envelope_details(parts, tool, info, inner)
    else:
        if "request" in unknown and isinstance(arguments.get("request"), dict):
            parts.append("This tool takes top-level arguments (no request wrapper).")
        if missing:
            parts.append(f"Missing required top-level field(s): {', '.join(missing)}.")
        if unknown:
            parts.append(f"Unexpected top-level field(s): {', '.join(unknown)}.")
    return " ".join(parts) if parts else None


def _append_leaf_diff(parts: list[str], leaf: msgspec.inspect.StructType, inner: Mapping[str, JsonValue]) -> None:
    leaf_required = tuple(
        field.encode_name for field in leaf.fields if field.required and field.encode_name != leaf.tag_field
    )
    leaf_allowed = frozenset(field.encode_name for field in leaf.fields) | (
        frozenset({leaf.tag_field}) if leaf.tag_field is not None else frozenset()
    )
    tag_missing = (leaf.tag_field,) if leaf.tag_field is not None and leaf.tag_field not in inner else ()
    inner_missing = (*tag_missing, *(name for name in leaf_required if name not in inner))
    inner_unknown = tuple(key for key in inner if key not in leaf_allowed)
    if inner_missing:
        parts.append(f"Missing required field(s) in request: {', '.join(inner_missing)}.")
    if inner_unknown:
        parts.append(f"Unexpected field(s) in request: {', '.join(inner_unknown)}.")


def _error_location(message: str) -> str | None:
    _, separator, location = message.partition(" - at ")
    return location if separator else None


def _has_structural_issue(tool: str, arguments: Mapping[str, JsonValue], message: str, summary: str | None) -> bool:
    if summary is not None:
        return True
    location = _error_location(message)
    if message.startswith(("Object missing required field ", "Object contains unknown field ")):
        return location in {None, "`$`", "`$.request`"}
    if location in {"`$`", "`$.request`"}:
        return True
    if tool == tool_names.TRANSITION_TOOL:
        return location == "`$.request.role`"
    request_type = _selected_request_type(tool, arguments)
    if request_type is None:
        return False
    union_info = _request_union_info(_struct_type_info(request_type))
    return union_info is not None and location == f"`$.request.{union_info[1]}`"


def minimal_argument_shape(tool: str, arguments: Mapping[str, JsonValue]) -> str | None:
    """Give placeholders in the required envelope, using supplied tags when recognized."""
    if tool == tool_names.TRANSITION_TOOL:
        example = _transition_example(arguments)
        if example is None:
            return None
        return f"Minimal argument shape (example values): {msgspec.json.encode(example).decode()}"
    request_type = _selected_request_type(tool, arguments)
    if request_type is None:
        return None
    info = _struct_type_info(request_type)
    inner = arguments.get("request")
    if (
        isinstance(inner, dict)
        and (union_info := _request_union_info(info)) is not None
        and _match_union_leaf(union_info[0], inner) is None
    ):
        return None
    example = _synthesize_struct(info, arguments, frozenset())
    return f"Minimal argument shape (example values): {msgspec.json.encode(example).decode()}"


def describe_request_error(error: Exception, tool: str, arguments: Mapping[str, JsonValue]) -> str:
    """Format decode errors for a tool request with field diffs and minimal shapes when applicable."""
    message = describe_input_error(error)
    transition_decode_error = (
        tool == tool_names.TRANSITION_TOOL
        and isinstance(error, ValueError)
        and not isinstance(error, msgspec.ValidationError)
    )
    if not isinstance(error, msgspec.ValidationError) and not transition_decode_error:
        return message
    summary = _field_summary(tool, arguments)
    needs_shape = transition_decode_error or _has_structural_issue(tool, arguments, message, summary)
    if not needs_shape:
        return message
    shape = minimal_argument_shape(tool, arguments)
    if summary is not None and not _already_states_summary(message, summary):
        message = f"{message}\n{summary}"
    if shape is not None:
        return f"{message}\n{shape}"
    return message


def format_rejection_message(prefix: str, detail: str, guidance: str) -> str:
    """Lead with the failing field error before static guidance while keeping trailing diagnostics last."""
    first, separator, rest = detail.partition("\n")
    lead = f"{prefix}: {first.rstrip('.')}. {guidance}"
    return f"{lead}\n{rest}" if separator else lead


def _already_states_summary(message: str, summary: str) -> bool:
    return summary in message


def describe_decode_or_root_error(
    error: Exception, tool: str, arguments: Mapping[str, JsonValue], *, is_decode: bool
) -> str:
    if isinstance(error, msgspec.ValidationError) or (is_decode and isinstance(error, ValueError)):
        return describe_request_error(error, tool, arguments)
    return describe_input_error(error)


@dataclass(frozen=True, slots=True)
class InputDecodeFailure:
    message: str


def decode_request_envelope[Envelope: msgspec.Struct](
    arguments: Mapping[str, JsonValue], envelope_type: type[Envelope], tool: str
) -> Envelope | InputDecodeFailure:
    try:
        return msgspec.convert(arguments, type=envelope_type, strict=True)
    except (msgspec.ValidationError, ValueError) as error:
        return InputDecodeFailure(describe_request_error(error, tool, arguments))
