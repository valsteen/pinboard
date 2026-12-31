"""Invoke the installed native SDK contract without a CLI compatibility bridge."""

import asyncio
import atexit
import io
from collections.abc import Generator, Mapping
from contextlib import ExitStack, contextmanager
from enum import Enum
from functools import cache
from typing import assert_never

from anyio.from_thread import BlockingPortal, start_blocking_portal
from mcp import Client
from mcp.server.mcpserver import MCPServer
from mcp_types import CallToolResult

from pinboard.mcp import execution as mcp_execution
from pinboard.mcp import server as mcp_server
from tests.support import JsonObject, JsonValue


class IsolationReason(Enum):
    CONCURRENT_EXECUTOR = "concurrent-executor"
    CLIENT_NEGOTIATION = "client-negotiation"


class NativeTools:
    def __init__(self, server: MCPServer) -> None:
        self.server = server
        self._resources = ExitStack()
        self._session: tuple[BlockingPortal, Client] | None = None

    def _advertised_session(self) -> tuple[BlockingPortal, Client]:
        if self._session is None:
            with ExitStack() as opening:
                portal = opening.enter_context(start_blocking_portal())
                client = opening.enter_context(portal.wrap_async_context_manager(Client(self.server)))
                self._resources.enter_context(opening.pop_all())
                self._session = portal, client
        return self._session

    def close(self) -> None:
        self._resources.close()

    def advertised_reply(self, tool: str, arguments: JsonObject) -> CallToolResult:
        """Call through the SDK client, which validates every advertised result payload."""

        portal, client = self._advertised_session()
        result = portal.call(client.call_tool, tool, arguments)
        assert isinstance(result, CallToolResult)
        return result

    def call_advertised_tool(self, tool: str, arguments: JsonObject) -> JsonObject:
        return _structured_result(self.advertised_reply(tool, arguments))

    def validate_advertised_result(self, tool: str, result: CallToolResult | JsonObject) -> None:
        """Validate a tool result or structured content payload against the negotiated output schema."""

        portal, client = self._advertised_session()
        envelope = (
            result if isinstance(result, CallToolResult) else CallToolResult(content=[], structured_content=result)
        )
        portal.call(client.session.validate_tool_result, tool, envelope)

    def call_native_tool(self, tool: str, arguments: JsonObject) -> JsonObject:
        result = asyncio.run(self.server.call_tool(tool, arguments))
        assert isinstance(result, CallToolResult)
        return _structured_result(result)


def _structured_result(result: CallToolResult) -> JsonObject:
    assert not result.is_error
    assert isinstance(result.structured_content, dict)
    content: JsonObject = result.structured_content
    return content


@contextmanager
def _open_native_tools() -> Generator[NativeTools]:
    with ExitStack() as resources:
        executor = mcp_execution.BoundedExecutor(worker_count=1, unfinished_limit=1)
        resources.callback(executor.shutdown)
        native = NativeTools(
            mcp_server.create_server(executor, mcp_execution.Diagnostics(io.StringIO(), event_limit=4, line_limit=256))
        )
        resources.callback(native.close)
        yield native


@contextmanager
def native_tools(reason: IsolationReason) -> Generator[NativeTools]:
    """Own an isolated server, single-worker executor, and lazy SDK client session."""

    match reason:
        case IsolationReason.CONCURRENT_EXECUTOR | IsolationReason.CLIENT_NEGOTIATION:
            with _open_native_tools() as native:
                yield native
        case _ as unreachable:
            assert_never(unreachable)


@cache
def _process_native_tools() -> NativeTools:
    resources = ExitStack()
    native = resources.enter_context(_open_native_tools())
    atexit.register(resources.close)
    return native


def shared_native_tools() -> NativeTools:
    """Return the shared process server and SDK client session."""

    return _process_native_tools()


def advertised_reply(tool: str, arguments: JsonObject) -> CallToolResult:
    """Call through the shared process SDK client and return the raw validated CallToolResult."""

    return _process_native_tools().advertised_reply(tool, arguments)


def call_advertised_tool(tool: str, arguments: JsonObject) -> JsonObject:
    """Reuse the unconfigured process SDK session for independent tool payloads."""

    return _process_native_tools().call_advertised_tool(tool, arguments)


def validate_advertised_result(tool: str, result: CallToolResult | JsonObject) -> None:
    """Validate a synthetic or captured result against the shared session's advertised output schema."""

    _process_native_tools().validate_advertised_result(tool, result)


def call_native_tool(tool: str, arguments: JsonObject) -> JsonObject:
    return _process_native_tools().call_native_tool(tool, arguments)


def artifact_read_arguments(roots: Mapping[str, JsonValue], reference: Mapping[str, JsonValue]) -> JsonObject:
    reference_id = reference.get("artifact_ref_id", reference.get("accepted_artifact_reference_id"))
    return {
        "request": {
            "operation": "artifact-start",
            **roots,
            "source": {
                "kind": "artifact",
                "artifact_ref_id": reference_id,
                **{field: reference[field] for field in ("selector", "sha256", "size_bytes")},
            },
            "max_batch_bytes": "host-profile",
        }
    }
