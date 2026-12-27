"""Render caller repair details at MCP input boundaries."""

from collections.abc import Mapping
from typing import Any, TypeForm, assert_never, override  # noqa: TID251 - SDK supplies the raw arguments and request context

import msgspec
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError
from mcp.types import CallToolResult, InputRequiredResult

from pinboard.application import action_models, work_brief_models
from pinboard.domain import decision_models
from pinboard.domain.identifiers import RUNTIME_IDENTITY_PATTERN
from pinboard.mcp import contracts, tool_names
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


def describe_input_error(error: Exception) -> str:
    """Keep the original field path while replacing msgspec's escaped pattern."""
    message = str(error)
    if not isinstance(error, msgspec.ValidationError) or not message.startswith(_REGEX_ERROR_PREFIX):
        return message
    pattern, location, field = message.removeprefix(_REGEX_ERROR_PREFIX).partition(" - at ")
    constraint = _PATTERN_DESCRIPTIONS.get(pattern, "Use the field format shown in the tool's input schema")
    return f"{constraint}{location}{field}"


def _brief_review_example(operation: JsonValue, project: str, work: str) -> contracts.BriefReviewEnvelope:
    match operation:
        case "publish-file":
            request = contracts.BriefReviewPublishFileRequest(project, work, 1, "/review.json", "0" * 64)
        case "publish":
            review = work_brief_models.WorkBriefReviewNeedsCorrection(
                schema="pinboard-work-brief-review-needs-correction/v1",
                artifact_revision=1,
                accepted_brief_sha256="0" * 64,
                attempt_id="item-1",
                checkpoint_id="delivery",
                checkpoint_sha256="0" * 64,
                reviewed_authority_set_sha256="0" * 64,
                reviewer_task_id="reviewer-task",
                status="complete",
                verdict="needs-correction",
                findings=(work_brief_models.BlockingReviewFinding("finding", "Summary", "Detail", "Correction"),),
            )
            request = contracts.BriefReviewPublishRequest(project, work, 1, review)
        case _:
            request = contracts.BriefReviewStatusRequest(project, work, 1)
    return contracts.BriefReviewEnvelope(request)


def _actions_example(role: JsonValue, project: str, work: str) -> contracts.ActionsEnvelope:
    try:
        selected_role = msgspec.convert(role, type=decision_models.Role, strict=True)
    except msgspec.ValidationError:
        selected_role = decision_models.Role.OBSERVER
    request: contracts.ActionsRequest
    match selected_role:
        case decision_models.Role.OBSERVER:
            request = contracts.ObserverActionsRequest(project, work)
        case decision_models.Role.PROJECT:
            request = contracts.ProjectActionsRequest(project, work)
        case decision_models.Role.WORKER:
            request = contracts.WorkerActionsRequest(project, work, "lease-id", 1)
        case decision_models.Role.PREPARER:
            request = contracts.PreparerActionsRequest(project, work, "lease-id", 1)
        case _ as unreachable:
            assert_never(unreachable)
    return contracts.ActionsEnvelope(request)


def minimal_argument_shape(tool: str, arguments: Mapping[str, JsonValue]) -> str | None:
    """Give placeholders in the required envelope, using the supplied operation or role when recognized."""
    project, work = "/project", "/project/.pinboard"
    inner = arguments.get("request")
    request = inner if isinstance(inner, dict) else arguments
    operation = request.get("operation")
    match tool:
        case tool_names.ITEM_DEFINITION_TOOL:
            definition_request = (
                contracts.ItemDefinitionHistoryRequest(project, work, "item-id", 1, None)
                if operation == "history"
                else contracts.ItemDefinitionCurrentRequest(project, work, "item-id")
            )
            example = contracts.ItemDefinitionEnvelope(definition_request)
        case tool_names.ITEM_STATUS_TOOL:
            match operation:
                case "branch":
                    status_request = contracts.ItemStatusBranchRequest(project, work, "branch-name")
                case "integration":
                    status_request = contracts.ItemStatusIntegrationRequest(project, work, "item-id", "main")
                case _:
                    status_request = contracts.ItemStatusItemRequest(project, work, "item-id")
            example = contracts.ItemStatusEnvelope(status_request)
        case tool_names.ACTIONS_TOOL:
            example = _actions_example(request.get("role"), project, work)
        case tool_names.OVERVIEW_TOOL:
            example = contracts.OverviewRequest(project, work, 1, None)
        case tool_names.BRIEF_REVIEW_TOOL:
            example = _brief_review_example(operation, project, work)
        case _:
            return None
    return f"Minimal argument shape (example values): {msgspec.json.encode(example).decode()}"


def describe_request_error(error: Exception, tool: str, arguments: Mapping[str, JsonValue]) -> str:
    message = describe_input_error(error)
    if not isinstance(error, msgspec.ValidationError):
        return message
    if (
        message.startswith(("Object missing required field ", "Object contains unknown field "))
        or message.endswith((" - at `$.request`", " - at `$.request.operation`", " - at `$.request.role`"))
    ) and (shape := minimal_argument_shape(tool, arguments)) is not None:
        return f"{message}\n{shape}"
    return message


class InputDiagnosticServer(MCPServer[None]):
    @override
    async def call_tool(
        self, name: str, arguments: dict[str, Any], context: Context[None, Any] | None = None
    ) -> CallToolResult | InputRequiredResult:
        try:
            return await super().call_tool(name, arguments, context)
        except ToolError as error:
            # Only the SDK's argument validation sets a ValueError cause on an expected ToolError.
            # Its callback wrapper uses ToolError/ResourceError causes or an UnexpectedToolError.
            if (
                not isinstance(error, UnexpectedToolError)
                and isinstance(cause := error.__cause__, ValueError)
                and (shape := minimal_argument_shape(name, arguments)) is not None
            ):
                raise ToolError(f"{error}\n{shape}") from cause
            raise
