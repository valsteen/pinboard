"""Exact cancellation preview and confirmation; human authorship remains trusted-local attribution."""

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Literal, assert_never

import msgspec

from pinboard.adapters.files.errors import RootError
from pinboard.adapters.generated_views import affected_views_for_effect
from pinboard.application import cancellation
from pinboard.domain.errors import DecisionFailure
from pinboard.domain.identifiers import HostId, TaskId, WorkItemId
from pinboard.mcp import common, contracts, execution, input_diagnostics
from pinboard.mcp.contracts import JsonValue
from pinboard.mcp.tool_names import CANCEL_TOOL


def operate(
    arguments: Mapping[str, JsonValue], token: execution.CancellationToken
) -> execution.TypedOperationResult[contracts.CancellationResult]:
    try:
        request = msgspec.convert(arguments, type=contracts.CancellationEnvelope, strict=True).request
    except (msgspec.ValidationError, ValueError) as error:
        return rejected(
            "TRANSITION_INPUT_INVALID",
            f"Cannot decode cancellation request: {input_diagnostics.describe_request_error(error, CANCEL_TOOL, arguments)}",
            "correct-input",
            "Correct the request, then read a fresh pinboard_cancel preview for the exact item and obtain a separate explicit human confirmation.",
        )
    token.checkpoint()
    try:
        durable = common._resolve_durable(request.project_root, request.work_root)
    except (ValueError, OSError, RootError) as error:
        return rejected(
            "TRANSITION_INPUT_INVALID",
            f"Cannot resolve cancellation project '{request.project_root}' and work root '{request.work_root}': {error}",
            "correct-input",
            "Use the exact available Git checkout and initialized Pinboard work root, then read a fresh cancellation preview. No cancellation was committed.",
        )
    store = common.compose_store(durable)
    item_id = WorkItemId(request.item_id)
    match request:
        case contracts.CancellationPreviewRequest():
            preview = cancellation.preview(store, item_id)
            if isinstance(preview, DecisionFailure):
                return rejected(
                    "ACTION_NOT_AVAILABLE",
                    preview.message,
                    "refresh-action",
                    "Read pinboard_item_status with "
                    + msgspec.json.encode(
                        {
                            "request": {
                                "project_root": request.project_root,
                                "work_root": request.work_root,
                                "operation": "item",
                                "item_id": request.item_id,
                            }
                        },
                        order="sorted",
                    ).decode()
                    + ". An absent or terminal item cannot be cancelled; stop cancellation for that item.",
                )
            result = contracts.CancellationPreviewResult(
                "pinboard-cancellation-preview-result/v1",
                "ok",
                preview,
                cancellation.binding(preview, durable.work_root),
                "Show the exact item and all consequences to the human, then stop and obtain a separate explicit confirmation before calling confirm. All sharing clients must use a cancellation-aware build before first cancellation.",
                False,
                "unchanged",
                "safe-to-repeat",
                (),
            )
            return execution.TypedOperationResult(result, "ok", None)
        case contracts.CancellationConfirmRequest():
            token.checkpoint()
            now = datetime.now(UTC)
            effect = cancellation.confirm(
                store,
                item_id,
                request.binding,
                request.human_confirmation,
                TaskId(request.actor_task_id),
                HostId(request.actor_host_id),
                now,
                durable.work_root,
            )
            if isinstance(effect, DecisionFailure):
                return rejected(
                    "ACTION_NOT_AVAILABLE",
                    effect.message,
                    "refresh-action",
                    "Read a fresh pinboard_cancel preview for the exact live item and obtain a separate explicit human confirmation.",
                )
            refreshed = common._refresh_affected_views(
                durable,
                store,
                affected_views_for_effect(effect),
                now,
            )
            warning = refreshed.warning
            revision = effect.receipt.project_revision
            aftermath = (request.item_id, "dropped", revision, int(effect.receipt.history_id), True)
            outcome = ("committed", "do-not-retry", ("ledger",))
            if warning is None:
                result = contracts.CancellationCommitted(
                    "pinboard-cancellation-result/v1", "committed", *aftermath, *outcome, None
                )
                return execution.TypedOperationResult(result, "committed", str(revision))
            warned = contracts.CancellationCommittedWithWarning(
                "pinboard-cancellation-result/v1",
                "committed-with-warning",
                *aftermath,
                *outcome,
                contracts.WarningResult(warning.message, warning.repair),
            )
            return execution.TypedOperationResult(warned, "committed-warning", str(revision))
        case _ as unreachable:
            assert_never(unreachable)


def rejected(
    code: Literal["TRANSITION_INPUT_INVALID", "ACTION_NOT_AVAILABLE"],
    message: str,
    retry: Literal["correct-input", "refresh-action"],
    recovery: str,
) -> execution.TypedOperationResult[contracts.CancellationResult]:
    result = contracts.CancellationRejected(
        "pinboard-cancellation-result/v1",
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


CANCEL: execution.ToolContract[contracts.CancellationEnvelope, contracts.CancellationResult] = execution.ToolContract(
    name=CANCEL_TOOL,
    description="Preview one live item's cancellation without effects, then confirm only after a separate explicit human confirmation for the exact shown item and consequences. Put all fields inside request. Never initiate cancellation or infer it from cleanup, completion, ambiguity or silence. Every sharing client must use a cancellation-aware build before first cancellation.",
    request=contracts.CancellationEnvelope,
    results=contracts.CancellationResult,
    operate=operate,
    meta=None,
)
