"""Native read-only exact-pair and current planned-replacement obligation coverage."""

from collections.abc import Mapping
from typing import assert_never

import msgspec

from pinboard.adapters.files.errors import RootError
from pinboard.application import obligation_coverage
from pinboard.domain.errors import DecisionFailure, DecisionFailureCode
from pinboard.domain.identifiers import WorkItemId
from pinboard.mcp import common, contracts, execution, input_diagnostics, tool_names
from pinboard.mcp.contracts import JsonValue


def read(
    arguments: Mapping[str, JsonValue], token: execution.CancellationToken
) -> execution.TypedOperationResult[contracts.ObligationCoverageResult]:
    token.checkpoint()
    try:
        request = msgspec.convert(arguments, type=contracts.ObligationCoverageEnvelope, strict=True).request
    except (msgspec.ValidationError, ValueError) as error:
        result = contracts.ObligationCoverageRejected(
            "pinboard-obligation-coverage-result/v1",
            "rejected",
            DecisionFailureCode.TRANSITION_INPUT_INVALID,
            "Correct the request and exact initialized roots; nothing was changed. "
            f"Cannot read obligation coverage: {input_diagnostics.describe_request_error(error, tool_names.OBLIGATION_COVERAGE_TOOL, arguments)}",
            False,
            "unchanged",
            "correct-input",
            (),
        )
        return execution.TypedOperationResult(result, "rejected", None)
    try:
        durable = common._resolve_durable(request.project_root, request.work_root)
    except (ValueError, OSError, RootError) as error:
        result = contracts.ObligationCoverageRejected(
            "pinboard-obligation-coverage-result/v1",
            "rejected",
            DecisionFailureCode.TRANSITION_INPUT_INVALID,
            f"Cannot read obligation coverage: {error}. Correct the request and exact initialized roots; nothing was changed.",
            False,
            "unchanged",
            "correct-input",
            (),
        )
        return execution.TypedOperationResult(result, "rejected", None)
    match request:
        case contracts.ObligationCoveragePairRequest():
            source = WorkItemId(request.source_item)
            replacement = WorkItemId(request.replacement_item)
        case contracts.ObligationCoveragePlannedRequest():
            source = WorkItemId(request.item_id)
            replacement = None
        case _ as unreachable:
            assert_never(unreachable)
    store = common.compose_store(durable)
    coverage = obligation_coverage.report(store.read_obligation_coverage(source, replacement))
    if isinstance(coverage, DecisionFailure):
        rejected = contracts.ObligationCoverageRejected(
            "pinboard-obligation-coverage-result/v1",
            "rejected",
            coverage.code,
            coverage.message,
            False,
            "unchanged",
            "correct-input",
            (),
        )
        return execution.TypedOperationResult(rejected, "rejected", None)
    success = contracts.ObligationCoverageSuccess(
        "pinboard-obligation-coverage-result/v1", "ok", coverage, False, "unchanged", "safe-to-repeat", ()
    )
    return execution.TypedOperationResult(success, "ok", None)
