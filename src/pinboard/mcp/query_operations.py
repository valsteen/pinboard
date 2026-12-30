"""Run a focused planning query and price its complete host-facing envelope."""

import hashlib
from collections.abc import Mapping

import msgspec

from pinboard.adapters.files.errors import FileIOError, RootError
from pinboard.application import planning
from pinboard.diagnostic_codes import QueryRejectedCode
from pinboard.mcp import common, execution, host_profiles, input_diagnostics, tool_names
from pinboard.mcp import query_contracts as contracts
from pinboard.mcp.contracts import JsonValue


def _rejected(
    code: QueryRejectedCode, message: str, *, truncate: bool
) -> execution.TypedOperationResult[contracts.Result]:
    if truncate and len(message) > 500:
        message = message[:500].rstrip() + "…"
    return execution.TypedOperationResult(
        contracts.Rejected(
            "pinboard-mcp-query-result/v1", "rejected", code, message, False, "unchanged", "correct-input", ()
        ),
        "rejected",
        None,
    )


def _cursor(filters: planning.Filters, revision: int, key: planning.Key, work_root: str) -> contracts.Cursor:
    binding = hashlib.sha256(msgspec.json.encode((filters, revision, key, work_root), order="sorted")).hexdigest()
    return contracts.Cursor(revision, key, work_root, binding)


def _stale(reason: str) -> execution.TypedOperationResult[contracts.Result]:
    return _rejected(
        "QUERY_CONTINUATION_INVALID",
        f"{reason} Discard the partial traversal and restart pinboard_query with the same roots and intended filters and continuation:null.",
        truncate=True,
    )


def operate(
    raw: Mapping[str, JsonValue], token: execution.CancellationToken, profile: host_profiles.HostProfile
) -> execution.TypedOperationResult[contracts.Result]:
    try:
        request = msgspec.convert(raw, type=contracts.QueryEnvelope, strict=True).request
    except (msgspec.ValidationError, ValueError) as error:
        return _rejected(
            "QUERY_INVALID",
            f"Correct the named field under request. Cannot decode pinboard_query: "
            f"{input_diagnostics.describe_request_error(error, tool_names.QUERY_TOOL, raw)}",
            truncate=False,
        )
    token.checkpoint()
    try:
        durable = common._resolve_durable(request.project_root, request.work_root)
    except (ValueError, OSError, RootError, FileIOError) as error:
        return _rejected(
            "QUERY_INVALID",
            f"Use the exact initialized project and work roots. Cannot resolve query roots: {error}",
            truncate=True,
        )

    filters = planning.Filters(
        request.scope, request.states, request.placement, request.text, request.depends_on, request.dependency_of
    )
    work_root = str(durable.work_root)
    cursor = request.continuation
    if cursor is not None and (
        (filters.scope == planning.Scope.LIVE) != isinstance(cursor.after, int)
        or cursor != _cursor(filters, cursor.revision, cursor.after, work_root)
    ):
        return _stale("The continuation does not match the query's filters, sort key or work root.")
    token.checkpoint()
    page = common.compose_store(durable).read_planning_page(
        filters,
        None if cursor is None else cursor.after,
        None if cursor is None else cursor.revision,
        request.max_items,
    )
    if isinstance(page, planning.StaleRevision):
        return _stale(f"The project revision changed to {page.current_revision}.")
    return _fit_page(page, filters, work_root, host_profiles.measured_page_bytes(profile))


def _fit_page(
    page: planning.Page, filters: planning.Filters, work_root: str, max_bytes: int
) -> execution.TypedOperationResult[contracts.Result]:
    def candidate(count: int) -> contracts.Page:
        rows = page.rows[:count]
        continuation = (
            _cursor(filters, page.revision, rows[-1].key, work_root)
            if rows and (page.has_more or count < len(page.rows))
            else None
        )
        return contracts.Page(
            "pinboard-planning-query/v1",
            "ok",
            page.revision,
            tuple(row.item for row in rows),
            continuation,
            max_bytes,
            False,
            "unchanged",
            "safe-to-repeat",
            (),
        )

    def fits(result: contracts.Page) -> bool:
        return (
            host_profiles.envelope_size(
                execution.wire_content(result), host_profiles.Representation.STRUCTURED_AND_TEXT
            )
            <= max_bytes
        )

    result = candidate(len(page.rows))
    if fits(result):
        return execution.TypedOperationResult(result, "ok", str(page.revision))
    # A complete page may drop its cursor. Among the partial prefixes, adding a row
    # always costs at least the increase in that row's key in the continuation.
    lower, upper = 1, len(page.rows) - 1
    selected = None
    while lower <= upper:
        middle = (lower + upper) // 2
        result = candidate(middle)
        if fits(result):
            selected = result
            lower = middle + 1
        else:
            upper = middle - 1
    if selected is not None:
        return execution.TypedOperationResult(selected, "ok", str(page.revision))
    if page.rows:
        item = page.rows[0].item.item_id
        subject = f"Item '{item}'" if len(item) <= 400 else "The first selected item"
        return _rejected(
            "QUERY_RESULT_TOO_LARGE",
            f"{subject} cannot fit this client's {max_bytes}-byte query page. Read that item's exact definition and status through pinboard_item_definition and pinboard_item_status with the same roots.",
            truncate=True,
        )
    return _rejected(
        "QUERY_RESULT_TOO_LARGE",
        f"Query metadata cannot fit this client's {max_bytes}-byte page. Ask the human to inspect the selected work root.",
        truncate=True,
    )
