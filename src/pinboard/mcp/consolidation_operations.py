"""Compose native consolidation decoding, selected observation, locked commit and view refresh."""

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Literal, assert_never

import msgspec

from pinboard.adapters.files.errors import RootError
from pinboard.adapters.files.models import AffectedViews
from pinboard.application import consolidation
from pinboard.domain.consolidation import ConsolidationDecisionCode
from pinboard.domain.errors import DecisionFailure, DecisionFailureCode, RetryDisposition
from pinboard.domain.identifiers import HostId, TaskId
from pinboard.mcp import common, execution
from pinboard.mcp import consolidation_contracts as contracts
from pinboard.mcp.contracts import JsonValue, WarningResult
from pinboard.mcp.tool_names import CONSOLIDATE_TOOL


def rejected(
    code: DecisionFailureCode, message: str, retry: Literal["correct-input", "refresh-action"]
) -> execution.TypedOperationResult[contracts.Result]:
    recovery = (
        "Read a fresh pinboard_consolidate preview for the exact board and selection. Show the new map and obtain "
        "separate explicit human confirmation before confirming it."
        if retry == "refresh-action"
        else "Resolve the named condition or correct the selection before requesting a new preview. "
        "Nothing was consolidated."
    )
    result = contracts.Rejected(
        "pinboard-consolidation-result/v2",
        "rejected",
        code,
        message,
        recovery,
        False,
        "unchanged",
        retry,
        (),
    )
    return execution.TypedOperationResult(result, "rejected", None)


def operate(
    arguments: Mapping[str, JsonValue], token: execution.CancellationToken
) -> execution.TypedOperationResult[contracts.Result]:
    try:
        request = msgspec.convert(arguments, type=contracts.Envelope, strict=True).request
    except (msgspec.ValidationError, ValueError) as error:
        return rejected(
            DecisionFailureCode.TRANSITION_INPUT_INVALID,
            f"Cannot decode consolidation request: {error}",
            "correct-input",
        )
    token.checkpoint()
    try:
        durable = common._resolve_durable(request.project_root, request.work_root)
    except (ValueError, OSError, RootError) as error:
        return rejected(
            DecisionFailureCode.TRANSITION_INPUT_INVALID,
            f"Cannot resolve consolidation project '{request.project_root}' and work root '{request.work_root}': {error}",
            "correct-input",
        )
    store = common.compose_store(durable)
    now = datetime.now(UTC)
    match request:
        case contracts.PreviewRequest():
            preview = consolidation.preview(store, request.selection, TaskId(request.actor_task_id), now)
            if isinstance(preview, DecisionFailure):
                return _decision_rejection(preview)
            result = contracts.PreviewResult(
                "pinboard-consolidation-preview-result/v3",
                "ok",
                preview,
                consolidation.binding(preview, durable.work_root),
                "Show the complete campaign, exact carried work, original source waits, surviving consumer changes, released unstarted holds, queue and lifecycle consequences; then stop for a separate explicit human confirmation of this map. Confirmation authorizes no launch, process or repository effect.",
                False,
                "unchanged",
                "safe-to-repeat",
                (),
            )
            return execution.TypedOperationResult(result, "ok", None)
        case contracts.ConfirmRequest():
            token.checkpoint()
            effect = consolidation.confirm(
                store,
                request.selection,
                request.binding,
                request.human_confirmation,
                TaskId(request.actor_task_id),
                HostId(request.actor_host_id),
                now,
                durable.work_root,
            )
            if isinstance(effect, DecisionFailure):
                return _decision_rejection(effect)
            refreshed = common._refresh_affected_views(
                durable,
                store,
                AffectedViews(effect.work_item_ids, effect.attempt_ids, (effect.receipt.history_id,)),
                now,
            )
            warning = refreshed.warning
            facts = (
                request.selection.campaign.item_id,
                tuple(value.item_id for value in request.selection.sources),
                effect.receipt.project_revision,
                int(effect.receipt.history_id),
            )
            revision = str(effect.receipt.project_revision)
            aftermath = (True, "committed", "do-not-retry", ("ledger",))
            if warning is None:
                committed = contracts.Committed(
                    "pinboard-consolidation-result/v2", "committed", *facts, *aftermath, None
                )
                return execution.TypedOperationResult(committed, "committed", revision)
            warned = contracts.CommittedWithWarning(
                "pinboard-consolidation-result/v2",
                "committed-with-warning",
                *facts,
                *aftermath,
                WarningResult(warning.message, warning.repair),
            )
            return execution.TypedOperationResult(warned, "committed-warning", revision)
        case _ as unreachable:
            assert_never(unreachable)


def _decision_rejection(
    failure: DecisionFailure[ConsolidationDecisionCode],
) -> execution.TypedOperationResult[contracts.Result]:
    details = failure.details
    retry = (
        "refresh-action"
        if details is not None and details.retry == RetryDisposition.REFRESH_ACTION
        else "correct-input"
    )
    return rejected(failure.code, failure.message, retry)


CONSOLIDATE: execution.ToolContract[contracts.Envelope, contracts.Result] = execution.ToolContract(
    name=CONSOLIDATE_TOOL,
    description="Preview a new or live existing campaign from selected live sources, including every source membership and one explicit campaign initiative or off-roadmap intent, then atomically confirm the exact displayed map only after a separate human confirmation. Carries every source obligation with its direct origin, preserves external waits, retargets surviving consumers and ends sources as superseded. Put all fields inside request. No worker launch or repository effect.",
    request=contracts.Envelope,
    results=contracts.Result,
    operate=operate,
    meta=None,
)
